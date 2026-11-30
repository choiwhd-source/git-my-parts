"""Tests for Track 1b keyless CommunityCollector (HN Algolia + Arctic Shift + Lobste.rs)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from git_my_parts.collector.community import (
    CommunityCollector,
    extract_github_repos_from_text,
)
from git_my_parts.models import DEFAULT_SEED_KEYWORDS, PartRecord
from git_my_parts.storage.db import CatalogDB


def test_extract_github_repos_from_text_normalizes_and_filters() -> None:
    text = (
        "Check https://github.com/anthropics/skills/blob/main/SKILL.md and "
        "https://github.com/mvanhorn/last30days-skill.git, "
        "ignore https://github.com/topics/mcp and https://github.com/orgs/google."
    )
    repos = extract_github_repos_from_text(text)
    assert repos == ["anthropics/skills", "mvanhorn/last30days-skill"]


async def test_community_collector_round_robin_and_300_star_gate(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.set_config("community.subreddits", "LocalLLaMA,ClaudeAI", source="test")

    recent_iso = (datetime.now(tz=UTC) - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    stale_iso = (datetime.now(tz=UTC) - timedelta(days=200)).isoformat().replace("+00:00", "Z")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "hn.algolia.com" in url:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "title": "Show HN: Fast MCP harness in Python",
                            "url": "https://github.com/hn-org/mcp-harness",
                            "points": 120,
                        },
                        {
                            "title": "Show HN: Low-star agent tool",
                            "url": "https://github.com/hn-org/low-star",
                            "points": 45,
                        },
                    ]
                },
            )
        if "lobste.rs" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "title": "Local LLM CLI runner",
                        "tags": ["ai", "cli"],
                        "score": 42,
                        "url": "https://github.com/lob-org/local-cli",
                    }
                ],
            )
        if "arctic-shift.photon-reddit.com" in url:
            sub = request.url.params.get("subreddit", "")
            if sub == "LocalLLaMA":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "score": 95,
                                "url": "https://github.com/red-org/llama-tool",
                                "selftext": "",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "score": 60,
                            "url": "https://github.com/red-org/archived-repo",
                            "selftext": "",
                        }
                    ]
                },
            )
        if "api.github.com/repos/" in url:
            repo_id = url.split("api.github.com/repos/", 1)[1]
            meta_map = {
                "hn-org/mcp-harness": {
                    "full_name": "hn-org/mcp-harness",
                    "html_url": "https://github.com/hn-org/mcp-harness",
                    "stargazers_count": 350,
                    "forks_count": 20,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "hn-org/low-star": {
                    "full_name": "hn-org/low-star",
                    "html_url": "https://github.com/hn-org/low-star",
                    "stargazers_count": 150,
                    "forks_count": 5,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "lob-org/local-cli": {
                    "full_name": "lob-org/local-cli",
                    "html_url": "https://github.com/lob-org/local-cli",
                    "stargazers_count": 480,
                    "forks_count": 30,
                    "language": "Rust",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "red-org/llama-tool": {
                    "full_name": "red-org/llama-tool",
                    "html_url": "https://github.com/red-org/llama-tool",
                    "stargazers_count": 620,
                    "forks_count": 40,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "red-org/archived-repo": {
                    "full_name": "red-org/archived-repo",
                    "html_url": "https://github.com/red-org/archived-repo",
                    "stargazers_count": 900,
                    "forks_count": 10,
                    "language": "Python",
                    "archived": True,
                    "fork": False,
                    "pushed_at": stale_iso,
                },
            }
            return httpx.Response(200, json=meta_map[repo_id])
        return httpx.Response(404)

    collector = CommunityCollector(db=db, transport=httpx.MockTransport(handler))
    queued = await collector.collect(limit=10)
    assert queued == [
        "hn-org/mcp-harness",
        "lob-org/local-cli",
        "red-org/llama-tool",
    ]
    p_hn = db.get_part("hn-org/mcp-harness")
    assert p_hn is not None
    assert p_hn.community_source == "HN 120pts"
    p_red = db.get_part("red-org/llama-tool")
    assert p_red is not None
    assert p_red.community_source == "r/LocalLLaMA 95↑"


async def test_community_collector_isolates_reddit_422_errors(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.set_config("community.subreddits", "LocalLLaMA", source="test")
    recent_iso = (datetime.now(tz=UTC) - timedelta(days=2)).isoformat().replace("+00:00", "Z")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "hn.algolia.com" in url:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "title": "Show HN: Agent workflow engine",
                            "url": "https://github.com/ok/hn-agent",
                            "points": 80,
                        }
                    ]
                },
            )
        if "lobste.rs" in url:
            return httpx.Response(200, json=[])
        if "arctic-shift.photon-reddit.com" in url:
            return httpx.Response(422, json={"error": "slow down"})
        if "api.github.com/repos/ok/hn-agent" in url:
            return httpx.Response(
                200,
                json={
                    "full_name": "ok/hn-agent",
                    "html_url": "https://github.com/ok/hn-agent",
                    "stargazers_count": 400,
                    "forks_count": 15,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
            )
        return httpx.Response(404)

    collector = CommunityCollector(db=db, transport=httpx.MockTransport(handler))
    queued = await collector.collect(limit=5)
    assert queued == ["ok/hn-agent"]


def test_community_source_preserved_on_upsert_and_seed_keywords() -> None:
    assert "agent-harness" in DEFAULT_SEED_KEYWORDS
    assert "pixel-art" in DEFAULT_SEED_KEYWORDS

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db = CatalogDB(db_path=Path(td) / "catalog.db")
        db.initialize()
        db.upsert_part(
            PartRecord(
                repo_id="o/comm-1",
                url="https://github.com/o/comm-1",
                status="PENDING",
                community_source="HN 99pts",
            )
        )
        db.upsert_part(
            PartRecord(
                repo_id="o/comm-1",
                url="https://github.com/o/comm-1",
                status="ANALYZED",
                community_source="",
            )
        )
        saved = db.get_part("o/comm-1")
        assert saved is not None
        assert saved.community_source == "HN 99pts"
