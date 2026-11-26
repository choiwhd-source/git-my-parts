import sqlite3
from pathlib import Path

import pytest

from git_my_parts.models import (
    MissedViralLog,
    PartRecord,
    RubricScores,
    StaticMetrics,
)
from git_my_parts.storage.db import CatalogDB


def _make_part(
    repo_id: str = "owner/demo-part",
    status: str = "ANALYZED",
    pitch: str = "Fast PDF table parser in Python",
    embedding_blob: bytes | None = b"\x00\x00\x80\x3f",
) -> PartRecord:
    return PartRecord(
        repo_id=repo_id,
        url=f"https://github.com/{repo_id}",
        default_branch="main",
        source_track="trend",
        priority="P1",
        status=status,  # type: ignore[arg-type]
        last_commit_sha="abc123def",
        static_metrics=StaticMetrics(
            stars=420,
            forks=35,
            main_language="Python",
            dependency_weight=2,
            dependency_summary="4 packages (lightweight)",
            has_tests=True,
        ),
        is_valuable_prob=0.91,
        is_standalone_component=True,
        has_mcp_support=False,
        has_reusable_prompts=True,
        component_type="Code_Tool",
        taxonomy_l1="Data_RAG_Utility",
        taxonomy_l2="data_rag_utility.doc_pdf_parsing",
        scores=RubricScores(
            quality=4.4,
            performance=4.3,
            trend=4.1,
            compatibility=4.5,
            maintenance=4.6,
            lightness=4.0,
            future_value=4.2,
            total_score=4.3,
            confidence=0.89,
        ),
        core_code_paths=["src/parser.py"],
        core_prompt_paths=["prompts/extract.md"],
        core_spec_paths=["docs/SPEC.md"],
        one_line_pitch=pitch,
        problem_solved="Extracts structured markdown tables from PDFs without GPU.",
        key_features=["PDF", "markdown", "table parser"],
        embedding_blob=embedding_blob,
        analyzed_by="gemini-decision-1",
    )


def test_initialize_pragmas_tables_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "catalog.db"
    db = CatalogDB(db_path=db_path, busy_timeout_ms=5000)
    db.initialize()
    db.set_config("threshold.is_valuable.default", "0.75", source="manual")
    # Re-initializing must be idempotent and preserve existing config overrides.
    db.initialize()

    with db.connect() as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

    assert str(journal).lower() == "wal"
    assert timeout == 5000
    assert fk == 1
    assert {
        "parts_catalog",
        "parts_fts",
        "quota_usage",
        "missed_viral_logs",
        "dynamic_keywords",
        "system_config",
    }.issubset(tables)
    assert db.get_config("threshold.is_valuable.default") == "0.75"


def test_upsert_get_and_fts_sync_integrity(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()

    part1 = _make_part(pitch="Initial PDF parser pitch")
    db.upsert_part(part1)
    loaded = db.get_part("owner/demo-part")
    assert loaded is not None
    assert loaded.core_code_paths == ["src/parser.py"]
    assert loaded.embedding_blob == b"\x00\x00\x80\x3f"
    assert loaded.taxonomy_l1 == "Data_RAG_Utility"

    # Re-upsert same repo_id with updated pitch must not duplicate FTS rows.
    part2 = _make_part(pitch="Updated ultra-fast PDF parser pitch")
    db.upsert_part(part2)
    with db.connect() as conn:
        fts_rows = conn.execute(
            "SELECT one_line_pitch FROM parts_fts WHERE repo_id = ?",
            ("owner/demo-part",),
        ).fetchall()
    assert len(fts_rows) == 1
    assert fts_rows[0][0] == "Updated ultra-fast PDF parser pitch"

    # Transitioning to SKIPPED must remove the entry from parts_fts.
    skipped = _make_part(status="SKIPPED")
    db.upsert_part(skipped)
    with db.connect() as conn:
        fts_count = conn.execute(
            "SELECT COUNT(*) FROM parts_fts WHERE repo_id = ?",
            ("owner/demo-part",),
        ).fetchone()[0]
    assert fts_count == 0


def test_increment_use_count(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.upsert_part(_make_part())

    assert db.increment_use_count("owner/demo-part") is True
    assert db.increment_use_count("owner/demo-part") is True
    assert db.increment_use_count("owner/nonexistent") is False

    loaded = db.get_part("owner/demo-part")
    assert loaded is not None
    assert loaded.use_count == 2
    assert loaded.last_used_at is not None


def test_quota_missed_logs_config_and_keywords(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()

    db.record_quota_call("2026-11-23", "decision-1", daily_limit=100, is_p0=True)
    db.record_quota_call("2026-11-23", "decision-1", daily_limit=100, is_p0=False)
    db.record_quota_call("2026-11-23", "embedding", daily_limit=1500, is_p0=False)

    q_dec = db.get_quota_usage("2026-11-23", "decision-1")
    q_emb = db.get_quota_usage("2026-11-23", "embedding")
    assert q_dec is not None
    assert q_dec.p0_calls == 1
    assert q_dec.batch_calls == 1
    assert q_emb is not None
    assert q_emb.batch_calls == 1

    log_id = db.log_missed_viral(
        MissedViralLog(
            repo_id="owner/missed-repo",
            url="https://github.com/owner/missed-repo",
            miss_category="KEYWORD_BLIND_SPOT",
            diagnostic_detail="Missing topic: a2a",
            repo_topics=["a2a", "agent"],
            stars_at_discovery=640,
            recovered_total_score=4.48,
        )
    )
    assert log_id >= 1

    # Idempotent upsert on repeated repo_id: updates existing row without duplicating
    log_id_2 = db.log_missed_viral(
        MissedViralLog(
            repo_id="owner/missed-repo",
            url="https://github.com/owner/missed-repo",
            miss_category="RECENT_VIRAL_TIMING",
            diagnostic_detail="Updated diagnosis",
            repo_topics=["a2a", "agent", "mcp"],
            stars_at_discovery=1200,
            recovered_total_score=4.60,
        )
    )
    assert log_id_2 == log_id
    with db.connect() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM missed_viral_logs WHERE repo_id = ?",
            ("owner/missed-repo",),
        ).fetchone()[0]
    assert cnt == 1
    logs = db.list_missed_viral_logs(limit=10)
    assert logs[0]["miss_category"] == "RECENT_VIRAL_TIMING"
    assert logs[0]["stars_at_discovery"] == 1200

    db.add_keyword("a2a", track_target="track1", source="self_audit")
    db.add_keyword("evergreen-only", track_target="track2", source="manual")
    track1_kw = db.get_active_keywords("track1")
    track2_kw = db.get_active_keywords("track2")
    assert "a2a" in track1_kw
    assert "evergreen-only" not in track1_kw
    assert "evergreen-only" in track2_kw


def test_sqlite_check_constraints_enforced(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()

    with db.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO quota_usage (usage_date, model_tier, daily_limit)
                VALUES ('2026-11-23', 'invalid-tier', 100)
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO parts_catalog (repo_id, url, source_track, dependency_weight)
                VALUES ('o/r', 'https://github.com/o/r', 'trend', 6)
                """
            )


def test_db_indexes_pagination_added_sort_and_single_pass_stats(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "paginated.db")
    db.initialize()

    # Empty DB stats must return all zeros without None
    empty_stats = db.get_catalog_stats()
    assert empty_stats == {
        "total": 0,
        "analyzed": 0,
        "pending": 0,
        "skipped": 0,
        "excluded": 0,
        "needs_review": 0,
        "provisional": 0,
    }

    with db.connect() as conn:
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    for expected_idx in (
        "idx_parts_created_at",
        "idx_parts_updated_at",
        "idx_parts_stars",
        "idx_parts_needs_review",
        "idx_missed_repo_id",
    ):
        assert expected_idx in indexes

    # Seed 5 parts with distinct created_at timestamps and a tie-breaker pair
    rows = [
        ("o/alpha", "ANALYZED", False, "", "2026-11-20 10:00:00"),
        ("o/beta", "ANALYZED", True, "", "2026-11-22 10:00:00"),
        ("o/gamma", "PENDING", False, "", "2026-11-22 10:00:00"),
        ("o/delta", "SKIPPED", False, "is_valuable_prob(0.40) < 0.70", "2026-11-24 10:00:00"),
        ("o/epsilon", "SKIPPED", False, "user_excluded", "2026-11-25 10:00:00"),
    ]
    for rid, st, prov, reason, _ts in rows:
        db.upsert_part(
            _make_part(
                repo_id=rid,
                status=st,  # type: ignore[arg-type]
            ).model_copy(
                update={
                    "is_provisional": prov,
                    "needs_review": (rid == "o/beta"),
                    "drop_reason": reason,
                }
            )
        )
    with db.write_tx() as conn:
        for rid, _st, _prov, _reason, ts in rows:
            conn.execute(
                "UPDATE parts_catalog SET created_at = ? WHERE repo_id = ?",
                (ts, rid),
            )

    stats = db.get_catalog_stats()
    assert stats == {
        "total": 5,
        "analyzed": 2,
        "pending": 1,
        "skipped": 1,
        "excluded": 1,
        "needs_review": 1,
        "provisional": 1,
    }

    assert db.count_parts(include_excluded=False) == 4
    assert db.count_parts(status="EXCLUDED") == 1
    assert db.count_parts(status="ANALYZED") == 2

    # Added-date DESC with deterministic LOWER(repo_id) ASC tie-breaker on 2026-11-22
    page1 = db.list_parts(include_excluded=False, sort_by="added", limit=2, offset=0)
    page2 = db.list_parts(include_excluded=False, sort_by="added", limit=2, offset=2)
    assert [p.repo_id for p in page1] == ["o/delta", "o/beta"]
    assert [p.repo_id for p in page2] == ["o/gamma", "o/alpha"]

    asc_all = db.list_parts(include_excluded=False, sort_by="added_asc", limit=10, offset=0)
    assert [p.repo_id for p in asc_all] == ["o/alpha", "o/beta", "o/gamma", "o/delta"]

    # skill_audit JSON round-trip
    audit_payload = {
        "is_skill_repo": True,
        "skill_md_path": "skills/demo/SKILL.md",
        "compatible_harnesses": ["claude-code", "codex"],
        "harness_warnings": [],
        "security_warnings": [],
        "has_high_risk_security": False,
        "quality_score": 100,
    }
    db.upsert_part(
        _make_part(repo_id="o/skill-audit").model_copy(update={"skill_audit": audit_payload})
    )
    loaded_audit = db.get_part("o/skill-audit")
    assert loaded_audit is not None
    assert loaded_audit.skill_audit == audit_payload


def test_repair_list_string_summaries_updates_catalog_and_fts_idempotently(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "repair.db")
    db.initialize()
    db.upsert_part(
        _make_part(repo_id="o/broken-sum", status="ANALYZED").model_copy(
            update={"problem_solved": "['[언제 쓰나] 테스트 시', '[적용 방식] pip install']"}
        )
    )
    db.upsert_part(
        _make_part(repo_id="o/clean-sum", status="ANALYZED").model_copy(
            update={"problem_solved": "[언제 쓰나] 정상 요약"}
        )
    )

    repaired = db.repair_list_string_summaries()
    assert repaired == 1
    fixed = db.get_part("o/broken-sum")
    assert fixed is not None
    assert fixed.problem_solved == "[언제 쓰나] 테스트 시\n[적용 방식] pip install"
    with db.connect() as conn:
        fts_row = conn.execute(
            "SELECT problem_solved FROM parts_fts WHERE repo_id = ?",
            ("o/broken-sum",),
        ).fetchone()
    assert fts_row is not None
    assert fts_row[0] == "[언제 쓰나] 테스트 시\n[적용 방식] pip install"
    # Idempotent on second run
    assert db.repair_list_string_summaries() == 0
