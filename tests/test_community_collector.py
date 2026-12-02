"""Tests for Track 1b keyless CommunityCollector (HN Algolia + Arctic Shift + Lobste.rs)."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from git_my_parts.collector.community import (
    CommunityCandidate,
    CommunityCollector,
    _merge_and_select_candidates,
    extract_github_repos_from_text,
    matches_community_interests,
)
from git_my_parts.models import COMMUNITY_MIN_STARS, DEFAULT_SEED_KEYWORDS, PartRecord
from git_my_parts.storage.db import CatalogDB


def test_extract_github_repos_from_text_normalizes_and_filters() -> None:
    text = (
        "Check https://github.com/anthropics/skills/blob/main/SKILL.md and "
        "https://github.com/mvanhorn/last30days-skill.git, "
        "ignore https://github.com/topics/mcp and https://github.com/orgs/google."
    )
    repos = extract_github_repos_from_text(text)
    assert repos == ["anthropics/skills", "mvanhorn/last30days-skill"]


def test_matches_community_interests_word_boundary() -> None:
    assert matches_community_interests("How to build a fast guide") is False
    assert matches_community_interests("Quick click client suite") is False
    assert matches_community_interests("MCP UI kit for agents") is True
    assert matches_community_interests("Local CLI tool for Ollama") is True
    assert matches_community_interests("Claude agent harness") is True


def test_merge_and_select_candidates_promotes_multi_mentions_and_balances_sources() -> None:
    hn = [
        CommunityCandidate(repo_id="hn/one", community_source="HN 400pts", score=400),
        CommunityCandidate(repo_id="shared/viral", community_source="HN 300pts", score=300),
        CommunityCandidate(repo_id="hn/two", community_source="HN 150pts", score=150),
    ]
    lob = [
        CommunityCandidate(repo_id="lob/one", community_source="Lobsters 60↑", score=60),
    ]
    reddit_buckets = [
        [
            CommunityCandidate(
                repo_id="shared/viral", community_source="r/LocalLLaMA 500↑", score=500
            ),
            CommunityCandidate(
                repo_id="red/sub1-a", community_source="r/LocalLLaMA 200↑", score=200
            ),
        ],
        [
            CommunityCandidate(repo_id="red/sub2-a", community_source="r/ClaudeAI 180↑", score=180),
        ],
    ]
    selected = _merge_and_select_candidates(hn, lob, reddit_buckets, limit=10)
    ids = [c.repo_id for c in selected]
    # Cross-community mention is promoted first with highest score source label
    assert ids[0] == "shared/viral"
    assert selected[0].mentions == 2
    assert selected[0].community_source == "r/LocalLLaMA 500↑"
    # Remaining slots balance HN, Reddit pool, and Lobsters in round-robin
    assert ids[1:4] == ["hn/one", "red/sub1-a", "lob/one"]


async def test_community_collector_high_signal_gates_and_1000_star_default(tmp_path: Path) -> None:
    assert COMMUNITY_MIN_STARS == 1000
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.set_config("community.subreddits", "LocalLLaMA,ClaudeAI", source="test")

    recent_iso = (datetime.now(tz=UTC) - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    stale_iso = (datetime.now(tz=UTC) - timedelta(days=200)).isoformat().replace("+00:00", "Z")

    seen_hn_paths: list[str] = []
    seen_reddit_queries: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "hn.algolia.com" in url:
            seen_hn_paths.append(request.url.path)
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "title": "Show HN: Fast MCP harness in Python",
                            "url": "https://github.com/hn-org/mcp-harness",
                            "points": 220,
                        },
                        {
                            # Show HN without matching interest keywords must be filtered out
                            "title": "Show HN: My personal recipe organizer",
                            "url": "https://github.com/hn-org/recipe-app",
                            "points": 310,
                        },
                        {
                            # Below 100 pts must be filtered out
                            "title": "Show HN: Low-point agent tool",
                            "url": "https://github.com/hn-org/low-pts",
                            "points": 45,
                        },
                        {
                            # Below 1000 stars must be filtered out at GitHub gate
                            "title": "Show HN: Low-star agent tool",
                            "url": "https://github.com/hn-org/low-star",
                            "points": 180,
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
                    },
                    {
                        "title": "New MCP toy",
                        "tags": ["mcp"],
                        "score": 5,  # Below LOBSTERS_MIN_SCORE (15)
                        "url": "https://github.com/lob-org/low-score",
                    },
                ],
            )
        if "arctic-shift.photon-reddit.com" in url:
            seen_reddit_queries.append(request.url.params.get("query"))
            sub = request.url.params.get("subreddit", "")
            if sub == "LocalLLaMA":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "score": 12,  # Below REDDIT_MIN_SCORE (50)
                                "url": "https://github.com/red-org/low-reddit-score",
                                "selftext": "",
                            },
                            {
                                "score": 195,
                                "url": "https://github.com/red-org/llama-tool",
                                "selftext": "",
                            },
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "score": 160,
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
                    "stargazers_count": 1350,
                    "forks_count": 120,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "hn-org/low-star": {
                    "full_name": "hn-org/low-star",
                    "html_url": "https://github.com/hn-org/low-star",
                    "stargazers_count": 350,
                    "forks_count": 5,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "lob-org/local-cli": {
                    "full_name": "lob-org/local-cli",
                    "html_url": "https://github.com/lob-org/local-cli",
                    "stargazers_count": 1480,
                    "forks_count": 90,
                    "language": "Rust",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "red-org/llama-tool": {
                    "full_name": "red-org/llama-tool",
                    "html_url": "https://github.com/red-org/llama-tool",
                    "stargazers_count": 2620,
                    "forks_count": 140,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "red-org/archived-repo": {
                    "full_name": "red-org/archived-repo",
                    "html_url": "https://github.com/red-org/archived-repo",
                    "stargazers_count": 1900,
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
    assert seen_hn_paths == ["/api/v1/search"]
    assert all(q == "github.com" for q in seen_reddit_queries)
    assert queued == [
        "hn-org/mcp-harness",
        "red-org/llama-tool",
        "lob-org/local-cli",
    ]
    p_hn = db.get_part("hn-org/mcp-harness")
    assert p_hn is not None
    assert p_hn.community_source == "HN 220pts"
    p_red = db.get_part("red-org/llama-tool")
    assert p_red is not None
    assert p_red.community_source == "r/LocalLLaMA 195↑"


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
                            "points": 140,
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
                    "stargazers_count": 1400,
                    "forks_count": 45,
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
