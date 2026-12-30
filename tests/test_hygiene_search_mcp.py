"""Tests for Step 1 (Phase A): DB migration, search quarantine, and MCP drift/security hooks."""

import sqlite3
from pathlib import Path

import httpx
import pytest

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.models import PartRecord, PartReview, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import HybridSearchEngine, SearchFilters


def _make_part(
    repo_id: str,
    *,
    repo_health: str = "ACTIVE",
    total_score: float = 4.2,
    pitch: str = "Fast PDF markdown parser tool",
) -> PartRecord:
    return PartRecord(
        repo_id=repo_id,
        url=f"https://github.com/{repo_id}",
        status="ANALYZED",
        component_type="Code_Tool",
        taxonomy_l1="Data_RAG_Utility",
        taxonomy_l2="data_rag_utility.pdf_doc_parser",
        one_line_pitch=pitch,
        problem_solved="[핵심 동작] Parse PDF.",
        key_features=["pdf", "markdown"],
        static_metrics=StaticMetrics(stars=1000, forks=100, main_language="Python"),
        scores=RubricScores(
            quality=total_score,
            performance=total_score,
            trend=total_score,
            compatibility=total_score,
            maintenance=total_score,
            lightness=total_score,
            future_value=total_score,
            total_score=total_score,
            confidence=0.9,
        ),
        core_code_paths=["src/main.py"],
        last_commit_sha="deadbeef",
        repo_health=repo_health,  # type: ignore[arg-type]
    )


def test_initialize_migrates_legacy_schema_and_backfills_ai_analyzed_at(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE parts_catalog (
                repo_id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                default_branch TEXT NOT NULL DEFAULT 'main',
                source_track TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'P1',
                status TEXT NOT NULL DEFAULT 'PENDING',
                last_commit_sha TEXT DEFAULT 'abc123',
                stars INTEGER DEFAULT 420,
                forks INTEGER DEFAULT 20,
                main_language TEXT DEFAULT 'Python',
                dependency_weight INTEGER DEFAULT 2,
                dependency_summary TEXT DEFAULT '',
                has_tests INTEGER DEFAULT 1,
                is_valuable_prob REAL DEFAULT 0.9,
                is_standalone_component INTEGER DEFAULT 1,
                has_mcp_support INTEGER DEFAULT 0,
                has_reusable_prompts INTEGER DEFAULT 0,
                component_type TEXT DEFAULT 'Code_Tool',
                taxonomy_l1 TEXT DEFAULT 'AI_Coding_Dev',
                taxonomy_l2 TEXT DEFAULT 'ai_coding_dev.testing_debug',
                score_quality REAL DEFAULT 4.0,
                score_performance REAL DEFAULT 4.0,
                score_trend REAL DEFAULT 4.0,
                score_compatibility REAL DEFAULT 4.0,
                score_maintenance REAL DEFAULT 4.0,
                score_lightness REAL DEFAULT 4.0,
                score_future_value REAL DEFAULT 4.0,
                total_score REAL DEFAULT 4.0,
                confidence REAL DEFAULT 0.9,
                core_code_paths_json TEXT DEFAULT '[]',
                core_prompt_paths_json TEXT DEFAULT '[]',
                core_spec_paths_json TEXT DEFAULT '[]',
                one_line_pitch TEXT DEFAULT 'pitch',
                problem_solved TEXT DEFAULT '',
                key_features_json TEXT DEFAULT '[]',
                embedding_blob BLOB DEFAULT NULL,
                primary_repo_id TEXT DEFAULT NULL,
                drop_stage TEXT DEFAULT NULL,
                drop_reason TEXT DEFAULT '',
                use_count INTEGER DEFAULT 0,
                last_used_at TIMESTAMP DEFAULT NULL,
                analyzed_by TEXT DEFAULT 'gemini-decision-1',
                is_provisional INTEGER DEFAULT 0,
                needs_review INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                next_retry_at TIMESTAMP DEFAULT NULL,
                error_message TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT '2026-01-01 00:00:00',
                updated_at TIMESTAMP DEFAULT '2026-02-01 00:00:00'
            )
            """
        )
        conn.execute(
            "INSERT INTO parts_catalog (repo_id, url, source_track, status) "
            "VALUES ('acme/old-tool', 'https://github.com/acme/old-tool', 'trend', 'ANALYZED')"
        )
        conn.commit()

    db = CatalogDB(db_path)
    db.initialize()
    db.initialize()  # idempotent

    part = db.get_part("acme/old-tool")
    assert part is not None
    assert part.repo_health == "ACTIVE"
    assert part.ai_analyzed_at == "2026-02-01 00:00:00"
    assert part.analyzed_commit_sha == "abc123"
    assert part.stars_at_analysis == 420


def test_soft_tombstone_blocks_pending_overwrite(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "tombstone.db")
    db.initialize()
    db.upsert_part(_make_part("acme/dead", repo_health="SUNSET"))
    db.upsert_part(_make_part("acme/evil", repo_health="QUARANTINED"))

    db.upsert_part(
        PartRecord(
            repo_id="acme/dead",
            url="https://github.com/acme/dead",
            source_track="trend",
            priority="P2",
            status="PENDING",
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="acme/evil",
            url="https://github.com/acme/evil",
            source_track="trend",
            priority="P2",
            status="PENDING",
        )
    )
    assert db.get_part("acme/dead").status == "ANALYZED"  # type: ignore[union-attr]
    assert db.get_part("acme/dead").repo_health == "SUNSET"  # type: ignore[union-attr]
    assert db.get_part("acme/evil").repo_health == "QUARANTINED"  # type: ignore[union-attr]


def test_hybrid_search_filters_health_and_penalizes_probation_stale(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "search.db")
    db.initialize()
    db.upsert_part(_make_part("acme/active", repo_health="ACTIVE"))
    db.upsert_part(_make_part("acme/probation", repo_health="PROBATION"))
    db.upsert_part(_make_part("acme/stale", repo_health="STALE"))
    db.upsert_part(_make_part("acme/archived", repo_health="ARCHIVED"))
    db.upsert_part(_make_part("acme/sunset", repo_health="SUNSET"))
    db.upsert_part(_make_part("acme/quarantined", repo_health="QUARANTINED"))

    engine = HybridSearchEngine(db)
    default_ids = [
        m.repo_id for m in engine.search("PDF markdown", filters=SearchFilters(limit=10))
    ]
    assert "acme/active" in default_ids
    assert "acme/probation" in default_ids
    assert "acme/stale" in default_ids
    assert "acme/archived" not in default_ids
    assert "acme/sunset" not in default_ids
    assert "acme/quarantined" not in default_ids
    assert default_ids.index("acme/active") < default_ids.index("acme/stale")
    assert default_ids.index("acme/stale") < default_ids.index("acme/probation")

    with_all = [
        m.repo_id
        for m in engine.search(
            "PDF markdown",
            filters=SearchFilters(limit=10, include_archived=True, include_sunset=True),
        )
    ]
    assert "acme/archived" in with_all
    assert "acme/sunset" in with_all
    assert "acme/quarantined" not in with_all


def test_dropped_review_with_risk_tags_isolates_immediately(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "review.db")
    db.initialize()
    db.upsert_part(_make_part("acme/risky"))
    db.upsert_part(_make_part("acme/broken"))

    db.add_part_review(
        PartReview(
            repo_id="acme/risky",
            adoption_status="DROPPED",
            satisfaction=1,
            feedback_tags=["security_risk"],
            review_note="malicious script",
        )
    )
    db.add_part_review(
        PartReview(
            repo_id="acme/broken",
            adoption_status="DROPPED",
            satisfaction=1,
            feedback_tags=["broken"],
            review_note="does not start",
        )
    )
    assert db.get_part("acme/risky").repo_health == "QUARANTINED"  # type: ignore[union-attr]
    assert db.get_part("acme/broken").repo_health == "SUNSET"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_mcp_fetch_blocks_quarantined_and_marks_sha_fallback_drift(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "mcp.db")
    db.initialize()
    db.upsert_part(_make_part("acme/quarantined", repo_health="QUARANTINED"))
    db.upsert_part(_make_part("acme/drifted", repo_health="ACTIVE"))

    def handler(request: httpx.Request) -> httpx.Response:
        if "/main/" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, text="def main():\n    return 1\n")

    fetcher = CodeFetcher(
        cache=LocalLruCache(tmp_path / "cache"),
        transport=httpx.MockTransport(handler),
    )
    svc = PartsMcpService(db=db, fetcher=fetcher)

    with pytest.raises(ValueError, match="quarantined"):
        await svc.fetch_part_code("acme/quarantined")

    result = await svc.fetch_part_code("acme/drifted")
    assert result["core_paths_drifted"] is True
    updated = db.get_part("acme/drifted")
    assert updated is not None
    assert updated.needs_reanalysis is True
    assert "CORE_PATHS_DRIFTED" in updated.hygiene_flags
