import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService, create_mcp_server
from git_my_parts.models import PartRecord, PartReview, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import HybridSearchEngine, SearchFilters, vector_to_blob
from git_my_parts.web.app import create_web_app


def test_db_migrates_legacy_catalog_without_data_loss(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE parts_catalog (
            repo_id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            default_branch TEXT NOT NULL DEFAULT 'main',
            source_track TEXT NOT NULL DEFAULT 'manual',
            priority TEXT NOT NULL DEFAULT 'P0',
            status TEXT NOT NULL DEFAULT 'ANALYZED',
            last_commit_sha TEXT DEFAULT '',
            stars INTEGER DEFAULT 3000,
            forks INTEGER DEFAULT 100,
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
            taxonomy_l2 TEXT DEFAULT 'ai_coding_dev.codebase_analysis',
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
            one_line_pitch TEXT DEFAULT 'Legacy pitch',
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
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "INSERT INTO parts_catalog (repo_id, url) VALUES ('o/legacy', 'https://github.com/o/legacy')"
    )
    conn.commit()
    conn.close()

    db = CatalogDB(db_path)
    db.initialize()

    legacy = db.get_part("o/legacy")
    assert legacy is not None
    assert legacy.one_line_pitch == "Legacy pitch"
    assert legacy.user_rating is None
    assert legacy.adoption_status is None

    db.add_part_review(
        PartReview(
            repo_id="o/legacy",
            project_name="veloisland",
            adoption_status="ADOPTED",
            satisfaction=5,
            feedback_tags=["missing_keywords"],
            review_note="Works cleanly on Windows.",
        )
    )
    updated = db.get_part("o/legacy")
    assert updated is not None
    assert updated.user_rating == 5.0
    assert updated.adoption_status == "ADOPTED"
    assert len(db.list_part_reviews("o/legacy")) == 1


def test_personalized_search_boosts_adopted_and_penalizes_dropped(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "pers.db")
    db.initialize()

    for rid, total in (("o/adopted-part", 4.0), ("o/dropped-part", 4.3)):
        db.upsert_part(
            PartRecord(
                repo_id=rid,
                url=f"https://github.com/{rid}",
                status="ANALYZED",
                static_metrics=StaticMetrics(stars=3000, main_language="Python"),
                scores=RubricScores(
                    quality=total, performance=total, trend=total, compatibility=total,
                    maintenance=total, lightness=total, future_value=total,
                    total_score=total, confidence=0.9,
                ),
                one_line_pitch="PDF parser tool",
                problem_solved="Parses PDF",
                key_features=["PDF", "parser"],
                embedding_blob=vector_to_blob([1.0, 0.0]),
            )
        )

    db.add_part_review(
        PartReview(
            repo_id="o/adopted-part",
            adoption_status="ADOPTED",
            satisfaction=5,
            review_note="Fast and zero issues",
        )
    )
    db.add_part_review(
        PartReview(
            repo_id="o/dropped-part",
            adoption_status="DROPPED",
            satisfaction=1,
            review_note="Crashes on multi-column tables",
        )
    )

    engine = HybridSearchEngine(db=db)
    matches = engine.search("PDF", query_vector=[1.0, 0.0], filters=SearchFilters(limit=2))
    assert [m.repo_id for m in matches] == ["o/adopted-part", "o/dropped-part"]
    assert matches[0].my_review is not None
    assert matches[0].my_review["adoption_status"] == "ADOPTED"
    assert matches[1].my_review is not None
    assert "multi-column" in matches[1].my_review["review_note"]


async def test_mcp_record_review_tool_and_web_review_ui(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "mcp_rev.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/demo",
            url="https://github.com/o/demo",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=5000, main_language="Python"),
            core_spec_paths=["README.md"],
        )
    )
    fetcher = CodeFetcher(cache=LocalLruCache(tmp_path / "cache"))
    service = PartsMcpService(db=db, fetcher=fetcher)

    mcp = create_mcp_server(service=service)
    tool_names = {t.name for t in await mcp.list_tools()}
    assert "record_part_review" in tool_names

    res = await service.record_part_review(
        repo_id="o/demo",
        satisfaction=4,
        adoption_status="ADOPTED",
        project_name="git-my-parts",
        review_note="Great SDD template, check Windows paths.",
        feedback_tags=["summary_unclear"],
    )
    assert res["satisfaction"] == 4
    assert res["adoption_status"] == "ADOPTED"

    app = create_web_app(db=db, service=service, bearer_token="")
    with TestClient(app) as client:
        post_resp = client.post(
            "/parts/o/demo/reviews",
            data={
                "project_name": "veloisland",
                "adoption_status": "TRIED",
                "satisfaction": "3",
                "feedback_tags": "missing_keywords",
                "review_note": "Needs UI keywords",
            },
            follow_redirects=False,
        )
        assert post_resp.status_code == 303
        detail = client.get("/parts/o/demo")
        assert detail.status_code == 200
        assert "Needs UI keywords" in detail.text
        assert "veloisland" in detail.text
