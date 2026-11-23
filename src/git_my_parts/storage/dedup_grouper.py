"""4-condition zero-token duplicate grouping with 2-hop chain prevention."""

import numpy as np
from pydantic import BaseModel, ConfigDict

from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import blob_to_vector


class DedupResult(BaseModel):
    """Outcome of duplicate cluster assignment or re-evaluation."""

    model_config = ConfigDict(frozen=True)

    repo_id: str
    primary_repo_id: str | None = None
    matched_similarity: float = 0.0
    reassigned_count: int = 0


def assign_dedup_group(
    db: CatalogDB,
    repo_id: str,
    *,
    threshold: float | None = None,
) -> DedupResult:
    """Group repo_id with an identical-purpose primary if all 4 conditions hold."""
    target = db.get_part(repo_id)
    if target is None or target.status != "ANALYZED" or not target.embedding_blob:
        return DedupResult(repo_id=repo_id, primary_repo_id=None)

    cos_thresh = (
        threshold
        if threshold is not None
        else float(db.get_config("dedup.cosine_threshold", "0.90") or 0.90)
    )
    target_vec = blob_to_vector(target.embedding_blob)

    with db.connect() as conn:
        candidates = conn.execute(
            """
            SELECT repo_id, total_score, embedding_blob
            FROM parts_catalog
            WHERE status = 'ANALYZED'
              AND primary_repo_id IS NULL
              AND repo_id != ?
              AND main_language = ?
              AND component_type = ?
              AND taxonomy_l2 = ?
              AND embedding_blob IS NOT NULL
            """,
            (
                target.repo_id,
                target.static_metrics.main_language,
                target.component_type,
                target.taxonomy_l2,
            ),
        ).fetchall()

    best_primary_id: str | None = None
    best_primary_score = 0.0
    best_sim = 0.0

    for row in candidates:
        cand_vec = blob_to_vector(row["embedding_blob"])
        if cand_vec.shape != target_vec.shape:
            continue
        sim = float(np.dot(target_vec, cand_vec))
        if sim >= cos_thresh and sim > best_sim:
            best_sim = sim
            best_primary_id = str(row["repo_id"])
            best_primary_score = float(row["total_score"])

    if best_primary_id is None:
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE parts_catalog SET primary_repo_id = NULL WHERE repo_id = ?",
                (target.repo_id,),
            )
        return DedupResult(repo_id=target.repo_id, primary_repo_id=None)

    if target.scores.total_score > best_primary_score:
        # Target becomes the new primary; update old primary and all its children directly.
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE parts_catalog SET primary_repo_id = NULL WHERE repo_id = ?",
                (target.repo_id,),
            )
            cur = conn.execute(
                """
                UPDATE parts_catalog
                SET primary_repo_id = ?
                WHERE repo_id = ? OR primary_repo_id = ?
                """,
                (target.repo_id, best_primary_id, best_primary_id),
            )
            reassigned = int(cur.rowcount)
        return DedupResult(
            repo_id=target.repo_id,
            primary_repo_id=None,
            matched_similarity=round(best_sim, 4),
            reassigned_count=reassigned,
        )

    with db.write_tx() as conn:
        conn.execute(
            "UPDATE parts_catalog SET primary_repo_id = ? WHERE repo_id = ?",
            (best_primary_id, target.repo_id),
        )
    return DedupResult(
        repo_id=target.repo_id,
        primary_repo_id=best_primary_id,
        matched_similarity=round(best_sim, 4),
    )


def reevaluate_cluster_primary(db: CatalogDB, repo_id: str) -> DedupResult:
    """Re-elect the highest-scoring primary across a cluster after Self-Healing."""
    part = db.get_part(repo_id)
    if part is None:
        return DedupResult(repo_id=repo_id, primary_repo_id=None)

    root_id = part.primary_repo_id or part.repo_id
    with db.connect() as conn:
        members = conn.execute(
            """
            SELECT repo_id, total_score
            FROM parts_catalog
            WHERE status = 'ANALYZED' AND (repo_id = ? OR primary_repo_id = ?)
            ORDER BY total_score DESC, repo_id ASC
            """,
            (root_id, root_id),
        ).fetchall()

    if not members:
        return DedupResult(repo_id=repo_id, primary_repo_id=None)

    winner_id = str(members[0]["repo_id"])
    member_ids = [str(m["repo_id"]) for m in members]
    placeholders = ",".join("?" for _ in member_ids)

    with db.write_tx() as conn:
        conn.execute(
            "UPDATE parts_catalog SET primary_repo_id = NULL WHERE repo_id = ?",
            (winner_id,),
        )
        cur = conn.execute(
            f"""
            UPDATE parts_catalog
            SET primary_repo_id = ?
            WHERE repo_id IN ({placeholders}) AND repo_id != ?
            """,
            [winner_id, *member_ids, winner_id],
        )
        reassigned = int(cur.rowcount)

    new_primary_for_repo = None if repo_id == winner_id else winner_id
    return DedupResult(
        repo_id=repo_id,
        primary_repo_id=new_primary_for_repo,
        reassigned_count=reassigned,
    )
