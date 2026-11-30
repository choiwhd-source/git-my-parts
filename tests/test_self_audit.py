from pathlib import Path

from fastapi.testclient import TestClient

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.models import (
    TAXONOMY_L2_TO_L1,
    MissedViralLog,
    PartRecord,
    PartReview,
    RubricScores,
    StaticMetrics,
)
from git_my_parts.scorer.decision_scorer import QuotaExhaustedError
from git_my_parts.scorer.self_audit import (
    AuditMetrics,
    SelfAuditEngine,
    collect_audit_metrics,
)
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app


def _seed_audit_db(tmp_path: Path) -> CatalogDB:
    db = CatalogDB(tmp_path / "audit.db")
    db.initialize()

    # Used & adopted part with high lightness/compatibility
    db.upsert_part(
        PartRecord(
            repo_id="o/used-adopted",
            url="https://github.com/o/used-adopted",
            status="ANALYZED",
            component_type="Planning_Spec_Workflow",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="ai_coding_dev.planning_spec_sdd",
            static_metrics=StaticMetrics(stars=4000, main_language="Markdown"),
            scores=RubricScores(
                quality=4.5, performance=4.0, trend=4.2, compatibility=4.8,
                maintenance=4.3, lightness=5.0, future_value=4.5,
                total_score=4.47, confidence=0.9,
            ),
            use_count=3,
        )
    )
    db.add_part_review(
        PartReview(
            repo_id="o/used-adopted",
            adoption_status="ADOPTED",
            satisfaction=5,
            feedback_tags=["missing_keywords", "summary_unclear"],
            review_note="Very useful template",
        )
    )

    # Unused part
    db.upsert_part(
        PartRecord(
            repo_id="o/unused",
            url="https://github.com/o/unused",
            status="ANALYZED",
            component_type="Code_Tool",
            taxonomy_l1="Data_RAG_Utility",
            taxonomy_l2="data_rag_utility.doc_pdf_parsing",
            static_metrics=StaticMetrics(stars=3000, main_language="Python"),
            scores=RubricScores(
                quality=3.8, performance=4.2, trend=3.9, compatibility=3.2,
                maintenance=3.7, lightness=2.0, future_value=3.5,
                total_score=3.47, confidence=0.85,
            ),
            use_count=0,
        )
    )

    # Missed viral logs: 'a2a' appears twice (not in seed keywords), 'mcp' already active
    for rid in ("o/m1", "o/m2"):
        db.log_missed_viral(
            MissedViralLog(
                repo_id=rid,
                url=f"https://github.com/{rid}",
                miss_category="KEYWORD_BLIND_SPOT",
                diagnostic_detail="Missing topics",
                repo_topics=["a2a", "context-engineering", "mcp"],
                stars_at_discovery=2500,
            )
        )
    db.log_missed_viral(
        MissedViralLog(
            repo_id="o/fn1",
            url="https://github.com/o/fn1",
            miss_category="STAGE_3_FALSE_NEGATIVE",
            diagnostic_detail="is_valuable_prob(0.62) < 0.70",
            stars_at_discovery=3100,
        )
    )
    return db


def test_collect_audit_metrics_aggregates_all_4_dimensions(tmp_path: Path) -> None:
    db = _seed_audit_db(tmp_path)
    metrics = collect_audit_metrics(db)

    # 1. Keyword blind spots exclude already-active 'mcp'
    kw_names = [item["keyword"] for item in metrics.keyword_blind_spots]
    assert "a2a" in kw_names
    assert "context-engineering" in kw_names
    assert "mcp" not in kw_names

    # 2. False negatives
    assert metrics.false_negative_counts.get("STAGE_3_FALSE_NEGATIVE") == 1

    # 3. Taxonomy coverage spans all 21 canonical L2 codes
    assert len(metrics.taxonomy_coverage) == len(TAXONOMY_L2_TO_L1)
    assert any(c["analyzed_count"] == 0 for c in metrics.taxonomy_coverage)

    # 4. Usage ROI profile compares used/adopted vs overall
    assert metrics.used_or_adopted_count == 1
    assert metrics.usage_roi_profile["used_avg"]["lightness"] == 5.0
    assert metrics.feedback_tag_counts["missing_keywords"] == 1


async def test_self_audit_engine_zero_token_ai_and_429_fallback(tmp_path: Path) -> None:
    db = _seed_audit_db(tmp_path)

    class _StubAdvisor:
        def __init__(self, raise_quota: bool = False) -> None:
            self.raise_quota = raise_quota

        async def advise(self, metrics: AuditMetrics) -> list[str]:
            if self.raise_quota:
                raise QuotaExhaustedError("flash 429")
            return ["Add 'a2a' to dynamic_keywords.", "Boost lightness weight."]

    engine_no_ai = SelfAuditEngine(db=db, advisor=None)
    rep_no_ai = await engine_no_ai.run(use_ai=False)
    assert rep_no_ai.used_ai is False
    assert len(rep_no_ai.recommendations) >= 1

    engine_ai = SelfAuditEngine(db=db, advisor=_StubAdvisor(raise_quota=False))
    rep_ai = await engine_ai.run(use_ai=True)
    assert rep_ai.used_ai is True
    assert "Add 'a2a' to dynamic_keywords." in rep_ai.recommendations

    engine_429 = SelfAuditEngine(db=db, advisor=_StubAdvisor(raise_quota=True))
    rep_fb = await engine_429.run(use_ai=True)
    assert rep_fb.used_ai is False
    assert len(rep_fb.recommendations) >= 1


def test_web_audit_page_renders_metrics(tmp_path: Path) -> None:
    db = _seed_audit_db(tmp_path)
    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="")
    with TestClient(app) as client:
        resp = client.get("/audit")
        assert resp.status_code == 200
        assert "a2a" in resp.text
        assert "context-engineering" in resp.text


def test_taxonomy_distribution_diagnosis_detects_overpopulated_and_underpopulated(
    tmp_path: Path,
) -> None:
    from git_my_parts.scorer.self_audit import deterministic_fallback_recommendations

    db = CatalogDB(tmp_path / "dist.db")
    db.initialize()
    for i in range(10):
        db.upsert_part(
            PartRecord(
                repo_id=f"o/mcp-{i}",
                url=f"https://github.com/o/mcp-{i}",
                status="ANALYZED",
                taxonomy_l1="Agent_MCP_Skill",
                taxonomy_l2="agent_mcp_skill.mcp_server_client",
                scores=RubricScores(total_score=4.2),
            )
        )
    db.upsert_part(
        PartRecord(
            repo_id="o/sdd-1",
            url="https://github.com/o/sdd-1",
            status="ANALYZED",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="ai_coding_dev.planning_spec_sdd",
            scores=RubricScores(total_score=4.1),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/unmapped-1",
            url="https://github.com/o/unmapped-1",
            status="ANALYZED",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="legacy.unknown",
            scores=RubricScores(total_score=3.8),
        )
    )

    metrics = collect_audit_metrics(db)
    cov_by_code = {c["taxonomy_l2"]: c for c in metrics.taxonomy_coverage}
    mcp_cov = cov_by_code["agent_mcp_skill.mcp_server_client"]
    assert mcp_cov["distribution_status"] == "OVERPOPULATED"
    assert mcp_cov["share_pct"] > 25.0
    assert cov_by_code["ai_coding_dev.planning_spec_sdd"]["distribution_status"] == "UNDERPOPULATED"
    assert metrics.unmapped_taxonomy_count == 1

    recs = deterministic_fallback_recommendations(metrics)
    assert any("과밀집" in r and "분할" in r for r in recs)
    assert any("미분류" in r for r in recs)

    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="")
    with TestClient(app) as client:
        resp = client.get("/audit")
        assert resp.status_code == 200
        assert "비중" in resp.text
        assert "과밀집" in resp.text
