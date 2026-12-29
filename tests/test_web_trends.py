"""Integration tests for /trends page, refresh endpoint, and safe next_url."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from git_my_parts.collector.github_trending import parse_github_trending_html
from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app

SAMPLE_DAILY_HTML = """
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/google/gemini-cli" class="Link">google / gemini-cli</a>
  </h2>
  <p>AI coding agent in your terminal.</p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">TypeScript</span>
    <a href="/google/gemini-cli/stargazers">50,000</a>
    <a href="/google/gemini-cli/forks">3,200</a>
    <span class="float-sm-right">2,300 stars today</span>
  </div>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/someone/new-awesome-tool" class="Link">someone / new-awesome-tool</a>
  </h2>
  <p>Fast CLI for local workflows.</p>
  <div class="f6 color-fg-muted mt-2">
    <span itemprop="programmingLanguage">Rust</span>
    <a href="/someone/new-awesome-tool/stargazers">1,250</a>
    <a href="/someone/new-awesome-tool/forks">90</a>
    <span class="float-sm-right">410 stars today</span>
  </div>
</article>
"""


class _StubService:
    def __init__(self) -> None:
        self.manual_analyzer = None
        self.added: list[tuple[str, bool]] = []

    async def add_manual_repo(self, *, url: str, analyze_now: bool = True) -> dict[str, Any]:
        self.added.append((url, analyze_now))
        return {
            "repo_id": "someone/new-awesome-tool",
            "already_existed": False,
            "previous_status": None,
        }


def _seed_db(tmp_path: Path) -> CatalogDB:
    db = CatalogDB(tmp_path / "catalog.db")
    db.initialize()
    now_stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    db.upsert_part(
        PartRecord(
            repo_id="google/gemini-cli",
            url="https://github.com/google/gemini-cli",
            source_track="manual",
            priority="P0",
            status="ANALYZED",
            one_line_pitch="터미널용 공식 Gemini 코딩 에이전트",
            key_features=["파일 편집 자동화", "MCP 연동 지원"],
            static_metrics=StaticMetrics(stars=50000, forks=3200, main_language="TypeScript"),
            scores=RubricScores(
                quality=4.5,
                performance=4.5,
                trend=4.8,
                compatibility=4.5,
                maintenance=4.7,
                lightness=4.0,
                future_value=4.8,
                total_score=4.55,
            ),
        )
    )
    items = parse_github_trending_html(SAMPLE_DAILY_HTML, "daily")
    db.replace_trending_snapshot("daily", items, fetched_at=now_stamp)
    return db


def test_trends_github_view_shows_matched_and_unmatched(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    app = create_web_app(
        db=db,
        service=_StubService(),  # type: ignore[arg-type]
        bearer_token="",
        trending_transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=SAMPLE_DAILY_HTML)
        ),
    )
    client = TestClient(app)

    resp = client.get("/trends?view=github&period=daily")
    assert resp.status_code == 200
    assert "google/gemini-cli" in resp.text
    assert "터미널용 공식 Gemini 코딩 에이전트" in resp.text
    assert "+2,300★ today" in resp.text
    assert "someone/new-awesome-tool" in resp.text
    assert "+ 카탈로그 추가·분석" in resp.text
    assert "Google 공식" in resp.text

    # Unmatched filter hides matched repo
    resp_unmatched = client.get("/trends?view=github&period=daily&match=unmatched")
    assert resp_unmatched.status_code == 200
    assert "someone/new-awesome-tool" in resp_unmatched.text
    assert "터미널용 공식 Gemini 코딩 에이전트" not in resp_unmatched.text

    # Invalid query params fall back safely
    resp_bad = client.get("/trends?view=invalid&period=yearly&match=bogus")
    assert resp_bad.status_code == 200
    assert "일간 (Daily)" in resp_bad.text


def test_trends_catalog_digest_view(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    app = create_web_app(
        db=db,
        service=_StubService(),  # type: ignore[arg-type]
        bearer_token="",
    )
    client = TestClient(app)

    resp = client.get("/trends?view=catalog&period=weekly")
    assert resp.status_code == 200
    assert "google/gemini-cli" in resp.text
    assert "최근 7일" in resp.text
    assert "4.55점" in resp.text


def test_trends_refresh_and_failure_fallback(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    app_ok = create_web_app(
        db=db,
        service=_StubService(),  # type: ignore[arg-type]
        bearer_token="",
        trending_transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=SAMPLE_DAILY_HTML)
        ),
    )
    res_ok = TestClient(app_ok).post(
        "/trends/refresh", data={"period": "daily"}, follow_redirects=False
    )
    assert res_ok.status_code == 303
    assert res_ok.headers["location"] == "/trends?period=daily"

    app_fail = create_web_app(
        db=db,
        service=_StubService(),  # type: ignore[arg-type]
        bearer_token="",
        trending_transport=httpx.MockTransport(lambda req: httpx.Response(503, text="down")),
    )
    res_fail = TestClient(app_fail).post(
        "/trends/refresh", data={"period": "daily"}, follow_redirects=False
    )
    assert res_fail.status_code == 303
    assert "error=" in res_fail.headers["location"]
    cached, _ = db.list_trending_snapshot("daily")
    assert len(cached) == 2


def test_manual_next_url_allows_internal_and_blocks_open_redirect(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    stub = _StubService()
    app = create_web_app(
        db=db,
        service=stub,  # type: ignore[arg-type]
        bearer_token="",
    )
    client = TestClient(app)

    r_internal = client.post(
        "/manual",
        data={
            "url": "https://github.com/someone/new-awesome-tool",
            "analyze_now": "1",
            "next_url": "/trends?view=github&period=daily",
        },
        follow_redirects=False,
    )
    assert r_internal.status_code == 303
    assert r_internal.headers["location"] == "/trends?view=github&period=daily"

    for evil in ("https://evil.example/phish", "//evil.example/phish"):
        r_evil = client.post(
            "/manual",
            data={
                "url": "https://github.com/someone/new-awesome-tool",
                "analyze_now": "1",
                "next_url": evil,
            },
            follow_redirects=False,
        )
        assert r_evil.status_code == 303
        assert r_evil.headers["location"].startswith("/parts/someone/new-awesome-tool")


def test_trends_interest_filter_respects_dynamic_and_blocked_keywords(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "catalog.db")
    db.initialize()
    db.add_keyword("codex", track_target="track1")
    db.add_blocked_keyword("crypto")
    now_stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    html = """
    <article class="Box-row">
      <h2><a href="/acme/codex-helper">acme / codex-helper</a></h2>
      <p>Fast codex companion tool.</p>
      <a href="/acme/codex-helper/stargazers">1,000</a>
      <span>100 stars today</span>
    </article>
    <article class="Box-row">
      <h2><a href="/acme/cooking-recipes">acme / cooking-recipes</a></h2>
      <p>Simple pasta and soup recipes.</p>
      <a href="/acme/cooking-recipes/stargazers">2,000</a>
      <span>50 stars today</span>
    </article>
    <article class="Box-row">
      <h2><a href="/acme/crypto-codex">acme / crypto-codex</a></h2>
      <p>Crypto trading codex bot.</p>
      <a href="/acme/crypto-codex/stargazers">3,000</a>
      <span>200 stars today</span>
    </article>
    """
    items = parse_github_trending_html(html, "daily")
    db.replace_trending_snapshot("daily", items, fetched_at=now_stamp)

    app = create_web_app(
        db=db,
        service=_StubService(),  # type: ignore[arg-type]
        bearer_token="",
        trending_transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html)),
    )
    client = TestClient(app)

    resp_all = client.get("/trends?view=github&period=daily")
    assert resp_all.status_code == 200
    assert "내 관심 주제만 (1)" in resp_all.text
    assert "관심 주제</span>" in resp_all.text
    assert "acme/cooking-recipes" in resp_all.text

    resp_interest = client.get("/trends?view=github&period=daily&interest=1")
    assert resp_interest.status_code == 200
    assert "acme/codex-helper" in resp_interest.text
    assert "acme/cooking-recipes" not in resp_interest.text
    assert "acme/crypto-codex" not in resp_interest.text
