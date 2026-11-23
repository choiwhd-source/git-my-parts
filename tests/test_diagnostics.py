from pathlib import Path

import pytest

from git_my_parts.collector.diagnostics import (
    RepoMetadataSnapshot,
    diagnose_why_missed,
    parse_github_repo_id,
)
from git_my_parts.models import PartRecord
from git_my_parts.storage.db import CatalogDB


def test_parse_github_repo_id_valid_and_invalid() -> None:
    assert parse_github_repo_id("https://github.com/owner/repo") == "owner/repo"
    assert parse_github_repo_id("https://github.com/owner/repo.git") == "owner/repo"
    assert parse_github_repo_id("https://github.com/owner/repo/tree/main/src") == "owner/repo"

    with pytest.raises(ValueError):
        parse_github_repo_id("https://gitlab.com/owner/repo")
    with pytest.raises(ValueError):
        parse_github_repo_id("https://github.com/only-owner")


def test_diagnose_why_missed_all_5_categories(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "diag.db")
    db.initialize()

    # Case A1: SKIPPED at STAGE_2_STATIC
    db.upsert_part(
        PartRecord(
            repo_id="o/dropped-s2",
            url="https://github.com/o/dropped-s2",
            status="SKIPPED",
            drop_stage="STAGE_2_STATIC",
            drop_reason="readme_too_short(120 < 200)",
        )
    )
    d_s2 = diagnose_why_missed(db, "https://github.com/o/dropped-s2")
    assert d_s2.miss_category == "STAGE_2_FALSE_NEGATIVE"
    assert d_s2.logged_to_missed_viral_logs is True

    # Case A2: SKIPPED at STAGE_3_DECISION
    db.upsert_part(
        PartRecord(
            repo_id="o/dropped-s3",
            url="https://github.com/o/dropped-s3",
            status="SKIPPED",
            drop_stage="STAGE_3_DECISION",
            drop_reason="is_valuable_prob(0.61) < 0.70",
        )
    )
    d_s3 = diagnose_why_missed(db, "https://github.com/o/dropped-s3")
    assert d_s3.miss_category == "STAGE_3_FALSE_NEGATIVE"

    # Case B1: STAR_VELOCITY_SHORTFALL (stars 400 < 1000 niche threshold)
    d_vel = diagnose_why_missed(
        db,
        "https://github.com/o/early-repo",
        metadata=RepoMetadataSnapshot(
            repo_id="o/early-repo",
            stars=400,
            created_days_ago=10,
            pushed_days_ago=1,
            topics=["mcp"],
            description="New MCP tool",
        ),
    )
    assert d_vel.miss_category == "STAR_VELOCITY_SHORTFALL"

    # Case B2: KEYWORD_BLIND_SPOT (stars 2500 >= 2000 default, unseen topics)
    d_kw = diagnose_why_missed(
        db,
        "https://github.com/o/viral-a2a",
        metadata=RepoMetadataSnapshot(
            repo_id="o/viral-a2a",
            stars=2500,
            created_days_ago=15,
            pushed_days_ago=2,
            topics=["a2a", "context-engineering"],
            description="Protocol for multi-node orchestration",
        ),
    )
    assert d_kw.miss_category == "KEYWORD_BLIND_SPOT"
    assert "a2a" in d_kw.suggested_new_keywords
    assert "context-engineering" in d_kw.suggested_new_keywords

    # Case B3: RECENT_VIRAL_TIMING (stars 1500 >= 1000 niche and keywords match)
    d_recent = diagnose_why_missed(
        db,
        "https://github.com/o/recent-mcp",
        metadata=RepoMetadataSnapshot(
            repo_id="o/recent-mcp",
            stars=1500,
            created_days_ago=20,
            pushed_days_ago=1,
            topics=["mcp", "agent"],
            description="Fast MCP server",
        ),
    )
    assert d_recent.miss_category == "RECENT_VIRAL_TIMING"
