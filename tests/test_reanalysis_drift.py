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
