"""Tests for Step 3 (Phase C): spare-quota reanalysis queue and priority ordering."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.scorer.self_healing import SelfHealingWorker
from git_my_parts.storage.db import CatalogDB


def _insert_drifted(db: CatalogDB, repo_id: str, *, fav: bool = False, use_count: int = 0) -> None:
    db.upsert_part(
        PartRecord(
            repo_id=repo_id,
            url=f"https://github.com/{repo_id}",
            status="ANALYZED",
            component_type="Code_Tool",
            static_metrics=StaticMetrics(stars=100, forks=10, main_language="Python"),
            scores=RubricScores(total_score=4.0, confidence=0.9),
            needs_reanalysis=True,
            use_count=use_count,
            repo_health="ACTIVE",
        )
    )
    if fav:
        db.set_favorite(repo_id, True)


@pytest.mark.asyncio
async def test_heal_reanalysis_queue_respects_priority_and_80pct_quota(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "reanalysis.db")
    db.initialize()
    _insert_drifted(db, "acme/low")
    _insert_drifted(db, "acme/fav", fav=True)
    _insert_drifted(db, "acme/used", use_count=5)

    called: list[str] = []

    async def fake_analyze(repo_id: str, url: str, **_: object) -> PartRecord:
        called.append(repo_id)
        existing = db.get_part(repo_id)
        assert existing is not None
        updated = existing.model_copy(update={"needs_reanalysis": False})
        db.upsert_part(updated)
        return updated

    pipeline = MagicMock()
    pipeline.analyze = AsyncMock(side_effect=fake_analyze)
    worker = SelfHealingWorker(db=db, pipeline=pipeline)

    stats = await worker.heal_reanalysis_queue(limit=2, daily_decision_limit=200)
    assert stats.checked == 2
    assert stats.upgraded == 2
    assert called == ["acme/fav", "acme/used"]

    # Exhaust quota past 80% reserve cap -> zero calls.
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    for _ in range(160):
        db.record_quota_call(today, "decision-1", is_p0=False, daily_limit=200)

    stats_blocked = await worker.heal_reanalysis_queue(limit=5, daily_decision_limit=200)
    assert stats_blocked.checked == 0
    assert stats_blocked.upgraded == 0


@pytest.mark.asyncio
async def test_pipeline_analyze_records_readme_fingerprint_without_attr_error(
    tmp_path: Path,
) -> None:
    from git_my_parts.collector.preprocessor import TreeEntry
    from git_my_parts.pipeline import RepoPipeline
    from git_my_parts.scorer.fallback_chain import FallbackOutcome
    from git_my_parts.scorer.summarizer import PartSummary

    db = CatalogDB(tmp_path / "pipeline_fp.db")
    db.initialize()
    _insert_drifted(db, "acme/fp-repo")

    pipeline = RepoPipeline(db=db, gemini_api_key="test-key")
    bundle = {
        "meta": {
            "full_name": "acme/fp-repo",
            "stargazers_count": 300,
            "forks_count": 30,
            "language": "Python",
            "created_at": "2025-01-01T00:00:00Z",
            "pushed_at": "2026-12-28T00:00:00Z",
            "archived": False,
            "license": {"key": "mit"},
        },
        "etag": '"etag-fp"',
        "branch": "main",
        "commit_sha": "cafebabe",
        "entries": [TreeEntry(path="src/main.py", size=1200)],
        "readme_text": "# Demo Tool\n\n" + ("Fast reusable Python parser utility. " * 20),
        "manifest_name": "pyproject.toml",
        "manifest_content": "[project]\nname='demo'\n",
        "extra_manifests": (),
        "skill_md_text": "",
    }
    outcome = FallbackOutcome(
        status="ANALYZED",
        is_valuable_prob=0.92,
        is_standalone_component=True,
        has_mcp_support=False,
        has_reusable_prompts=False,
        component_type="Code_Tool",
        taxonomy_l1="AI_Coding_Dev",
        taxonomy_l2="ai_coding_dev.testing_debug",
        scores=RubricScores(
            quality=4.2,
            performance=4.0,
            trend=4.1,
            compatibility=4.0,
            maintenance=4.3,
            lightness=4.5,
            future_value=4.0,
            total_score=4.16,
            confidence=0.9,
        ),
        core_code_paths=["src/main.py"],
        core_prompt_paths=[],
        core_spec_paths=[],
        analyzed_by="gemini-decision-1",
    )
    summary = PartSummary(
        one_line_pitch="Demo pitch",
        problem_solved=(
            "[핵심 동작] Parse.\n[주요 특징] Fast.\n[언제 쓰나] Now.\n[빠른 활용법] Run."
        ),
        key_features=["fast", "parser"],
    )

    pipeline._fetch_github_bundle = AsyncMock(return_value=bundle)  # type: ignore[method-assign]
    pipeline.router.evaluate = AsyncMock(return_value=outcome)  # type: ignore[method-assign]
    pipeline.summarizer.generate = AsyncMock(return_value=summary)  # type: ignore[method-assign]
    pipeline.embedder.embed = AsyncMock(return_value=[0.1, 0.2, 0.3])  # type: ignore[method-assign]

    result = await pipeline.analyze("acme/fp-repo", "https://github.com/acme/fp-repo")
    assert result.status == "ANALYZED"
    assert result.needs_reanalysis is False
    assert result.readme_sha256 != ""
    assert ":" in result.readme_sha256
    assert result.stars_at_analysis == 300
    assert result.ai_analyzed_at is not None
    assert result.github_etag == '"etag-fp"'
