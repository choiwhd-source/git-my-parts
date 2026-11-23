from pathlib import Path

import numpy as np
import pytest

from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import (
    HybridSearchEngine,
    LinearScoreFusion,
    RrfScoreFusion,
    SearchFilters,
    blob_to_vector,
    normalize_bm25,
    sanitize_fts_query,
    vector_to_blob,
)


def _make_part(
    repo_id: str,
    *,
    pitch: str,
    features: list[str],
    vec: list[float],
    component_type: str = "Code_Tool",
    taxonomy_l1: str = "Data_RAG_Utility",
    taxonomy_l2: str = "data_rag_utility.doc_pdf_parsing",
    language: str = "Python",
    dep_weight: int = 2,
    has_mcp: bool = False,
    has_prompts: bool = False,
    is_valuable_prob: float = 0.90,
    quality: float = 4.0,
    performance: float = 4.0,
    lightness: float = 4.0,
    total_score: float = 4.0,
    primary_repo_id: str | None = None,
) -> PartRecord:
    return PartRecord(
        repo_id=repo_id,
        url=f"https://github.com/{repo_id}",
        source_track="trend",
        priority="P1",
        status="ANALYZED",
        static_metrics=StaticMetrics(
            stars=500,
            forks=50,
            main_language=language,
            dependency_weight=dep_weight,
            dependency_summary=f"{dep_weight} tier",
        ),
        is_valuable_prob=is_valuable_prob,
        has_mcp_support=has_mcp,
        has_reusable_prompts=has_prompts,
        component_type=component_type,  # type: ignore[arg-type]
        taxonomy_l1=taxonomy_l1,
        taxonomy_l2=taxonomy_l2,
        scores=RubricScores(
            quality=quality,
            performance=performance,
            trend=4.0,
            compatibility=4.0,
            maintenance=4.0,
            lightness=lightness,
            future_value=4.0,
            total_score=total_score,
            confidence=0.90,
        ),
        one_line_pitch=pitch,
        problem_solved=pitch,
        key_features=features,
        embedding_blob=vector_to_blob(vec),
        primary_repo_id=primary_repo_id,
    )


def test_vector_blob_normalization_bm25_and_sanitize() -> None:
    blob = vector_to_blob([3.0, 4.0, 0.0])
    vec = blob_to_vector(blob)
    assert vec.dtype == np.float32
    assert float(np.linalg.norm(vec)) == pytest.approx(1.0, abs=1e-5)
    assert float(vec[0]) == pytest.approx(0.6, abs=1e-5)

    assert normalize_bm25(-2.0, k=2.0) == pytest.approx(0.5, abs=1e-6)
    assert normalize_bm25(-8.0, k=2.0) == pytest.approx(0.8, abs=1e-6)
    assert normalize_bm25(0.0, k=2.0) == 0.0

    sanitized = sanitize_fts_query('fast-mcp: "PDF" (table) -parser!')
    assert sanitized == "fast mcp PDF table parser"


def test_hybrid_search_filters_profiles_fusion_and_alternatives(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "search.db")
    db.initialize()

    # Primary light parser (passes with relaxed/manual threshold 0.63)
    db.upsert_part(
        _make_part(
            "o/light-pdf",
            pitch="Ultra-light PDF markdown parser",
            features=["PDF", "markdown", "lightweight"],
            vec=[1.0, 0.0, 0.0],
            dep_weight=1,
            lightness=5.0,
            performance=3.2,
            total_score=4.2,
            is_valuable_prob=0.63,
            has_mcp=True,
        )
    )
    # Alternative under o/light-pdf
    db.upsert_part(
        _make_part(
            "o/light-pdf-alt",
            pitch="Light PDF markdown extractor",
            features=["PDF", "markdown"],
            vec=[0.99, 0.1, 0.0],
            dep_weight=1,
            lightness=4.8,
            performance=3.0,
            total_score=3.9,
            primary_repo_id="o/light-pdf",
        )
    )
    # Heavy high-performance parser
    db.upsert_part(
        _make_part(
            "o/fast-pdf",
            pitch="High-speed GPU PDF parser",
            features=["PDF", "GPU", "fast"],
            vec=[1.0, 0.0, 0.0],
            dep_weight=4,
            lightness=1.5,
            performance=5.0,
            quality=4.8,
            total_score=4.3,
        )
    )
    # Spec workflow part
    db.upsert_part(
        _make_part(
            "o/sdd-spec",
            pitch="PRD and SDD workflow templates",
            features=["PRD", "SDD", "CLAUDE.md"],
            vec=[0.0, 1.0, 0.0],
            component_type="Planning_Spec_Workflow",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="ai_coding_dev.planning_spec_sdd",
            language="Markdown",
            dep_weight=1,
            has_prompts=True,
        )
    )

    engine_linear = HybridSearchEngine(db=db, fusion_strategy=LinearScoreFusion())
    # 1. Lightweight profile ranks o/light-pdf #1 and includes o/light-pdf-alt in alternatives
    res_light = engine_linear.search(
        query="PDF parser",
        query_vector=[1.0, 0.0, 0.0],
        filters=SearchFilters(sort_preference="lightweight", limit=5),
    )
    assert res_light[0].repo_id == "o/light-pdf"
    assert len(res_light[0].alternatives) == 1
    assert res_light[0].alternatives[0].repo_id == "o/light-pdf-alt"

    # 2. Performance profile ranks o/fast-pdf #1
    res_perf = engine_linear.search(
        query="PDF parser",
        query_vector=[1.0, 0.0, 0.0],
        filters=SearchFilters(sort_preference="performance", limit=5),
    )
    assert res_perf[0].repo_id == "o/fast-pdf"

    # 3. Hard filters (taxonomy_l2, language, max_dep_weight, only_mcp, only_prompts)
    res_spec = engine_linear.search(
        query="PRD",
        query_vector=[0.0, 1.0, 0.0],
        filters=SearchFilters(
            component_type="Planning_Spec_Workflow",
            taxonomy_l2="ai_coding_dev.planning_spec_sdd",
            language="Markdown",
            only_prompts=True,
        ),
    )
    assert [m.repo_id for m in res_spec] == ["o/sdd-spec"]

    res_mcp = engine_linear.search(
        query="PDF",
        query_vector=[1.0, 0.0, 0.0],
        filters=SearchFilters(only_mcp=True, max_dep_weight=2),
    )
    assert [m.repo_id for m in res_mcp] == ["o/light-pdf"]

    # 4. min_stars hard filter
    res_min_stars = engine_linear.search(
        query="PDF",
        query_vector=[1.0, 0.0, 0.0],
        filters=SearchFilters(min_stars=1000),
    )
    assert res_min_stars == []

    # 5. RRF fusion strategy runs cleanly
    engine_rrf = HybridSearchEngine(db=db, fusion_strategy=RrfScoreFusion())
    res_rrf = engine_rrf.search(
        query="PDF parser",
        query_vector=[1.0, 0.0, 0.0],
        filters=SearchFilters(limit=3),
    )
    assert len(res_rrf) >= 2
