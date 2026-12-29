"""Unit tests for Track 1d GitHub Trending parser, cache, and collector."""

from pathlib import Path

import httpx
import pytest

from git_my_parts.collector.github_trending import (
    GitHubTrendingCollector,
    parse_github_trending_html,
)
from git_my_parts.models import PartRecord, StaticMetrics
from git_my_parts.storage.db import CatalogDB

SAMPLE_HTML_DAILY = """
<html><body>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/0x0funky/agent-sprite-forge" class="Link">
      <span class="text-normal">0x0funky /</span> agent-sprite-forge
    </a>
  </h2>
  <p class="col-9 color-fg-muted my-1">
    Agent skills &amp; 2D game art generator for <strong>browser</strong> play.
  </p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">Python</span>
    <a href="/0x0funky/agent-sprite-forge/stargazers">10,758</a>
    <a href="/0x0funky/agent-sprite-forge/forks">927</a>
    <span class="float-sm-right">1,492 stars today</span>
  </div>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/acme/plain-tool" class="Link">acme / plain-tool</a>
  </h2>
  <div class="f6 color-fg-muted mt-2">
    <a href="/acme/plain-tool/stargazers">320</a>
    <a href="/acme/plain-tool/forks">12</a>
    <span class="float-sm-right">45 stars today</span>
  </div>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/0x0funky/agent-sprite-forge" class="Link">duplicate</a>
  </h2>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/blocked-org/crypto-bot" class="Link">blocked-org / crypto-bot</a>
  </h2>
  <p>AI agent crypto trading bot with mcp support.</p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">Rust</span>
    <a href="/blocked-org/crypto-bot/stargazers">5,100</a>
    <a href="/blocked-org/crypto-bot/forks">400</a>
    <span class="float-sm-right">800 stars today</span>
  </div>
</article>
</body></html>
"""

SAMPLE_HTML_WEEKLY = """
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/openai/mcp-runner" class="Link">openai / mcp-runner</a>
  </h2>
  <p>Lightweight MCP server runner for local workflows.</p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">TypeScript</span>
    <a href="/openai/mcp-runner/stargazers">4,200</a>
    <a href="/openai/mcp-runner/forks">310</a>
    <span class="float-sm-right">2,150 stars this week</span>
  </div>
</article>
"""

SAMPLE_HTML_MONTHLY = """
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/google/gemini-cli" class="Link">google / gemini-cli</a>
  </h2>
  <p>Command-line LLM coding agent.</p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">Go</span>
    <a href="/google/gemini-cli/stargazers">25,000</a>
    <a href="/google/gemini-cli/forks">1,800</a>
    <span class="float-sm-right">9,900 stars this month</span>
  </div>
</article>
"""


def test_parse_github_trending_html_daily_edge_cases() -> None:
    items = parse_github_trending_html(SAMPLE_HTML_DAILY, "daily")
    assert len(items) == 3

    first = items[0]
    assert first.rank == 1
    assert first.period == "daily"
    assert first.repo_id == "0x0funky/agent-sprite-forge"
    assert first.url == "https://github.com/0x0funky/agent-sprite-forge"
    assert first.description == "Agent skills & 2D game art generator for browser play."
    assert first.language == "Python"
    assert first.stars == 10758
    assert first.forks == 927
    assert first.stars_delta == 1492

    second = items[1]
    assert second.rank == 2
    assert second.repo_id == "acme/plain-tool"
    assert second.description == ""
    assert second.language == "Unknown"
    assert second.stars == 320
    assert second.forks == 12
    assert second.stars_delta == 45


def test_parse_github_trending_html_weekly_monthly_and_broken() -> None:
    weekly = parse_github_trending_html(SAMPLE_HTML_WEEKLY, "weekly")
    assert len(weekly) == 1
    assert weekly[0].stars_delta == 2150

    monthly = parse_github_trending_html(SAMPLE_HTML_MONTHLY, "monthly")
    assert len(monthly) == 1
    assert monthly[0].stars_delta == 9900

    assert parse_github_trending_html("<html>broken</html>", "daily") == []
    assert parse_github_trending_html("", "daily") == []


def test_replace_trending_snapshot_preserves_cache_when_empty(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "catalog.db")
    db.initialize()
    items = parse_github_trending_html(SAMPLE_HTML_WEEKLY, "weekly")
    assert db.replace_trending_snapshot("weekly", items, fetched_at="2026-12-29 01:00:00") == 1

    assert db.replace_trending_snapshot("weekly", []) == 0
    cached, fetched_at = db.list_trending_snapshot("weekly")
    assert len(cached) == 1
    assert cached[0].repo_id == "openai/mcp-runner"
    assert fetched_at == "2026-12-29 01:00:00"


@pytest.mark.asyncio
async def test_collector_queues_matched_unseen_only_and_respects_blocked(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "catalog.db")
    db.initialize()
    db.add_blocked_keyword("crypto")

    # Pre-insert existing repo with different casing to test idempotency
    db.upsert_part(
        PartRecord(
            repo_id="Google/Gemini-CLI",
            url="https://github.com/Google/Gemini-CLI",
            source_track="manual",
            priority="P0",
            status="ANALYZED",
            one_line_pitch="Existing entry",
            static_metrics=StaticMetrics(stars=24000, main_language="Go"),
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        since = request.url.params.get("since")
        if since == "daily":
            return httpx.Response(200, text=SAMPLE_HTML_DAILY)
        if since == "weekly":
            return httpx.Response(200, text=SAMPLE_HTML_WEEKLY)
        if since == "monthly":
            return httpx.Response(200, text=SAMPLE_HTML_MONTHLY)
        return httpx.Response(404)

    collector = GitHubTrendingCollector(db=db, transport=httpx.MockTransport(handler))
    queued = await collector.collect(limit=10)

    # acme/plain-tool has no keyword match; crypto-bot is blocked; google/gemini-cli already exists
    assert queued == ["0x0funky/agent-sprite-forge", "openai/mcp-runner"]

    part = db.get_part("0x0funky/agent-sprite-forge")
    assert part is not None
    assert part.source_track == "trend"
    assert part.priority == "P1"
    assert part.status == "PENDING"
    assert part.community_source == "github_trending"
    assert part.static_metrics.stars == 10758

    existing = db.get_part("google/gemini-cli")
    assert existing is not None
    assert existing.status == "ANALYZED"
    assert existing.one_line_pitch == "Existing entry"

    # Re-running is idempotent
    queued_again = await collector.collect(limit=10)
    assert queued_again == []


@pytest.mark.asyncio
async def test_collector_isolates_period_failure(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "catalog.db")
    db.initialize()
    prior = parse_github_trending_html(SAMPLE_HTML_DAILY, "daily")
    db.replace_trending_snapshot("daily", prior, fetched_at="2026-12-28 00:00:00")

    def handler(request: httpx.Request) -> httpx.Response:
        since = request.url.params.get("since")
        if since == "daily":
            return httpx.Response(503, text="error")
        if since == "weekly":
            return httpx.Response(200, text=SAMPLE_HTML_WEEKLY)
        return httpx.Response(200, text=SAMPLE_HTML_MONTHLY)

    collector = GitHubTrendingCollector(db=db, transport=httpx.MockTransport(handler))
    counts = await collector.refresh_all()
    assert counts["daily"] == 0
    assert counts["weekly"] == 1
    assert counts["monthly"] == 1

    daily_cached, ts = db.list_trending_snapshot("daily")
    assert len(daily_cached) == 3
    assert ts == "2026-12-28 00:00:00"
