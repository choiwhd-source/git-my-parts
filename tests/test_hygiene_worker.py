"""Tests for Step 2 (Phase B): ETag/TTL hygiene worker, backfill, and web /hygiene console."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.scorer.hygiene_worker import run_hygiene_pass
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app


def _seed_part(
    db: CatalogDB,
    repo_id: str,
    *,
    is_favorite: bool = False,
    repo_health: str = "ACTIVE",
    github_etag: str = "",
    metadata_refreshed_at: str | None = None,
    repo_created_at: str | None = "2025-01-01T00:00:00Z",
) -> None:
    db.upsert_part(
        PartRecord(
            repo_id=repo_id,
            url=f"https://github.com/{repo_id}",
            status="ANALYZED",
            component_type="Code_Tool",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="ai_coding_dev.testing_debug",
            one_line_pitch="Sample tool",
            static_metrics=StaticMetrics(stars=100, forks=10, main_language="Python"),
            scores=RubricScores(total_score=4.2, confidence=0.9),
            core_code_paths=["src/app.py"],
            is_favorite=is_favorite,
            repo_health=repo_health,  # type: ignore[arg-type]
            github_etag=github_etag,
            metadata_refreshed_at=metadata_refreshed_at,
            repo_created_at=repo_created_at,
            stars_at_analysis=100,
        )
    )
    if is_favorite:
        db.set_favorite(repo_id, True)


@pytest.mark.asyncio
async def test_hygiene_worker_handles_304_404_archived_and_drift(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "worker.db")
    db.initialize()
    _seed_part(db, "acme/unchanged", github_etag='"etag-1"')
    _seed_part(db, "acme/gone")
    _seed_part(db, "acme/fav-gone", is_favorite=True)
    _seed_part(db, "acme/arch")
    _seed_part(db, "acme/drifted")

    async def fake_fetcher(repo_id: str, etag: str) -> dict[str, object]:
        if repo_id == "acme/unchanged":
            assert etag == '"etag-1"'
            return {"status": 304}
        if repo_id in {"acme/gone", "acme/fav-gone"}:
            return {"status": 404}
        if repo_id == "acme/arch":
            return {
                "status": 200,
                "etag": '"etag-arch"',
                "meta": {
                    "stargazers_count": 100,
                    "forks_count": 10,
                    "archived": True,
                    "license": {"key": "mit"},
                },
                "tree_paths": ["src/app.py"],
                "readme_text": "archived repo",
            }
        return {
            "status": 200,
            "etag": '"etag-drift"',
            "meta": {
                "stargazers_count": 500,
                "forks_count": 50,
                "archived": False,
                "license": {"key": "mit"},
                "created_at": "2025-01-01T00:00:00Z",
                "pushed_at": "2026-12-20T00:00:00Z",
            },
            "tree_paths": ["src/renamed.py"],
            "readme_text": "completely rewritten readme",
        }

    stats = await run_hygiene_pass(db, backfill=True, limit=0, fetcher=fake_fetcher)
    assert stats.checked == 5
    assert stats.not_modified_304 == 1
    assert stats.sunset == 1
    assert stats.archived == 1
    assert stats.drift_marked == 1

    assert db.get_part("acme/gone").repo_health == "SUNSET"  # type: ignore[union-attr]
    fav = db.get_part("acme/fav-gone")
    assert fav is not None and fav.repo_health == "STALE" and fav.needs_review is True
    assert db.get_part("acme/arch").repo_health == "ARCHIVED"  # type: ignore[union-attr]
    drifted = db.get_part("acme/drifted")
    assert drifted is not None and drifted.needs_reanalysis is True
    assert "CORE_PATHS_DRIFTED" in drifted.hygiene_flags


def test_web_hygiene_triage_and_bulk_actions(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "web_hygiene.db")
    db.initialize()
    _seed_part(db, "acme/stale-one", repo_health="STALE")
    _seed_part(db, "acme/bad-one", repo_health="QUARANTINED")

    app = create_web_app(db=db)
    client = TestClient(app)

    resp = client.get("/hygiene")
    assert resp.status_code == 200
    assert "acme/stale-one" in resp.text
    assert "acme/bad-one" in resp.text

    bulk = client.post(
        "/hygiene/bulk",
        data={"action": "sunset", "bucket": "stale", "repo_ids": ["acme/stale-one"]},
        follow_redirects=False,
    )
    assert bulk.status_code == 303
    assert db.get_part("acme/stale-one").repo_health == "SUNSET"  # type: ignore[union-attr]

    unq = client.post(
        "/hygiene/bulk",
        data={"action": "unquarantine", "bucket": "quarantined", "repo_ids": ["acme/bad-one"]},
        follow_redirects=False,
    )
    assert unq.status_code == 303
    assert db.get_part("acme/bad-one").repo_health == "ACTIVE"  # type: ignore[union-attr]


def test_part_detail_reanalysis_button_and_force_analyze(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, MagicMock

    db = CatalogDB(tmp_path / "reanalyze_ui.db")
    db.initialize()
    _seed_part(db, "acme/clean-one")
    db.upsert_part(
        PartRecord(
            repo_id="acme/drifted-one",
            url="https://github.com/acme/drifted-one",
            status="ANALYZED",
            component_type="Code_Tool",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="ai_coding_dev.testing_debug",
            one_line_pitch="Drifted tool",
            static_metrics=StaticMetrics(stars=100, forks=10, main_language="Python"),
            scores=RubricScores(total_score=4.2, confidence=0.9),
            needs_reanalysis=True,
            hygiene_flags=["CORE_PATHS_DRIFTED"],
        )
    )

    called: list[str] = []

    async def fake_analyze(repo_id: str, url: str) -> PartRecord:
        called.append(repo_id)
        existing = db.get_part(repo_id)
        assert existing is not None
        updated = existing.model_copy(update={"needs_reanalysis": False, "hygiene_flags": []})
        db.upsert_part(updated)
        return updated

    from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
    from git_my_parts.mcp_server.server import PartsMcpService

    analyzer = MagicMock()
    analyzer.analyze = AsyncMock(side_effect=fake_analyze)
    svc = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=analyzer,
    )
    app = create_web_app(db=db, service=svc)
    client = TestClient(app)

    detail = client.get("/parts/acme/drifted-one")
    assert detail.status_code == 200
    assert "메타 동기화 (0토큰)" in detail.text
    assert "지금 AI 재분석 실행" in detail.text

    # Clean ANALYZED repo stays No-Op by default.
    noop = client.post("/parts/acme/clean-one/analyze", follow_redirects=False)
    assert noop.status_code == 303
    assert called == []

    # Drifted repo triggers AI reanalysis immediately.
    re = client.post(
        "/parts/acme/drifted-one/analyze",
        data={"force": "1"},
        follow_redirects=False,
    )
    assert re.status_code == 303
    assert called == ["acme/drifted-one"]
    updated = db.get_part("acme/drifted-one")
    assert updated is not None and updated.needs_reanalysis is False


@pytest.mark.asyncio
async def test_hygiene_worker_treats_http_451_as_sunset_dmca(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "dmca.db")
    db.initialize()
    _seed_part(db, "acme/dmca-unprotected")
    _seed_part(db, "acme/dmca-fav", is_favorite=True)

    async def fake_fetcher(repo_id: str, etag: str) -> dict[str, object]:
        return {"status": 451}

    stats = await run_hygiene_pass(db, backfill=True, limit=0, fetcher=fake_fetcher)
    assert stats.checked == 2
    assert stats.sunset == 1
    assert stats.failed == 0

    unprot = db.get_part("acme/dmca-unprotected")
    assert unprot is not None
    assert unprot.repo_health == "SUNSET"
    assert unprot.health_reason == "http_451_dmca"

    fav = db.get_part("acme/dmca-fav")
    assert fav is not None
    assert fav.repo_health == "STALE"
    assert fav.health_reason == "http_451_dmca"
    assert fav.needs_review is True
