from pathlib import Path

from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.dedup_grouper import assign_dedup_group, reevaluate_cluster_primary
from git_my_parts.storage.hybrid_search import vector_to_blob


def _part(
    repo_id: str,
    *,
    vec: list[float],
    total_score: float,
    language: str = "Python",
    component_type: str = "Code_Tool",
    taxonomy_l2: str = "data_rag_utility.doc_pdf_parsing",
    primary_repo_id: str | None = None,
) -> PartRecord:
    return PartRecord(
        repo_id=repo_id,
        url=f"https://github.com/{repo_id}",
        source_track="trend",
        priority="P1",
        status="ANALYZED",
        static_metrics=StaticMetrics(stars=200, main_language=language),
        component_type=component_type,  # type: ignore[arg-type]
        taxonomy_l1="Data_RAG_Utility",
        taxonomy_l2=taxonomy_l2,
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
        embedding_blob=vector_to_blob(vec),
        primary_repo_id=primary_repo_id,
    )


def test_dedup_4_conditions_and_no_2hop_chain(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "dedup.db")
    db.initialize()

    # Base part A (score 4.2)
    db.upsert_part(_part("o/a", vec=[1.0, 0.0, 0.0], total_score=4.2))
    assert assign_dedup_group(db, "o/a").primary_repo_id is None

    # Different language -> never merged
    db.upsert_part(_part("o/ts", vec=[1.0, 0.0, 0.0], total_score=4.0, language="TypeScript"))
    assert assign_dedup_group(db, "o/ts").primary_repo_id is None

    # Different component_type -> never merged
    db.upsert_part(
        _part(
            "o/spec",
            vec=[1.0, 0.0, 0.0],
            total_score=4.0,
            component_type="Planning_Spec_Workflow",
        )
    )
    assert assign_dedup_group(db, "o/spec").primary_repo_id is None

    # Different taxonomy_l2 -> never merged
    db.upsert_part(
        _part(
            "o/web",
            vec=[1.0, 0.0, 0.0],
            total_score=4.0,
            taxonomy_l2="data_rag_utility.web_crawl_browser",
        )
    )
    assert assign_dedup_group(db, "o/web").primary_repo_id is None

    # Lower cosine similarity (<0.90) -> never merged
    db.upsert_part(_part("o/far", vec=[0.5, 0.866, 0.0], total_score=4.0))
    assert assign_dedup_group(db, "o/far").primary_repo_id is None

    # B matches all 4 conditions with lower score -> B points to A
    db.upsert_part(_part("o/b", vec=[0.99, 0.14, 0.0], total_score=3.8))
    res_b = assign_dedup_group(db, "o/b")
    assert res_b.primary_repo_id == "o/a"

    # C arrives with higher score (4.7) -> C becomes primary, BOTH A and B must point directly to C
    db.upsert_part(_part("o/c", vec=[0.995, 0.1, 0.0], total_score=4.7))
    res_c = assign_dedup_group(db, "o/c")
    assert res_c.primary_repo_id is None
    assert db.get_part("o/a").primary_repo_id == "o/c"  # type: ignore[union-attr]
    assert db.get_part("o/b").primary_repo_id == "o/c"  # type: ignore[union-attr]

    # Self-Healing re-evaluation: B's score increases to 4.9 -> B becomes new primary for A and C
    db.upsert_part(_part("o/b", vec=[0.99, 0.14, 0.0], total_score=4.9, primary_repo_id="o/c"))
    reeval = reevaluate_cluster_primary(db, "o/b")
    assert reeval.primary_repo_id is None
    assert db.get_part("o/a").primary_repo_id == "o/b"  # type: ignore[union-attr]
    assert db.get_part("o/c").primary_repo_id == "o/b"  # type: ignore[union-attr]
