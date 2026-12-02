"""Tests for `gmp crawl` CLI track routing including AwesomeSeedHarvester."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from git_my_parts import cli


def test_cli_crawl_all_and_seeds_include_seed_harvester(tmp_path: Path, capsys) -> None:
    fake_settings = SimpleNamespace(
        db_path=tmp_path / "catalog.db",
        busy_timeout_ms=5000,
        github_token="",
    )

    with (
        patch("git_my_parts.cli.get_settings", return_value=fake_settings),
        patch(
            "git_my_parts.cli.TrendCollector.collect",
            new=AsyncMock(return_value=["t/repo-1"]),
        ),
        patch(
            "git_my_parts.cli.EvergreenCollector.collect",
            new=AsyncMock(return_value=["e/repo-1"]),
        ),
        patch(
            "git_my_parts.cli.CommunityCollector.collect",
            new=AsyncMock(return_value=["c/repo-1"]),
        ),
        patch(
            "git_my_parts.cli.CuratedFeedCollector.collect",
            new=AsyncMock(return_value=["f/repo-1"]),
        ),
        patch(
            "git_my_parts.cli.AwesomeSeedHarvester.harvest_active_seeds",
            new=AsyncMock(return_value={"punkpeye/awesome-mcp-servers": ["s/repo-1"]}),
        ) as mock_harvest,
    ):
        rc_all = cli.main(["crawl", "--track", "all", "--limit", "5"])
        assert rc_all == 0
        out_all = json.loads(capsys.readouterr().out)
        assert out_all["trend"] == ["t/repo-1"]
        assert out_all["evergreen"] == ["e/repo-1"]
        assert out_all["community"] == ["c/repo-1"]
        assert out_all["feeds"] == ["f/repo-1"]
        assert out_all["seeds"] == {"punkpeye/awesome-mcp-servers": ["s/repo-1"]}
        mock_harvest.assert_awaited_once_with(per_seed_limit=3, total_limit=5)

    with (
        patch("git_my_parts.cli.get_settings", return_value=fake_settings),
        patch(
            "git_my_parts.cli.CuratedFeedCollector.collect",
            new=AsyncMock(return_value=["f/repo-2"]),
        ) as mock_feeds,
    ):
        rc_feeds = cli.main(["crawl", "--track", "feeds", "--limit", "7"])
        assert rc_feeds == 0
        out_feeds = json.loads(capsys.readouterr().out)
        assert out_feeds == {"feeds": ["f/repo-2"]}
        mock_feeds.assert_awaited_once_with(limit=7)

    with (
        patch("git_my_parts.cli.get_settings", return_value=fake_settings),
        patch(
            "git_my_parts.cli.AwesomeSeedHarvester.harvest_active_seeds",
            new=AsyncMock(return_value={"hesreallyhim/awesome-claude-code": ["s/repo-2"]}),
        ) as mock_seeds,
    ):
        rc_seeds = cli.main(["crawl", "--track", "seeds", "--limit", "12"])
        assert rc_seeds == 0
        out_seeds = json.loads(capsys.readouterr().out)
        assert out_seeds == {"seeds": {"hesreallyhim/awesome-claude-code": ["s/repo-2"]}}
        mock_seeds.assert_awaited_once_with(per_seed_limit=3, total_limit=12)
