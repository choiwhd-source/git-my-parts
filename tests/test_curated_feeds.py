"""Tests for Track 1c CuratedFeedCollector (RSS/Atom + Trendshift) and /settings feeds UI."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from git_my_parts.collector.feeds import (
    CuratedFeedCollector,
    FeedSource,
    parse_curated_feeds_config,
    parse_feed_candidates,
    serialize_curated_feeds_config,
)
from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app


def test_parse_curated_feeds_config_normalizes_and_deduplicates() -> None:
    raw = """
    # comment or invalid line
    GeekNews|https://news.hada.io/rss/news

    Duplicate|https://news.hada.io/rss/news
    InvalidScheme|ftp://example.com/feed.xml
    Simon Willison|https://simonwillison.net/atom/everything/
    """
    parsed = parse_curated_feeds_config(raw)
    assert parsed == [
        FeedSource(label="GeekNews", url="https://news.hada.io/rss/news"),
        FeedSource(label="Simon Willison", url="https://simonwillison.net/atom/everything/"),
    ]
    serialized = serialize_curated_feeds_config(parsed)
    assert serialized == (
        "GeekNews|https://news.hada.io/rss/news\n"
        "Simon Willison|https://simonwillison.net/atom/everything/"
    )


def test_parse_feed_xml_rss_and_atom_with_per_item_cap() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Sample RSS</title>
        <item>
          <title>MCP Agent Tooling Roundup</title>
          <link>https://github.com/org-a/repo-1</link>
          <description>
            Also see https://github.com/org-a/repo-2/blob/main/README.md,
            https://github.com/org-a/repo-3, and https://github.com/org-a/repo-4
          </description>
        </item>
        <item>
          <title>Unrelated Recipe App</title>
          <link>https://github.com/org-a/recipe-app</link>
          <description>Cooking notes</description>
        </item>
      </channel>
    </rss>"""

    rss_cands = parse_feed_candidates(
        rss_xml, feed_label="GH Trending Weekly", require_keyword_match=True
    )
    # Item 1 capped at 3 repos; Item 2 filtered out by keyword match
    assert [c.repo_id for c in rss_cands] == [
        "org-a/repo-1",
        "org-a/repo-2",
        "org-a/repo-3",
    ]
    assert all(c.community_source == "GH Trending Weekly" for c in rss_cands)

    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Simon Willison</title>
      <entry>
        <title>Neat SQLite utility</title>
        <link rel="alternate" href="https://github.com/simonw/sqlite-utils" />
        <summary>Useful CLI tool</summary>
      </entry>
    </feed>"""
    atom_cands = parse_feed_candidates(
        atom_xml, feed_label="Simon Willison", require_keyword_match=False
    )
    assert [c.repo_id for c in atom_cands] == ["simonw/sqlite-utils"]
    assert atom_cands[0].community_source == "Simon Willison"


async def test_curated_feed_collector_cross_feed_promotion_and_isolation(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.set_config(
        "curated.feeds",
        (
            "GeekNews|https://news.hada.io/rss/news\n"
            "BrokenFeed|https://broken.example.com/rss\n"
            "GH Trending Weekly|https://mshibanami.github.io/GitHubTrendingRSS/weekly/all.xml"
        ),
        source="test",
    )

    recent_iso = (datetime.now(tz=UTC) - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    stale_iso = (datetime.now(tz=UTC) - timedelta(days=150)).isoformat().replace("+00:00", "Z")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "news.hada.io" in url:
            return httpx.Response(
                200,
                text="""<?xml version="1.0"?><rss><channel>
                    <item><title>Alpha tool</title><link>https://github.com/a/alpha</link></item>
                    <item><title>Shared MCP</title><link>https://github.com/shared/mcp-core</link></item>
                </channel></rss>""",
            )
        if "broken.example.com" in url:
            return httpx.Response(500, text="Internal Server Error")
        if "GitHubTrendingRSS" in url:
            return httpx.Response(
                200,
                text="""<?xml version="1.0"?><rss><channel>
                    <item><title>Claude agent toolkit</title><link>https://github.com/b/beta-agent</link></item>
                    <item><title>Shared MCP harness</title><link>https://github.com/shared/mcp-core</link></item>
                    <item><title>Low star agent</title><link>https://github.com/b/low-star</link></item>
                    <item><title>Stale agent</title><link>https://github.com/b/stale-agent</link></item>
                </channel></rss>""",
            )
        if "api.github.com/repos/" in url:
            repo_id = url.split("api.github.com/repos/", 1)[1]
            meta = {
                "shared/mcp-core": {
                    "full_name": "shared/mcp-core",
                    "html_url": "https://github.com/shared/mcp-core",
                    "stargazers_count": 3200,
                    "forks_count": 210,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "a/alpha": {
                    "full_name": "a/alpha",
                    "html_url": "https://github.com/a/alpha",
                    "stargazers_count": 1500,
                    "forks_count": 50,
                    "language": "Go",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "b/beta-agent": {
                    "full_name": "b/beta-agent",
                    "html_url": "https://github.com/b/beta-agent",
                    "stargazers_count": 1800,
                    "forks_count": 80,
                    "language": "TypeScript",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "b/low-star": {
                    "full_name": "b/low-star",
                    "html_url": "https://github.com/b/low-star",
                    "stargazers_count": 250,
                    "forks_count": 5,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": recent_iso,
                },
                "b/stale-agent": {
                    "full_name": "b/stale-agent",
                    "html_url": "https://github.com/b/stale-agent",
                    "stargazers_count": 5000,
                    "forks_count": 100,
                    "language": "Python",
                    "archived": False,
                    "fork": False,
                    "pushed_at": stale_iso,
                },
            }
            return httpx.Response(200, json=meta[repo_id])
        return httpx.Response(404)

    collector = CuratedFeedCollector(db=db, transport=httpx.MockTransport(handler))
    queued = await collector.collect(limit=10)
    # Cross-feed mentioned repo promoted first, followed by round-robin across feeds
    assert queued == ["shared/mcp-core", "a/alpha", "b/beta-agent"]
    saved = db.get_part("shared/mcp-core")
    assert saved is not None
    assert saved.community_source == "GeekNews"


def test_settings_curated_feeds_routes(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        src_page = client.get("/settings?tab=sources", headers=headers)
        assert src_page.status_code == 200
        assert "GeekNews" in src_page.text

        # Reject invalid URL
        bad = client.post(
            "/settings/feeds/add",
            headers=headers,
            data={"label": "Bad", "url": "not-a-url"},
            follow_redirects=False,
        )
        assert bad.status_code == 303
        assert "not-a-url" not in (db.get_config("curated.feeds") or "")

        # Add valid feed
        add_resp = client.post(
            "/settings/feeds/add",
            headers=headers,
            data={"label": "Custom AI", "url": "https://example.com/ai.xml"},
            follow_redirects=False,
        )
        assert add_resp.status_code == 303
        assert "Custom AI|https://example.com/ai.xml" in (db.get_config("curated.feeds") or "")

        # Delete added feed
        del_resp = client.post(
            "/settings/feeds/delete",
            headers=headers,
            data={"url": "https://example.com/ai.xml"},
            follow_redirects=False,
        )
        assert del_resp.status_code == 303
        assert "https://example.com/ai.xml" not in (db.get_config("curated.feeds") or "")

        # Scoring tab excludes curated.feeds from generic table
        scoring_page = client.get("/settings?tab=scoring", headers=headers)
        assert scoring_page.status_code == 200
        assert "curated.feeds" not in scoring_page.text
