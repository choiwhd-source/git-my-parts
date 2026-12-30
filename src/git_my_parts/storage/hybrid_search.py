"""3-stage hybrid search engine (SQL filter + FTS5 BM25 + Float32 Vector + Rubric reranking)."""

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import (
    RUBRIC_KEYS,
    RUBRIC_WEIGHT_PROFILES,
    TAXONOMY_L2_LABELS,
    SortPreference,
)
from git_my_parts.storage.db import CatalogDB

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9\uac00-\ud7af_]+")
_COMPACT_STRIP_RE = re.compile(r"[\s\-_/]+")


def _compact_text(text: str) -> str:
    return _COMPACT_STRIP_RE.sub("", text).lower()


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class SearchFilters(_FrozenModel):
    """Hard metadata filters and ranking preferences for search_parts."""

    component_type: str | None = None
    taxonomy_l1: str | None = None
    taxonomy_l2: str | None = None
    language: str | None = None
    sort_preference: SortPreference = "balanced"
    max_dep_weight: int = Field(default=5, ge=1, le=5)
    only_mcp: bool = False
    only_prompts: bool = False
    min_stars: int = Field(default=0, ge=0)
    include_archived: bool = False
    include_sunset: bool = False
    limit: int = Field(default=3, ge=1, le=10)


class AlternativePart(_FrozenModel):
    """Lower-scoring duplicate part grouped under a primary representative."""

    repo_id: str
    total_score: float


class PartSearchMatch(_FrozenModel):
    """Single ranked search match returned by HybridSearchEngine."""

    repo_id: str
    url: str
    component_type: str
    taxonomy_l1: str
    taxonomy_l2: str
    taxonomy_label: str
    one_line_pitch: str
    problem_solved: str
    key_features: list[str]
    main_language: str
    dependency_weight: int
    dependency_summary: str
    final_rank_score: float
    total_rubric: float
    scores: dict[str, float]
    core_code_paths: list[str]
    core_prompt_paths: list[str]
    core_spec_paths: list[str]
    alternatives: list[AlternativePart] = Field(default_factory=list)
    my_review: dict[str, object] | None = None
    repo_health: str = "ACTIVE"
    hygiene_flags: list[str] = Field(default_factory=list)
    metadata_days_ago: int | None = None
    analyzed_days_ago: int | None = None
    freshness_tier: str = "FRESH"


def _compute_days_ago(timestamp_str: str | None) -> int | None:
    if not timestamp_str:
        return None
    raw = str(timestamp_str).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0, (datetime.now(tz=UTC) - dt).days)
    except ValueError:
        return None


def _compute_freshness_tier(days_ago: int | None) -> str:
    if days_ago is None or days_ago <= 30:
        return "FRESH"
    if days_ago <= 90:
        return "AGING"
    return "STALE"


def vector_to_blob(vector: Sequence[float]) -> bytes:
    """L2-normalize a vector and serialize it as compact Float32 bytes."""
    arr = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if norm > 0.0:
        arr = arr / norm
    return arr.tobytes()


def blob_to_vector(blob: bytes) -> np.ndarray:
    """Deserialize Float32 bytes into a 1-D NumPy array."""
    return np.frombuffer(blob, dtype=np.float32)


def normalize_bm25(raw_bm25: float, k: float = 2.0) -> float:
    """Convert negative SQLite FTS5 bm25() score into [0.0, 1.0)."""
    if raw_bm25 >= 0.0:
        return 0.0
    pos = -raw_bm25
    return pos / (pos + max(1e-6, k))


def sanitize_fts_query(query: str) -> str:
    """Extract safe alphanumeric/Hangul tokens for FTS5 MATCH queries."""
    return " ".join(_FTS_TOKEN_RE.findall(query))


def compute_rubric_score(row: sqlite3.Row, sort_preference: SortPreference) -> float:
    """Compute normalized [0.0, 1.0] weighted rubric score for a given sort profile."""
    weights = RUBRIC_WEIGHT_PROFILES[sort_preference]
    weighted_sum = sum(float(row[f"score_{key}"]) * weights[key] for key in RUBRIC_KEYS)
    return max(0.0, min(1.0, weighted_sum / 5.0))


class KeywordRetriever(Protocol):
    """Strategy interface for lexical keyword scoring."""

    def score(
        self,
        conn: sqlite3.Connection,
        query: str,
        candidate_ids: Sequence[str],
        bm25_k: float,
    ) -> dict[str, float]:
        """Return normalized [0.0, 1.0] keyword scores keyed by repo_id."""
        ...


class VectorRetriever(Protocol):
    """Strategy interface for dense semantic similarity scoring."""

    def score(
        self,
        query_vector: Sequence[float] | None,
        rows: Sequence[sqlite3.Row],
    ) -> dict[str, float]:
        """Return normalized [0.0, 1.0] semantic scores keyed by repo_id."""
        ...


class ScoreFusionStrategy(Protocol):
    """Strategy interface combining semantic, keyword, and rubric scores."""

    def fuse(
        self,
        candidate_ids: Sequence[str],
        semantic_scores: dict[str, float],
        keyword_scores: dict[str, float],
        rubric_scores: dict[str, float],
    ) -> dict[str, float]:
        """Return final ranking score per repo_id."""
        ...


class Fts5KeywordRetriever:
    """SQLite FTS5 BM25 keyword retriever."""

    def score(
        self,
        conn: sqlite3.Connection,
        query: str,
        candidate_ids: Sequence[str],
        bm25_k: float,
    ) -> dict[str, float]:
        """Score candidate_ids using FTS5 BM25 with OR-joined sanitized tokens."""
        tokens = _FTS_TOKEN_RE.findall(query)
        if not tokens or not candidate_ids:
            return {rid: 0.0 for rid in candidate_ids}
        fts_expr = " OR ".join(tokens)
        placeholders = ",".join("?" for _ in candidate_ids)
        sql = (
            f"SELECT repo_id, bm25(parts_fts) AS raw_bm25 "
            f"FROM parts_fts WHERE parts_fts MATCH ? AND repo_id IN ({placeholders})"
        )
        scores = {rid: 0.0 for rid in candidate_ids}
        for row in conn.execute(sql, [fts_expr, *candidate_ids]).fetchall():
            scores[str(row["repo_id"])] = normalize_bm25(float(row["raw_bm25"]), k=bm25_k)

        # Delimiter-insensitive fallback (e.g. "bug hunter" <-> "bughunter" / "bug-hunter")
        compact_query = _compact_text(query)
        unmatched = [rid for rid in candidate_ids if scores.get(rid, 0.0) <= 0.0]
        if len(compact_query) >= 4 and unmatched:
            u_placeholders = ",".join("?" for _ in unmatched)
            fallback_sql = (
                "SELECT repo_id, one_line_pitch, problem_solved, key_features_json "
                f"FROM parts_catalog WHERE repo_id IN ({u_placeholders})"
            )
            for row in conn.execute(fallback_sql, unmatched).fetchall():
                haystack = _compact_text(
                    f"{row['repo_id']} {row['one_line_pitch']} "
                    f"{row['problem_solved']} {row['key_features_json']}"
                )
                if compact_query in haystack:
                    scores[str(row["repo_id"])] = 0.65
        return scores


class NumpyVectorRetriever:
    """In-memory Float32 dot-product cosine similarity retriever."""

    def score(
        self,
        query_vector: Sequence[float] | None,
        rows: Sequence[sqlite3.Row],
    ) -> dict[str, float]:
        """Compute L2-normalized cosine similarity clamped to [0.0, 1.0]."""
        if not query_vector or not rows:
            return {str(r["repo_id"]): 0.0 for r in rows}

        q = np.asarray(query_vector, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm <= 0.0:
            return {str(r["repo_id"]): 0.0 for r in rows}
        q = q / q_norm

        scores: dict[str, float] = {}
        for row in rows:
            rid = str(row["repo_id"])
            blob = row["embedding_blob"]
            if not blob:
                scores[rid] = 0.0
                continue
            vec = blob_to_vector(blob)
            if vec.shape != q.shape:
                scores[rid] = 0.0
                continue
            sim = float(np.dot(q, vec))
            scores[rid] = max(0.0, min(1.0, sim))
        return scores


class LinearScoreFusion:
    """Default weighted linear combination: 0.50*semantic + 0.20*keyword + 0.30*rubric."""

    def fuse(
        self,
        candidate_ids: Sequence[str],
        semantic_scores: dict[str, float],
        keyword_scores: dict[str, float],
        rubric_scores: dict[str, float],
    ) -> dict[str, float]:
        """Combine normalized scores linearly."""
        return {
            rid: (
                0.50 * semantic_scores.get(rid, 0.0)
                + 0.20 * keyword_scores.get(rid, 0.0)
                + 0.30 * rubric_scores.get(rid, 0.0)
            )
            for rid in candidate_ids
        }


class RrfScoreFusion:
    """Reciprocal Rank Fusion (RRF) alternative for A/B search evaluation."""

    def __init__(self, rrf_k: int = 60) -> None:
        self.rrf_k = rrf_k

    def fuse(
        self,
        candidate_ids: Sequence[str],
        semantic_scores: dict[str, float],
        keyword_scores: dict[str, float],
        rubric_scores: dict[str, float],
    ) -> dict[str, float]:
        """Combine semantic and keyword ranks via RRF, then blend with rubric score."""
        sem_ranks = _rank_map(candidate_ids, semantic_scores)
        kw_ranks = _rank_map(candidate_ids, keyword_scores)
        max_rrf = 2.0 / (self.rrf_k + 1.0)
        fused: dict[str, float] = {}
        for rid in candidate_ids:
            rrf = (1.0 / (self.rrf_k + sem_ranks[rid])) + (1.0 / (self.rrf_k + kw_ranks[rid]))
            rrf_norm = rrf / max_rrf
            fused[rid] = 0.70 * rrf_norm + 0.30 * rubric_scores.get(rid, 0.0)
        return fused


def _rank_map(candidate_ids: Sequence[str], scores: dict[str, float]) -> dict[str, int]:
    ordered = sorted(candidate_ids, key=lambda rid: scores.get(rid, 0.0), reverse=True)
    return {rid: idx for idx, rid in enumerate(ordered, start=1)}


class HybridSearchEngine:
    """3-stage SQLite hybrid search engine with pluggable retrieval and fusion."""

    def __init__(
        self,
        db: CatalogDB,
        keyword_retriever: KeywordRetriever | None = None,
        vector_retriever: VectorRetriever | None = None,
        fusion_strategy: ScoreFusionStrategy | None = None,
    ) -> None:
        self.db = db
        self.keyword_retriever = keyword_retriever or Fts5KeywordRetriever()
        self.vector_retriever = vector_retriever or NumpyVectorRetriever()
        self.fusion_strategy = fusion_strategy or LinearScoreFusion()

    def search(
        self,
        query: str,
        *,
        query_vector: Sequence[float] | None = None,
        filters: SearchFilters | None = None,
    ) -> list[PartSearchMatch]:
        """Execute 3-stage hybrid search and attach grouped alternatives."""
        flt = filters or SearchFilters()
        bm25_k = float(self.db.get_config("search.bm25_k", "2.0") or 2.0)

        allowed_health = ["ACTIVE", "STALE", "PROBATION"]
        if flt.include_archived:
            allowed_health.append("ARCHIVED")
        if flt.include_sunset:
            allowed_health.append("SUNSET")
        health_placeholders = ",".join("?" for _ in allowed_health)
        where_clauses = [
            "status = 'ANALYZED'",
            "primary_repo_id IS NULL",
            f"repo_health IN ({health_placeholders})",
        ]
        params: list[object] = [*allowed_health]

        if flt.component_type:
            where_clauses.append("component_type = ?")
            params.append(flt.component_type)
        if flt.taxonomy_l1:
            where_clauses.append("taxonomy_l1 = ?")
            params.append(flt.taxonomy_l1)
        if flt.taxonomy_l2:
            where_clauses.append("taxonomy_l2 = ?")
            params.append(flt.taxonomy_l2)
        if flt.language:
            where_clauses.append("LOWER(main_language) = LOWER(?)")
            params.append(flt.language)
        if flt.max_dep_weight < 5:
            where_clauses.append("dependency_weight <= ?")
            params.append(flt.max_dep_weight)
        if flt.only_mcp:
            where_clauses.append("has_mcp_support = 1")
        if flt.only_prompts:
            where_clauses.append("has_reusable_prompts = 1")
        if flt.min_stars > 0:
            where_clauses.append("stars >= ?")
            params.append(flt.min_stars)

        sql = f"SELECT * FROM parts_catalog WHERE {' AND '.join(where_clauses)}"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return []

            row_by_id = {str(r["repo_id"]): r for r in rows}
            candidate_ids = list(row_by_id.keys())

            sem_scores = self.vector_retriever.score(query_vector, rows)
            kw_scores = self.keyword_retriever.score(conn, query, candidate_ids, bm25_k)
            rubric_scores = {
                rid: compute_rubric_score(row_by_id[rid], flt.sort_preference)
                for rid in candidate_ids
            }
            final_scores = self.fusion_strategy.fuse(
                candidate_ids, sem_scores, kw_scores, rubric_scores
            )
            for rid in candidate_ids:
                row = row_by_id[rid]
                adopt = row["adoption_status"]
                rating = row["user_rating"]
                if adopt == "ADOPTED" and rating is not None and float(rating) >= 4.0:
                    final_scores[rid] += 0.15
                elif adopt == "DROPPED" and rating is not None and float(rating) <= 2.0:
                    final_scores[rid] -= 0.25
                health = (
                    str(row["repo_health"] or "ACTIVE")
                    if "repo_health" in row.keys()
                    else "ACTIVE"
                )
                if health == "PROBATION":
                    final_scores[rid] -= 0.12
                elif health == "STALE":
                    final_scores[rid] -= 0.10

            top_ids = sorted(
                candidate_ids,
                key=lambda rid: (final_scores[rid], float(row_by_id[rid]["total_score"])),
                reverse=True,
            )[: flt.limit]

            alt_map = self._fetch_alternatives(conn, top_ids)
            review_map = self._fetch_latest_reviews(conn, top_ids)

        matches: list[PartSearchMatch] = []
        for rid in top_ids:
            row = row_by_id[rid]
            l2 = str(row["taxonomy_l2"])
            l1 = str(row["taxonomy_l1"])
            l2_label = TAXONOMY_L2_LABELS.get(l2, l2)
            matches.append(
                PartSearchMatch(
                    repo_id=rid,
                    url=str(row["url"]),
                    component_type=str(row["component_type"]),
                    taxonomy_l1=l1,
                    taxonomy_l2=l2,
                    taxonomy_label=f"{l1} > {l2_label}" if l1 else l2_label,
                    one_line_pitch=str(row["one_line_pitch"]),
                    problem_solved=str(row["problem_solved"]),
                    key_features=json.loads(row["key_features_json"]),
                    main_language=str(row["main_language"]),
                    dependency_weight=int(row["dependency_weight"]),
                    dependency_summary=str(row["dependency_summary"]),
                    final_rank_score=round(final_scores[rid], 4),
                    total_rubric=round(float(row["total_score"]), 2),
                    scores={
                        "final_rank_score": round(final_scores[rid], 4),
                        "total_rubric": round(float(row["total_score"]), 2),
                        **{key: round(float(row[f"score_{key}"]), 2) for key in RUBRIC_KEYS},
                    },
                    core_code_paths=json.loads(row["core_code_paths_json"]),
                    core_prompt_paths=json.loads(row["core_prompt_paths_json"]),
                    core_spec_paths=json.loads(row["core_spec_paths_json"]),
                    alternatives=alt_map.get(rid, []),
                    my_review=review_map.get(rid),
                    repo_health=(
                        str(row["repo_health"] or "ACTIVE")
                        if "repo_health" in row.keys()
                        else "ACTIVE"
                    ),
                    hygiene_flags=(
                        json.loads(row["hygiene_flags_json"] or "[]")
                        if "hygiene_flags_json" in row.keys()
                        else []
                    ),
                    metadata_days_ago=_compute_days_ago(
                        row["metadata_refreshed_at"]
                        if "metadata_refreshed_at" in row.keys()
                        else None
                    ),
                    analyzed_days_ago=_compute_days_ago(
                        row["ai_analyzed_at"] if "ai_analyzed_at" in row.keys() else None
                    ),
                    freshness_tier=_compute_freshness_tier(
                        _compute_days_ago(
                            row["ai_analyzed_at"] if "ai_analyzed_at" in row.keys() else None
                        )
                        if (
                            "ai_analyzed_at" in row.keys()
                            and row["ai_analyzed_at"] is not None
                        )
                        else _compute_days_ago(
                            row["metadata_refreshed_at"]
                            if "metadata_refreshed_at" in row.keys()
                            else None
                        )
                    ),
                )
            )
        return matches

    @staticmethod
    def _fetch_latest_reviews(
        conn: sqlite3.Connection,
        repo_ids: Sequence[str],
    ) -> dict[str, dict[str, object]]:
        if not repo_ids:
            return {}
        placeholders = ",".join("?" for _ in repo_ids)
        rows = conn.execute(
            f"""
            SELECT r.repo_id, r.project_name, r.adoption_status, r.satisfaction,
                   r.feedback_tags_json, r.review_note, r.created_at
            FROM part_reviews r
            INNER JOIN (
                SELECT repo_id, MAX(id) AS max_id
                FROM part_reviews
                WHERE repo_id IN ({placeholders})
                GROUP BY repo_id
            ) latest ON r.id = latest.max_id
            """,
            list(repo_ids),
        ).fetchall()
        return {
            str(r["repo_id"]): {
                "project_name": str(r["project_name"]),
                "adoption_status": str(r["adoption_status"]),
                "satisfaction": int(r["satisfaction"]),
                "feedback_tags": json.loads(r["feedback_tags_json"]),
                "review_note": str(r["review_note"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        }

    @staticmethod
    def _fetch_alternatives(
        conn: sqlite3.Connection,
        primary_ids: Sequence[str],
    ) -> dict[str, list[AlternativePart]]:
        if not primary_ids:
            return {}
        placeholders = ",".join("?" for _ in primary_ids)
        rows = conn.execute(
            f"""
            SELECT repo_id, primary_repo_id, total_score
            FROM parts_catalog
            WHERE status = 'ANALYZED' AND primary_repo_id IN ({placeholders})
            ORDER BY total_score DESC
            """,
            list(primary_ids),
        ).fetchall()
        grouped: dict[str, list[AlternativePart]] = {}
        for r in rows:
            pid = str(r["primary_repo_id"])
            grouped.setdefault(pid, []).append(
                AlternativePart(
                    repo_id=str(r["repo_id"]),
                    total_score=round(float(r["total_score"]), 2),
                )
            )
        return grouped
