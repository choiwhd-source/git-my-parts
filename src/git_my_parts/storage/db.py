"""SQLite WAL catalog persistence layer with FTS5 synchronization."""

import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from git_my_parts.models import (
    DEFAULT_AWESOME_SEEDS,
    DEFAULT_SEED_KEYWORDS,
    DEFAULT_SYSTEM_CONFIG,
    OFFICIAL_ENTERPRISE_ORGS,
    MissedViralLog,
    ModelTier,
    PartRecord,
    PartReview,
    QuotaUsage,
    RubricScores,
    StaticMetrics,
    TrendingPeriod,
    TrendingRepoItem,
    get_official_brand_owners,
    get_org_tier_owners,
)
from git_my_parts.scorer.summarizer import normalize_problem_solved

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_COMPACT_QUERY_STRIP_RE = re.compile(r"[\s\-_/]+")
_AUTO_RESOLVED_MISS_NOTES: dict[str, str] = {
    "RECENT_VIRAL_TIMING": "auto:normal_timing",
    "STAR_VELOCITY_SHORTFALL": "auto:star_gate_by_design",
}

_HYGIENE_ALL_WHERE = (
    "repo_health != 'SUNSET' "
    "AND (repo_health IN ('QUARANTINED', 'STALE', 'PROBATION', 'ARCHIVED') "
    "OR hygiene_flags_json LIKE '%ZOMBIE_HYPE%' "
    "OR needs_reanalysis = 1)"
)


def _sql_compact_expr(col: str) -> str:
    return f"LOWER(REPLACE(REPLACE(REPLACE(REPLACE({col}, ' ', ''), '-', ''), '_', ''), '/', ''))"


_SORT_ORDER_SQL: dict[str, str] = {
    "score": "total_score DESC, stars DESC, LOWER(repo_id) ASC",
    "score_asc": "total_score ASC, stars ASC, LOWER(repo_id) ASC",
    "added": "created_at DESC, LOWER(repo_id) ASC",
    "added_asc": "created_at ASC, LOWER(repo_id) ASC",
    "recent": "updated_at DESC, created_at DESC, LOWER(repo_id) ASC",
    "manual_summary": (
        "CASE "
        "WHEN manual_summarized_at IS NOT NULL THEN 0 "
        "WHEN status IN ('SKIPPED', 'PENDING') AND TRIM(COALESCE(one_line_pitch, '')) != '' THEN 1 "
        "ELSE 2 END ASC, "
        "COALESCE(manual_summarized_at, updated_at) DESC, "
        "updated_at DESC, LOWER(repo_id) ASC"
    ),
    "stars": "stars DESC, total_score DESC, LOWER(repo_id) ASC",
    "stars_asc": "stars ASC, total_score ASC, LOWER(repo_id) ASC",
    "usage": "COALESCE(user_rating, 0) DESC, use_count DESC, total_score DESC, LOWER(repo_id) ASC",
    "name": "LOWER(repo_id) ASC",
    "name_desc": "LOWER(repo_id) DESC",
}


# datetime() normalizes mixed space/ISO-8601 timestamps; NULL sorts first ascending.
_HYGIENE_SORT_SQL: dict[str, str] = {
    "name": _SORT_ORDER_SQL["name"],
    "name_desc": _SORT_ORDER_SQL["name_desc"],
    "stars": _SORT_ORDER_SQL["stars"],
    "stars_asc": _SORT_ORDER_SQL["stars_asc"],
    "refreshed": "datetime(metadata_refreshed_at) ASC, LOWER(repo_id) ASC",
    "refreshed_desc": "datetime(metadata_refreshed_at) DESC, LOWER(repo_id) ASC",
    "analyzed": "datetime(ai_analyzed_at) ASC, LOWER(repo_id) ASC",
    "analyzed_desc": "datetime(ai_analyzed_at) DESC, LOWER(repo_id) ASC",
}
HYGIENE_SORT_KEYS = frozenset(_HYGIENE_SORT_SQL)

_HYGIENE_DEFAULT_ORDER_SQL = """
    CASE repo_health
        WHEN 'QUARANTINED' THEN 0
        WHEN 'ARCHIVED' THEN 1
        WHEN 'STALE' THEN 2
        WHEN 'PROBATION' THEN 3
        ELSE 4
    END ASC,
    is_favorite DESC,
    use_count DESC,
    total_score DESC
"""


class CatalogDB:
    """Thread-safe SQLite WAL repository for parts catalog, FTS5, and metadata."""

    def __init__(self, db_path: Path | str, busy_timeout_ms: int = 5000) -> None:
        self.db_path = Path(db_path)
        self.busy_timeout_ms = busy_timeout_ms

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a configured SQLite connection with WAL and busy_timeout enabled."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
            conn.execute("PRAGMA foreign_keys = ON;")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Serialize write transactions with BEGIN IMMEDIATE to prevent SQLITE_BUSY."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def initialize(self) -> None:
        """Create schema tables/indexes and idempotently insert seed configs and keywords."""
        schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        with self.connect() as conn:
            conn.executescript(schema_sql)
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(parts_catalog)").fetchall()
            }
            if "user_rating" not in cols:
                conn.execute("ALTER TABLE parts_catalog ADD COLUMN user_rating REAL DEFAULT NULL")
            if "adoption_status" not in cols:
                conn.execute(
                    "ALTER TABLE parts_catalog ADD COLUMN adoption_status TEXT DEFAULT NULL"
                )
            if "is_favorite" not in cols:
                conn.execute("ALTER TABLE parts_catalog ADD COLUMN is_favorite INTEGER DEFAULT 0")
            if "skill_audit_json" not in cols:
                conn.execute(
                    "ALTER TABLE parts_catalog ADD COLUMN skill_audit_json TEXT DEFAULT ''"
                )
            if "manual_summarized_at" not in cols:
                conn.execute(
                    "ALTER TABLE parts_catalog "
                    "ADD COLUMN manual_summarized_at TIMESTAMP DEFAULT NULL"
                )
            if "community_source" not in cols:
                conn.execute(
                    "ALTER TABLE parts_catalog ADD COLUMN community_source TEXT DEFAULT ''"
                )
            hygiene_alters: tuple[tuple[str, str], ...] = (
                ("repo_health", "TEXT NOT NULL DEFAULT 'ACTIVE'"),
                ("health_reason", "TEXT DEFAULT ''"),
                ("hygiene_flags_json", "TEXT DEFAULT '[]'"),
                ("github_etag", "TEXT DEFAULT ''"),
                ("repo_created_at", "TIMESTAMP DEFAULT NULL"),
                ("repo_pushed_at", "TIMESTAMP DEFAULT NULL"),
                ("metadata_refreshed_at", "TIMESTAMP DEFAULT NULL"),
                ("ai_analyzed_at", "TIMESTAMP DEFAULT NULL"),
                ("analyzed_commit_sha", "TEXT DEFAULT ''"),
                ("readme_sha256", "TEXT DEFAULT ''"),
                ("needs_reanalysis", "INTEGER DEFAULT 0"),
                ("stars_at_analysis", "INTEGER DEFAULT 0"),
            )
            added_ai_analyzed_at = "ai_analyzed_at" not in cols
            for col_name, col_def in hygiene_alters:
                if col_name not in cols:
                    conn.execute(
                        f"ALTER TABLE parts_catalog ADD COLUMN {col_name} {col_def}"
                    )
            if added_ai_analyzed_at:
                conn.execute(
                    """
                    UPDATE parts_catalog
                    SET ai_analyzed_at = updated_at,
                        analyzed_commit_sha = last_commit_sha,
                        stars_at_analysis = stars
                    WHERE status = 'ANALYZED' AND ai_analyzed_at IS NULL
                    """
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parts_health ON parts_catalog(repo_health)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parts_reanalysis "
                "ON parts_catalog(needs_reanalysis) WHERE needs_reanalysis = 1"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parts_meta_refreshed "
                "ON parts_catalog(metadata_refreshed_at ASC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parts_manual_summarized_at "
                "ON parts_catalog(manual_summarized_at DESC) "
                "WHERE manual_summarized_at IS NOT NULL"
            )
            missed_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(missed_viral_logs)").fetchall()
            }
            if "status" not in missed_cols:
                conn.execute(
                    "ALTER TABLE missed_viral_logs "
                    "ADD COLUMN status TEXT NOT NULL DEFAULT 'OPEN'"
                )
            if "resolved_at" not in missed_cols:
                conn.execute(
                    "ALTER TABLE missed_viral_logs "
                    "ADD COLUMN resolved_at TIMESTAMP DEFAULT NULL"
                )
            if "resolved_note" not in missed_cols:
                conn.execute(
                    "ALTER TABLE missed_viral_logs "
                    "ADD COLUMN resolved_note TEXT DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_missed_status "
                "ON missed_viral_logs(status, id DESC)"
            )
        with self.write_tx() as conn:
            for key, value in DEFAULT_SYSTEM_CONFIG.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO system_config (config_key, config_value, updated_source)
                    VALUES (?, ?, 'seed')
                    """,
                    (key, value),
                )
            for keyword in DEFAULT_SEED_KEYWORDS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO dynamic_keywords
                        (keyword, track_target, is_active, added_source)
                    VALUES (?, 'track1', 1, 'seed')
                    """,
                    (keyword,),
                )
            for repo_id, label, query, active in DEFAULT_AWESOME_SEEDS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO awesome_seeds (
                        repo_id, url, domain_label, domain_query, is_active, added_source
                    ) VALUES (?, ?, ?, ?, ?, 'seed')
                    """,
                    (repo_id, f"https://github.com/{repo_id}", label, query, active),
                )

    def upsert_part(self, record: PartRecord) -> None:
        """Insert or update a PartRecord and keep parts_fts synchronized."""
        sm = record.static_metrics
        sc = record.scores
        key_features_json = json.dumps(record.key_features, ensure_ascii=False)
        skill_audit_json = (
            json.dumps(record.skill_audit, ensure_ascii=False) if record.skill_audit else ""
        )
        hygiene_flags_json = json.dumps(record.hygiene_flags, ensure_ascii=False)
        with self.write_tx() as conn:
            existing_row = conn.execute(
                "SELECT repo_id, repo_health FROM parts_catalog "
                "WHERE LOWER(repo_id) = LOWER(?) "
                "ORDER BY (repo_id = ?) DESC LIMIT 1",
                (record.repo_id, record.repo_id),
            ).fetchone()
            # Soft-tombstone guard: crawlers must never overwrite SUNSET/QUARANTINED with PENDING.
            if (
                existing_row is not None
                and record.status == "PENDING"
                and str(existing_row["repo_health"] or "ACTIVE") in {"SUNSET", "QUARANTINED"}
            ):
                return
            canonical_repo_id = (
                str(existing_row["repo_id"]) if existing_row is not None else record.repo_id
            )
            conn.execute(
                """
                INSERT INTO parts_catalog (
                    repo_id, url, default_branch, source_track, priority, status,
                    last_commit_sha, stars, forks, main_language, dependency_weight,
                    dependency_summary, has_tests, is_valuable_prob, is_standalone_component,
                    has_mcp_support, has_reusable_prompts, component_type, taxonomy_l1,
                    taxonomy_l2, score_quality, score_performance, score_trend,
                    score_compatibility, score_maintenance, score_lightness,
                    score_future_value, total_score, confidence, core_code_paths_json,
                    core_prompt_paths_json, core_spec_paths_json, one_line_pitch,
                    problem_solved, key_features_json, embedding_blob, primary_repo_id,
                    drop_stage, drop_reason, use_count, last_used_at,
                    user_rating, adoption_status, analyzed_by,
                    is_provisional, needs_review, skill_audit_json,
                    repo_health, health_reason, hygiene_flags_json, github_etag,
                    repo_created_at, repo_pushed_at, metadata_refreshed_at,
                    ai_analyzed_at, analyzed_commit_sha, readme_sha256,
                    needs_reanalysis, stars_at_analysis,
                    retry_count, next_retry_at,
                    error_message, manual_summarized_at, community_source, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?, CURRENT_TIMESTAMP
                )
                ON CONFLICT(repo_id) DO UPDATE SET
                    url = excluded.url,
                    default_branch = excluded.default_branch,
                    source_track = excluded.source_track,
                    priority = excluded.priority,
                    status = excluded.status,
                    last_commit_sha = excluded.last_commit_sha,
                    stars = excluded.stars,
                    forks = excluded.forks,
                    main_language = excluded.main_language,
                    dependency_weight = excluded.dependency_weight,
                    dependency_summary = excluded.dependency_summary,
                    has_tests = excluded.has_tests,
                    is_valuable_prob = excluded.is_valuable_prob,
                    is_standalone_component = excluded.is_standalone_component,
                    has_mcp_support = excluded.has_mcp_support,
                    has_reusable_prompts = excluded.has_reusable_prompts,
                    component_type = excluded.component_type,
                    taxonomy_l1 = excluded.taxonomy_l1,
                    taxonomy_l2 = excluded.taxonomy_l2,
                    score_quality = excluded.score_quality,
                    score_performance = excluded.score_performance,
                    score_trend = excluded.score_trend,
                    score_compatibility = excluded.score_compatibility,
                    score_maintenance = excluded.score_maintenance,
                    score_lightness = excluded.score_lightness,
                    score_future_value = excluded.score_future_value,
                    total_score = excluded.total_score,
                    confidence = excluded.confidence,
                    core_code_paths_json = excluded.core_code_paths_json,
                    core_prompt_paths_json = excluded.core_prompt_paths_json,
                    core_spec_paths_json = excluded.core_spec_paths_json,
                    one_line_pitch = excluded.one_line_pitch,
                    problem_solved = excluded.problem_solved,
                    key_features_json = excluded.key_features_json,
                    embedding_blob = excluded.embedding_blob,
                    primary_repo_id = excluded.primary_repo_id,
                    drop_stage = excluded.drop_stage,
                    drop_reason = excluded.drop_reason,
                    user_rating = COALESCE(excluded.user_rating, parts_catalog.user_rating),
                    adoption_status = COALESCE(
                        excluded.adoption_status, parts_catalog.adoption_status
                    ),
                    analyzed_by = excluded.analyzed_by,
                    is_provisional = excluded.is_provisional,
                    needs_review = excluded.needs_review,
                    skill_audit_json = excluded.skill_audit_json,
                    repo_health = excluded.repo_health,
                    health_reason = excluded.health_reason,
                    hygiene_flags_json = excluded.hygiene_flags_json,
                    github_etag = CASE
                        WHEN excluded.github_etag != '' THEN excluded.github_etag
                        ELSE parts_catalog.github_etag
                    END,
                    repo_created_at = COALESCE(
                        excluded.repo_created_at, parts_catalog.repo_created_at
                    ),
                    repo_pushed_at = COALESCE(
                        excluded.repo_pushed_at, parts_catalog.repo_pushed_at
                    ),
                    metadata_refreshed_at = COALESCE(
                        excluded.metadata_refreshed_at, parts_catalog.metadata_refreshed_at
                    ),
                    ai_analyzed_at = COALESCE(
                        excluded.ai_analyzed_at, parts_catalog.ai_analyzed_at
                    ),
                    analyzed_commit_sha = CASE
                        WHEN excluded.analyzed_commit_sha != '' THEN excluded.analyzed_commit_sha
                        ELSE parts_catalog.analyzed_commit_sha
                    END,
                    readme_sha256 = CASE
                        WHEN excluded.readme_sha256 != '' THEN excluded.readme_sha256
                        ELSE parts_catalog.readme_sha256
                    END,
                    needs_reanalysis = excluded.needs_reanalysis,
                    stars_at_analysis = CASE
                        WHEN excluded.stars_at_analysis > 0 THEN excluded.stars_at_analysis
                        ELSE parts_catalog.stars_at_analysis
                    END,
                    retry_count = excluded.retry_count,
                    next_retry_at = excluded.next_retry_at,
                    error_message = excluded.error_message,
                    manual_summarized_at = COALESCE(
                        excluded.manual_summarized_at, parts_catalog.manual_summarized_at
                    ),
                    community_source = CASE
                        WHEN excluded.community_source != '' THEN excluded.community_source
                        ELSE parts_catalog.community_source
                    END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    canonical_repo_id,
                    record.url,
                    record.default_branch,
                    record.source_track,
                    record.priority,
                    record.status,
                    record.last_commit_sha,
                    sm.stars,
                    sm.forks,
                    sm.main_language,
                    sm.dependency_weight,
                    sm.dependency_summary,
                    int(sm.has_tests),
                    record.is_valuable_prob,
                    int(record.is_standalone_component),
                    int(record.has_mcp_support),
                    int(record.has_reusable_prompts),
                    record.component_type,
                    record.taxonomy_l1,
                    record.taxonomy_l2,
                    sc.quality,
                    sc.performance,
                    sc.trend,
                    sc.compatibility,
                    sc.maintenance,
                    sc.lightness,
                    sc.future_value,
                    sc.total_score,
                    sc.confidence,
                    json.dumps(record.core_code_paths, ensure_ascii=False),
                    json.dumps(record.core_prompt_paths, ensure_ascii=False),
                    json.dumps(record.core_spec_paths, ensure_ascii=False),
                    record.one_line_pitch,
                    record.problem_solved,
                    key_features_json,
                    record.embedding_blob,
                    record.primary_repo_id,
                    record.drop_stage,
                    record.drop_reason,
                    record.use_count,
                    record.last_used_at,
                    record.user_rating,
                    record.adoption_status,
                    record.analyzed_by,
                    int(record.is_provisional),
                    int(record.needs_review),
                    skill_audit_json,
                    record.repo_health,
                    record.health_reason,
                    hygiene_flags_json,
                    record.github_etag,
                    record.repo_created_at,
                    record.repo_pushed_at,
                    record.metadata_refreshed_at,
                    record.ai_analyzed_at,
                    record.analyzed_commit_sha,
                    record.readme_sha256,
                    int(record.needs_reanalysis),
                    record.stars_at_analysis,
                    record.retry_count,
                    record.next_retry_at,
                    record.error_message,
                    record.manual_summarized_at,
                    record.community_source,
                ),
            )
            conn.execute("DELETE FROM parts_fts WHERE repo_id = ?", (canonical_repo_id,))
            if record.status == "ANALYZED":
                conn.execute(
                    """
                    INSERT INTO parts_fts (
                        repo_id, one_line_pitch, problem_solved, key_features_json,
                        component_type, taxonomy_l1, taxonomy_l2, main_language
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_repo_id,
                        record.one_line_pitch,
                        record.problem_solved,
                        key_features_json,
                        record.component_type,
                        record.taxonomy_l1,
                        record.taxonomy_l2,
                        sm.main_language,
                    ),
                )

    def get_part(self, repo_id: str) -> PartRecord | None:
        """Fetch a single PartRecord by repo_id (case-insensitive), or None if not found."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM parts_catalog WHERE LOWER(repo_id) = LOWER(?) "
                "ORDER BY (repo_id = ?) DESC LIMIT 1",
                (repo_id, repo_id),
            ).fetchone()
        if row is None:
            return None
        return _row_to_part(row)

    def deduplicate_case_collisions(self) -> int:
        """Merge legacy parts_catalog rows that differ only by repo_id casing."""
        merged_count = 0
        with self.write_tx() as conn:
            dup_groups = conn.execute(
                "SELECT LOWER(repo_id) AS lkey FROM parts_catalog "
                "GROUP BY lkey HAVING COUNT(*) > 1"
            ).fetchall()
            for grp in dup_groups:
                rows = conn.execute(
                    """
                    SELECT * FROM parts_catalog
                    WHERE LOWER(repo_id) = ?
                    ORDER BY (status = 'ANALYZED') DESC,
                             total_score DESC,
                             use_count DESC,
                             updated_at DESC,
                             repo_id ASC
                    """,
                    (str(grp["lkey"]),),
                ).fetchall()
                if len(rows) < 2:
                    continue
                survivor = rows[0]
                survivor_id = str(survivor["repo_id"])
                total_uses = sum(int(r["use_count"] or 0) for r in rows)
                user_rating = next(
                    (r["user_rating"] for r in rows if r["user_rating"] is not None),
                    None,
                )
                adoption_status = next(
                    (r["adoption_status"] for r in rows if r["adoption_status"] is not None),
                    None,
                )
                is_favorite = int(any(r["is_favorite"] for r in rows))
                manual_summarized_at = next(
                    (
                        r["manual_summarized_at"]
                        for r in rows
                        if r["manual_summarized_at"] is not None
                    ),
                    None,
                )
                conn.execute(
                    """
                    UPDATE parts_catalog
                    SET use_count = ?,
                        user_rating = COALESCE(user_rating, ?),
                        adoption_status = COALESCE(adoption_status, ?),
                        is_favorite = ?,
                        manual_summarized_at = COALESCE(manual_summarized_at, ?),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE repo_id = ?
                    """,
                    (
                        total_uses,
                        user_rating,
                        adoption_status,
                        is_favorite,
                        manual_summarized_at,
                        survivor_id,
                    ),
                )
                for dup in rows[1:]:
                    dup_id = str(dup["repo_id"])
                    conn.execute(
                        "UPDATE part_reviews SET repo_id = ? WHERE repo_id = ?",
                        (survivor_id, dup_id),
                    )
                    conn.execute(
                        "UPDATE missed_viral_logs SET repo_id = ? WHERE repo_id = ?",
                        (survivor_id, dup_id),
                    )
                    conn.execute("DELETE FROM parts_fts WHERE repo_id = ?", (dup_id,))
                    conn.execute("DELETE FROM parts_catalog WHERE repo_id = ?", (dup_id,))
                    merged_count += 1
                conn.execute("DELETE FROM parts_fts WHERE repo_id = ?", (survivor_id,))
                if str(survivor["status"]) == "ANALYZED":
                    conn.execute(
                        """
                        INSERT INTO parts_fts (
                            repo_id, one_line_pitch, problem_solved, key_features_json,
                            component_type, taxonomy_l1, taxonomy_l2, main_language
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            survivor_id,
                            survivor["one_line_pitch"],
                            survivor["problem_solved"],
                            survivor["key_features_json"],
                            survivor["component_type"],
                            survivor["taxonomy_l1"],
                            survivor["taxonomy_l2"],
                            survivor["main_language"],
                        ),
                    )
        return merged_count

    def increment_use_count(self, repo_id: str) -> bool:
        """Increment use_count and update last_used_at; return True if row existed."""
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE parts_catalog
                SET use_count = use_count + 1,
                    last_used_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE repo_id = ?
                """,
                (repo_id,),
            )
            return cur.rowcount > 0

    def mark_manual_summarized(self, repo_id: str) -> bool:
        """Record manual AI summary generation/regeneration timestamp for sorting."""
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE parts_catalog
                SET manual_summarized_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE repo_id = ?
                """,
                (repo_id,),
            )
            return cur.rowcount > 0

    def record_quota_call(
        self,
        usage_date: str,
        model_tier: ModelTier,
        daily_limit: int,
        is_p0: bool = False,
    ) -> QuotaUsage:
        """Atomically increment daily quota usage and return the updated counter."""
        p0_inc = 1 if is_p0 else 0
        batch_inc = 0 if is_p0 else 1
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO quota_usage (usage_date, model_tier, p0_calls, batch_calls, daily_limit)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(usage_date, model_tier) DO UPDATE SET
                    p0_calls = p0_calls + excluded.p0_calls,
                    batch_calls = batch_calls + excluded.batch_calls,
                    daily_limit = excluded.daily_limit
                """,
                (usage_date, model_tier, p0_inc, batch_inc, daily_limit),
            )
            row = conn.execute(
                """
                SELECT usage_date, model_tier, p0_calls, batch_calls, daily_limit
                FROM quota_usage
                WHERE usage_date = ? AND model_tier = ?
                """,
                (usage_date, model_tier),
            ).fetchone()
        return QuotaUsage(
            usage_date=row["usage_date"],
            model_tier=row["model_tier"],
            p0_calls=row["p0_calls"],
            batch_calls=row["batch_calls"],
            daily_limit=row["daily_limit"],
        )

    def get_quota_usage(self, usage_date: str, model_tier: ModelTier) -> QuotaUsage | None:
        """Return QuotaUsage for a given date and model tier, or None."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT usage_date, model_tier, p0_calls, batch_calls, daily_limit
                FROM quota_usage
                WHERE usage_date = ? AND model_tier = ?
                """,
                (usage_date, model_tier),
            ).fetchone()
        if row is None:
            return None
        return QuotaUsage(
            usage_date=row["usage_date"],
            model_tier=row["model_tier"],
            p0_calls=row["p0_calls"],
            batch_calls=row["batch_calls"],
            daily_limit=row["daily_limit"],
        )

    def log_missed_viral(self, log: MissedViralLog) -> int:
        """Upsert a Why-Missed diagnostic entry; auto-resolve non-actionable timing/gate logs."""
        topics_json = json.dumps(log.repo_topics, ensure_ascii=False)
        auto_note = _AUTO_RESOLVED_MISS_NOTES.get(log.miss_category)
        target_status = "RESOLVED" if auto_note else "OPEN"
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT id FROM missed_viral_logs "
                "WHERE LOWER(repo_id) = LOWER(?) AND status = 'OPEN' "
                "ORDER BY id DESC LIMIT 1",
                (log.repo_id,),
            ).fetchone()
            if existing is None and target_status == "RESOLVED":
                existing = conn.execute(
                    "SELECT id FROM missed_viral_logs "
                    "WHERE LOWER(repo_id) = LOWER(?) AND status = 'RESOLVED' "
                    "ORDER BY id DESC LIMIT 1",
                    (log.repo_id,),
                ).fetchone()
            if existing is not None:
                row_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE missed_viral_logs
                    SET url = ?,
                        miss_category = ?,
                        diagnostic_detail = ?,
                        repo_topics_json = ?,
                        stars_at_discovery = ?,
                        recovered_total_score = ?,
                        status = ?,
                        resolved_at = CASE WHEN ? = 'RESOLVED' THEN CURRENT_TIMESTAMP ELSE NULL END,
                        resolved_note = ?,
                        reported_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        log.url,
                        log.miss_category,
                        log.diagnostic_detail,
                        topics_json,
                        log.stars_at_discovery,
                        log.recovered_total_score,
                        target_status,
                        target_status,
                        auto_note or "",
                        row_id,
                    ),
                )
                return row_id
            cur = conn.execute(
                """
                INSERT INTO missed_viral_logs (
                    repo_id, url, miss_category, diagnostic_detail,
                    repo_topics_json, stars_at_discovery, recovered_total_score,
                    status, resolved_at, resolved_note
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?,
                    CASE WHEN ? = 'RESOLVED' THEN CURRENT_TIMESTAMP ELSE NULL END,
                    ?
                )
                """,
                (
                    log.repo_id,
                    log.url,
                    log.miss_category,
                    log.diagnostic_detail,
                    topics_json,
                    log.stars_at_discovery,
                    log.recovered_total_score,
                    target_status,
                    target_status,
                    auto_note or "",
                ),
            )
            return int(cur.lastrowid)

    def get_config(self, key: str, default: str | None = None) -> str | None:
        """Retrieve a dynamic config value from system_config."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT config_value FROM system_config WHERE config_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return default
        return str(row["config_value"])

    def set_config(self, key: str, value: str, source: str = "manual") -> None:
        """Upsert a dynamic config value in system_config."""
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO system_config (config_key, config_value, updated_source, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(config_key) DO UPDATE SET
                    config_value = excluded.config_value,
                    updated_source = excluded.updated_source,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, value, source),
            )

    def get_active_keywords(self, track: str = "track1") -> list[str]:
        """Return active keywords targeting the specified track or 'both'."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT keyword FROM dynamic_keywords
                WHERE is_active = 1 AND track_target IN (?, 'both')
                ORDER BY keyword
                """,
                (track,),
            ).fetchall()
        return [str(row["keyword"]) for row in rows]

    @staticmethod
    def _build_list_parts_where(
        *,
        status: str | None = None,
        component_type: str | None = None,
        needs_review: bool | None = None,
        favorite: bool | None = None,
        min_stars: int = 0,
        query: str | None = None,
        include_excluded: bool = True,
        source_track: str | None = None,
        org_tier: str | None = None,
        org_brand: str | None = None,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if status == "EXCLUDED":
            clauses.append(
                "status = 'SKIPPED' AND drop_reason IN ('user_excluded', 'marked_collection_noise')"
            )
        elif status == "SKIPPED":
            clauses.append(
                "status = 'SKIPPED' AND "
                "drop_reason NOT IN ('user_excluded', 'marked_collection_noise')"
            )
        elif status:
            clauses.append("status = ?")
            params.append(status)
        elif not include_excluded:
            clauses.append(
                "NOT (status = 'SKIPPED' AND "
                "drop_reason IN ('user_excluded', 'marked_collection_noise'))"
            )
        if component_type:
            clauses.append("component_type = ?")
            params.append(component_type)
        if needs_review is not None:
            clauses.append("needs_review = ?")
            params.append(int(needs_review))
        if favorite is not None:
            clauses.append("is_favorite = ?")
            params.append(int(favorite))
        if min_stars > 0:
            clauses.append("stars >= ?")
            params.append(min_stars)
        if source_track == "auto":
            clauses.append("source_track IN ('trend', 'evergreen')")
        elif source_track in {"manual", "trend", "evergreen"}:
            clauses.append("source_track = ?")
            params.append(source_track)
        if owners := get_org_tier_owners(org_tier):
            placeholders = ",".join("?" for _ in owners)
            clauses.append(
                f"LOWER(SUBSTR(repo_id, 1, INSTR(repo_id, '/') - 1)) IN ({placeholders})"
            )
            params.extend(owners)
        if brand_owners := get_official_brand_owners(org_brand):
            placeholders = ",".join("?" for _ in brand_owners)
            clauses.append(
                f"LOWER(SUBSTR(repo_id, 1, INSTR(repo_id, '/') - 1)) IN ({placeholders})"
            )
            params.extend(brand_owners)
        if query and query.strip():
            like = f"%{query.strip()}%"
            search_clauses = [
                "repo_id LIKE ?",
                "one_line_pitch LIKE ?",
                "problem_solved LIKE ?",
                "key_features_json LIKE ?",
            ]
            search_params: list[object] = [like, like, like, like]
            compact_q = _COMPACT_QUERY_STRIP_RE.sub("", query).lower()
            if compact_q:
                compact_like = f"%{compact_q}%"
                for col in ("repo_id", "one_line_pitch", "problem_solved", "key_features_json"):
                    search_clauses.append(f"{_sql_compact_expr(col)} LIKE ?")
                    search_params.append(compact_like)
            clauses.append(f"({' OR '.join(search_clauses)})")
            params.extend(search_params)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def count_parts(
        self,
        *,
        status: str | None = None,
        component_type: str | None = None,
        needs_review: bool | None = None,
        favorite: bool | None = None,
        min_stars: int = 0,
        query: str | None = None,
        include_excluded: bool = True,
        source_track: str | None = None,
        org_tier: str | None = None,
        org_brand: str | None = None,
    ) -> int:
        """Count catalog parts matching the same filter criteria as list_parts."""
        where_sql, params = self._build_list_parts_where(
            status=status,
            component_type=component_type,
            needs_review=needs_review,
            favorite=favorite,
            min_stars=min_stars,
            query=query,
            include_excluded=include_excluded,
            source_track=source_track,
            org_tier=org_tier,
            org_brand=org_brand,
        )
        sql = f"SELECT COUNT(*) FROM parts_catalog {where_sql}"
        with self.connect() as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    def list_parts(
        self,
        *,
        status: str | None = None,
        component_type: str | None = None,
        needs_review: bool | None = None,
        favorite: bool | None = None,
        min_stars: int = 0,
        query: str | None = None,
        limit: int = 100,
        offset: int = 0,
        include_excluded: bool = True,
        source_track: str | None = None,
        org_tier: str | None = None,
        org_brand: str | None = None,
        sort_by: str = "score",
    ) -> list[PartRecord]:
        """List catalog parts filtered by status, type, review flag, stars, or text."""
        where_sql, params = self._build_list_parts_where(
            status=status,
            component_type=component_type,
            needs_review=needs_review,
            favorite=favorite,
            min_stars=min_stars,
            query=query,
            include_excluded=include_excluded,
            source_track=source_track,
            org_tier=org_tier,
            org_brand=org_brand,
        )
        order_sql = _SORT_ORDER_SQL.get(sort_by, _SORT_ORDER_SQL["score"])
        safe_limit = max(1, limit)
        safe_offset = max(0, offset)
        sql = f"SELECT * FROM parts_catalog {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?"
        params.extend([safe_limit, safe_offset])
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_part(r) for r in rows]

    def get_official_brand_counts(
        self, *, include_excluded: bool = False
    ) -> list[tuple[str, int]]:
        """Return (brand_name, count) pairs for official enterprise repos present in DB."""
        owners = tuple(OFFICIAL_ENTERPRISE_ORGS.keys())
        placeholders = ",".join("?" for _ in owners)
        excl_clause = (
            ""
            if include_excluded
            else (
                "AND NOT (status = 'SKIPPED' AND "
                "drop_reason IN ('user_excluded', 'marked_collection_noise')) "
            )
        )
        sql = (
            f"SELECT LOWER(SUBSTR(repo_id, 1, INSTR(repo_id, '/') - 1)) AS owner, "
            f"COUNT(*) AS cnt "
            f"FROM parts_catalog "
            f"WHERE LOWER(SUBSTR(repo_id, 1, INSTR(repo_id, '/') - 1)) IN ({placeholders}) "
            f"{excl_clause}"
            f"GROUP BY owner"
        )
        counts: dict[str, int] = {}
        with self.connect() as conn:
            for row in conn.execute(sql, owners).fetchall():
                brand = OFFICIAL_ENTERPRISE_ORGS.get(str(row["owner"]))
                if brand:
                    counts[brand] = counts.get(brand, 0) + int(row["cnt"])
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    def set_favorite(self, repo_id: str, value: bool) -> bool:
        """Set the favorite flag; return False when the repo is not in the catalog."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE parts_catalog SET is_favorite = ? WHERE repo_id = ?",
                (int(value), repo_id),
            )
            return cur.rowcount > 0

    def delete_part(self, repo_id: str) -> bool:
        """Delete a part from parts_catalog, parts_fts, and clear child references."""
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE parts_catalog SET primary_repo_id = NULL WHERE primary_repo_id = ?",
                (repo_id,),
            )
            conn.execute("DELETE FROM parts_fts WHERE repo_id = ?", (repo_id,))
            cur = conn.execute("DELETE FROM parts_catalog WHERE repo_id = ?", (repo_id,))
            return cur.rowcount > 0

    def repair_list_string_summaries(self) -> int:
        """Convert legacy Python list-repr problem_solved strings into newline text (0 tokens)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT repo_id, status, problem_solved FROM parts_catalog "
                "WHERE problem_solved LIKE '[%'"
            ).fetchall()
        repaired = 0
        with self.write_tx() as conn:
            for row in rows:
                orig = str(row["problem_solved"] or "")
                fixed = normalize_problem_solved(orig)
                if fixed != orig:
                    conn.execute(
                        "UPDATE parts_catalog SET problem_solved = ? WHERE repo_id = ?",
                        (fixed, row["repo_id"]),
                    )
                    if row["status"] == "ANALYZED":
                        conn.execute(
                            "UPDATE parts_fts SET problem_solved = ? WHERE repo_id = ?",
                            (fixed, row["repo_id"]),
                        )
                    repaired += 1
        return repaired

    def get_catalog_stats(self) -> dict[str, int]:
        """Return aggregate counts by status and review flags in a single pass."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status = 'ANALYZED' THEN 1 ELSE 0 END), 0) AS analyzed,
                    COALESCE(SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END), 0) AS pending,
                    COALESCE(SUM(
                        CASE WHEN status = 'SKIPPED'
                             AND drop_reason NOT IN ('user_excluded', 'marked_collection_noise')
                        THEN 1 ELSE 0 END
                    ), 0) AS skipped,
                    COALESCE(SUM(
                        CASE WHEN status = 'SKIPPED'
                             AND drop_reason IN ('user_excluded', 'marked_collection_noise')
                        THEN 1 ELSE 0 END
                    ), 0) AS excluded,
                    COALESCE(SUM(CASE WHEN needs_review = 1 THEN 1 ELSE 0 END), 0) AS needs_review,
                    COALESCE(SUM(CASE WHEN is_provisional = 1 THEN 1 ELSE 0 END), 0) AS provisional
                FROM parts_catalog
                """
            ).fetchone()
        return {
            "total": int(row["total"]),
            "analyzed": int(row["analyzed"]),
            "pending": int(row["pending"]),
            "skipped": int(row["skipped"]),
            "excluded": int(row["excluded"]),
            "needs_review": int(row["needs_review"]),
            "provisional": int(row["provisional"]),
        }

    def list_all_config(self) -> dict[str, str]:
        """Return all key-value pairs from system_config."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT config_key, config_value FROM system_config ORDER BY config_key"
            ).fetchall()
        return {str(r["config_key"]): str(r["config_value"]) for r in rows}

    def list_all_keywords(self) -> list[dict[str, object]]:
        """Return all rows from dynamic_keywords."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT keyword, track_target, is_active, added_source, created_at
                FROM dynamic_keywords
                ORDER BY is_active DESC, keyword ASC
                """
            ).fetchall()
        return [
            {
                "keyword": str(r["keyword"]),
                "track_target": str(r["track_target"]),
                "is_active": bool(r["is_active"]),
                "added_source": str(r["added_source"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def toggle_keyword(self, keyword: str, is_active: bool) -> bool:
        """Enable or disable a dynamic collection keyword."""
        with self.write_tx() as conn:
            cur = conn.execute(
                "UPDATE dynamic_keywords SET is_active = ? WHERE keyword = ?",
                (int(is_active), keyword),
            )
            return cur.rowcount > 0

    def add_blocked_keyword(self, keyword: str, source: str = "manual") -> bool:
        """Add or reactivate a zero-token blocked keyword (normalized lowercase)."""
        norm = keyword.strip().lower()
        if not norm:
            return False
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO blocked_keywords (keyword, is_active, added_source)
                VALUES (?, 1, ?)
                ON CONFLICT(keyword) DO UPDATE SET
                    is_active = 1,
                    added_source = excluded.added_source
                """,
                (norm, source),
            )
        return True

    def list_blocked_keywords(self) -> list[dict[str, object]]:
        """Return all rows from blocked_keywords."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT keyword, is_active, added_source, created_at
                FROM blocked_keywords
                ORDER BY is_active DESC, keyword ASC
                """
            ).fetchall()
        return [
            {
                "keyword": str(r["keyword"]),
                "is_active": bool(r["is_active"]),
                "added_source": str(r["added_source"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def list_active_blocked_keywords(self) -> list[str]:
        """Return active blocked keywords as lowercase strings."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT keyword FROM blocked_keywords WHERE is_active = 1 ORDER BY keyword"
            ).fetchall()
        return [str(r["keyword"]) for r in rows]

    def toggle_blocked_keyword(self, keyword: str, is_active: bool) -> bool:
        """Enable or disable a blocked keyword."""
        with self.write_tx() as conn:
            cur = conn.execute(
                "UPDATE blocked_keywords SET is_active = ? WHERE keyword = ?",
                (int(is_active), keyword.strip().lower()),
            )
            return cur.rowcount > 0

    def delete_blocked_keyword(self, keyword: str) -> bool:
        """Delete a blocked keyword."""
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM blocked_keywords WHERE keyword = ?",
                (keyword.strip().lower(),),
            )
            return cur.rowcount > 0

    def list_missed_viral_logs(
        self,
        limit: int = 50,
        status: str | None = "OPEN",
    ) -> list[dict[str, object]]:
        """Return recent entries from missed_viral_logs filtered by status."""
        where_clause = ""
        params: list[object] = []
        if status in ("OPEN", "RESOLVED"):
            where_clause = "WHERE status = ?"
            params.append(status)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, repo_id, url, miss_category, diagnostic_detail,
                       stars_at_discovery, recovered_total_score,
                       status, resolved_at, resolved_note, reported_at
                FROM missed_viral_logs
                {where_clause}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "repo_id": str(r["repo_id"]),
                "url": str(r["url"]),
                "miss_category": str(r["miss_category"]),
                "diagnostic_detail": str(r["diagnostic_detail"]),
                "stars_at_discovery": int(r["stars_at_discovery"]),
                "recovered_total_score": float(r["recovered_total_score"]),
                "status": str(r["status"]),
                "resolved_at": str(r["resolved_at"] or ""),
                "resolved_note": str(r["resolved_note"] or ""),
                "reported_at": str(r["reported_at"]),
            }
            for r in rows
        ]

    def count_missed_viral_logs(self) -> dict[str, int]:
        """Return OPEN/RESOLVED/ALL counts for missed_viral_logs."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END) AS open_cnt,
                    SUM(CASE WHEN status = 'RESOLVED' THEN 1 ELSE 0 END) AS resolved_cnt,
                    COUNT(*) AS total_cnt
                FROM missed_viral_logs
                """
            ).fetchone()
        return {
            "OPEN": int(row["open_cnt"] or 0) if row else 0,
            "RESOLVED": int(row["resolved_cnt"] or 0) if row else 0,
            "ALL": int(row["total_cnt"] or 0) if row else 0,
        }

    def resolve_missed_viral_log(self, log_id: int, note: str = "") -> bool:
        """Mark a missed_viral_logs entry as RESOLVED."""
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE missed_viral_logs
                SET status = 'RESOLVED',
                    resolved_at = CURRENT_TIMESTAMP,
                    resolved_note = ?
                WHERE id = ?
                """,
                (note.strip(), log_id),
            )
            return cur.rowcount > 0

    def reopen_missed_viral_log(self, log_id: int) -> bool:
        """Reopen a RESOLVED missed_viral_logs entry back to OPEN."""
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE missed_viral_logs
                SET status = 'OPEN',
                    resolved_at = NULL,
                    resolved_note = ''
                WHERE id = ?
                """,
                (log_id,),
            )
            return cur.rowcount > 0

    def add_part_review(self, review: PartReview) -> int:
        """Persist a part review and update cached user_rating/adoption_status."""
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO part_reviews (
                    repo_id, project_name, adoption_status, satisfaction,
                    feedback_tags_json, review_note
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    review.repo_id,
                    review.project_name,
                    review.adoption_status,
                    review.satisfaction,
                    json.dumps(review.feedback_tags, ensure_ascii=False),
                    review.review_note,
                ),
            )
            conn.execute(
                """
                UPDATE parts_catalog
                SET user_rating = ?,
                    adoption_status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE repo_id = ?
                """,
                (float(review.satisfaction), review.adoption_status, review.repo_id),
            )
            if review.adoption_status == "DROPPED":
                norm_tags = {t.strip().lower() for t in review.feedback_tags}
                if "security_risk" in norm_tags:
                    conn.execute(
                        """
                        UPDATE parts_catalog
                        SET repo_health = 'QUARANTINED',
                            health_reason = 'user_dropped_security_risk',
                            needs_review = 1,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE repo_id = ?
                        """,
                        (review.repo_id,),
                    )
                elif "broken" in norm_tags:
                    conn.execute(
                        """
                        UPDATE parts_catalog
                        SET repo_health = 'SUNSET',
                            health_reason = 'user_dropped_broken',
                            updated_at = CURRENT_TIMESTAMP
                        WHERE repo_id = ?
                        """,
                        (review.repo_id,),
                    )
            return int(cur.lastrowid)

    def update_repo_health(
        self,
        repo_id: str,
        repo_health: str,
        *,
        health_reason: str = "",
        hygiene_flags: list[str] | None = None,
        needs_review: bool | None = None,
        needs_reanalysis: bool | None = None,
    ) -> bool:
        """Update lifecycle health state and optional flags for a repository."""
        sets = [
            "repo_health = ?",
            "health_reason = ?",
            "updated_at = CURRENT_TIMESTAMP",
        ]
        params: list[object] = [repo_health, health_reason]
        if hygiene_flags is not None:
            sets.append("hygiene_flags_json = ?")
            params.append(json.dumps(hygiene_flags, ensure_ascii=False))
        if needs_review is not None:
            sets.append("needs_review = ?")
            params.append(int(needs_review))
        if needs_reanalysis is not None:
            sets.append("needs_reanalysis = ?")
            params.append(int(needs_reanalysis))
        params.append(repo_id)
        with self.write_tx() as conn:
            cur = conn.execute(
                f"UPDATE parts_catalog SET {', '.join(sets)} WHERE repo_id = ?",
                params,
            )
            return cur.rowcount > 0

    def mark_core_paths_drifted(self, repo_id: str) -> bool:
        """Flag a repository for reanalysis after a HEAD 404 -> commit SHA fallback."""
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT hygiene_flags_json FROM parts_catalog WHERE repo_id = ?",
                (repo_id,),
            ).fetchone()
            if row is None:
                return False
            flags = json.loads(row["hygiene_flags_json"] or "[]")
            if "CORE_PATHS_DRIFTED" not in flags:
                flags.append("CORE_PATHS_DRIFTED")
            conn.execute(
                """
                UPDATE parts_catalog
                SET needs_reanalysis = 1,
                    hygiene_flags_json = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE repo_id = ?
                """,
                (json.dumps(flags, ensure_ascii=False), repo_id),
            )
            return True

    def get_hygiene_counts(self) -> dict[str, int]:
        """Return bucket counts for the Hygiene Triage console."""
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN repo_health = 'QUARANTINED' THEN 1 ELSE 0 END) AS quarantined,
                    SUM(CASE WHEN hygiene_flags_json LIKE '%ZOMBIE_HYPE%'
                        AND repo_health NOT IN ('SUNSET', 'QUARANTINED') THEN 1 ELSE 0 END)
                        AS zombie,
                    SUM(CASE WHEN repo_health = 'STALE' THEN 1 ELSE 0 END) AS stale,
                    SUM(CASE WHEN repo_health = 'PROBATION' THEN 1 ELSE 0 END) AS probation,
                    SUM(CASE WHEN repo_health = 'ARCHIVED' THEN 1 ELSE 0 END) AS archived,
                    SUM(CASE WHEN repo_health = 'SUNSET' THEN 1 ELSE 0 END) AS sunset,
                    SUM(CASE WHEN needs_reanalysis = 1
                        AND repo_health NOT IN ('SUNSET', 'QUARANTINED') THEN 1 ELSE 0 END)
                        AS reanalysis,
                    SUM(CASE WHEN {_HYGIENE_ALL_WHERE} THEN 1 ELSE 0 END) AS "all"
                FROM parts_catalog
                WHERE status = 'ANALYZED'
                """
            ).fetchone()
        keys = (
            "quarantined", "zombie", "stale", "probation",
            "archived", "sunset", "reanalysis", "all",
        )
        return {k: int((row[k] if row else 0) or 0) for k in keys}

    def list_hygiene_parts(
        self, bucket: str = "all", limit: int = 100, sort: str = ""
    ) -> list[PartRecord]:
        """List ANALYZED parts belonging to a specific hygiene triage bucket."""
        where_map = {
            "quarantined": "repo_health = 'QUARANTINED'",
            "zombie": (
                "hygiene_flags_json LIKE '%ZOMBIE_HYPE%' "
                "AND repo_health NOT IN ('SUNSET', 'QUARANTINED')"
            ),
            "stale": "repo_health = 'STALE'",
            "probation": "repo_health = 'PROBATION'",
            "archived": "repo_health = 'ARCHIVED'",
            "sunset": "repo_health = 'SUNSET'",
            "reanalysis": "needs_reanalysis = 1 AND repo_health NOT IN ('SUNSET', 'QUARANTINED')",
            "all": _HYGIENE_ALL_WHERE,
        }
        clause = where_map.get(bucket, where_map["all"])
        order_by = _HYGIENE_SORT_SQL.get(sort, _HYGIENE_DEFAULT_ORDER_SQL)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM parts_catalog
                WHERE status = 'ANALYZED' AND {clause}
                ORDER BY {order_by}
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_row_to_part(r) for r in rows]

    def find_healthy_alternatives(
        self,
        repo_id: str,
        taxonomy_l2: str,
        limit: int = 3,
    ) -> list[PartRecord]:
        """Recommend top ACTIVE alternatives in the same taxonomy_l2 for warned protected parts."""
        if not taxonomy_l2:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM parts_catalog
                WHERE status = 'ANALYZED'
                  AND repo_health = 'ACTIVE'
                  AND taxonomy_l2 = ?
                  AND LOWER(repo_id) != LOWER(?)
                  AND primary_repo_id IS NULL
                ORDER BY total_score DESC, stars DESC
                LIMIT ?
                """,
                (taxonomy_l2, repo_id, limit),
            ).fetchall()
        return [_row_to_part(r) for r in rows]

    def list_part_reviews(self, repo_id: str, limit: int = 20) -> list[PartReview]:
        """Return historical reviews for a repository ordered newest first."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT repo_id, project_name, adoption_status, satisfaction,
                       feedback_tags_json, review_note, created_at
                FROM part_reviews
                WHERE repo_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (repo_id, limit),
            ).fetchall()
        return [
            PartReview(
                repo_id=str(r["repo_id"]),
                project_name=str(r["project_name"]),
                adoption_status=r["adoption_status"],
                satisfaction=int(r["satisfaction"]),
                feedback_tags=json.loads(r["feedback_tags_json"]),
                review_note=str(r["review_note"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def get_latest_review(self, repo_id: str) -> PartReview | None:
        """Return the most recent review for repo_id, or None."""
        reviews = self.list_part_reviews(repo_id, limit=1)
        return reviews[0] if reviews else None

    def add_keyword(
        self,
        keyword: str,
        track_target: str = "track1",
        source: str = "manual",
    ) -> None:
        """Insert or reactivate a dynamic collection keyword and resolve matching blind spots."""
        norm_kw = keyword.strip().lower()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO dynamic_keywords (keyword, track_target, is_active, added_source)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(keyword) DO UPDATE SET
                    track_target = excluded.track_target,
                    is_active = 1,
                    added_source = excluded.added_source
                """,
                (keyword, track_target, source),
            )
            if norm_kw:
                open_rows = conn.execute(
                    "SELECT id, repo_topics_json FROM missed_viral_logs "
                    "WHERE status = 'OPEN' AND miss_category = 'KEYWORD_BLIND_SPOT'"
                ).fetchall()
                for row in open_rows:
                    topics = [
                        str(t).strip().lower()
                        for t in json.loads(row["repo_topics_json"] or "[]")
                    ]
                    if norm_kw in topics:
                        conn.execute(
                            """
                            UPDATE missed_viral_logs
                            SET status = 'RESOLVED',
                                resolved_at = CURRENT_TIMESTAMP,
                                resolved_note = ?
                            WHERE id = ?
                            """,
                            (f"keyword_added:{norm_kw}", int(row["id"])),
                        )

    def list_all_awesome_seeds(self) -> list[dict[str, object]]:
        """Return all rows from awesome_seeds ordered by active status and repo_id."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT repo_id, url, domain_label, domain_query, is_active,
                       snapshot_repos_json, last_harvested_at, harvested_count, added_source
                FROM awesome_seeds
                ORDER BY is_active DESC, repo_id ASC
                """
            ).fetchall()
        result: list[dict[str, object]] = []
        for r in rows:
            snap = json.loads(str(r["snapshot_repos_json"] or "[]"))
            result.append(
                {
                    "repo_id": str(r["repo_id"]),
                    "url": str(r["url"]),
                    "domain_label": str(r["domain_label"]),
                    "domain_query": str(r["domain_query"]),
                    "is_active": bool(r["is_active"]),
                    "snapshot_count": len(snap),
                    "last_harvested_at": r["last_harvested_at"],
                    "harvested_count": int(r["harvested_count"]),
                    "added_source": str(r["added_source"]),
                }
            )
        return result

    def get_awesome_seed(self, repo_id: str) -> dict[str, object] | None:
        """Fetch a single awesome_seeds entry including parsed snapshot_repos list."""
        with self.connect() as conn:
            r = conn.execute(
                """
                SELECT repo_id, url, domain_label, domain_query, is_active,
                       snapshot_repos_json, last_harvested_at, harvested_count, added_source
                FROM awesome_seeds
                WHERE LOWER(repo_id) = LOWER(?)
                """,
                (repo_id,),
            ).fetchone()
        if r is None:
            return None
        snap = json.loads(str(r["snapshot_repos_json"] or "[]"))
        return {
            "repo_id": str(r["repo_id"]),
            "url": str(r["url"]),
            "domain_label": str(r["domain_label"]),
            "domain_query": str(r["domain_query"]),
            "is_active": bool(r["is_active"]),
            "snapshot_repos": [str(x) for x in snap],
            "last_harvested_at": r["last_harvested_at"],
            "harvested_count": int(r["harvested_count"]),
            "added_source": str(r["added_source"]),
        }

    def add_awesome_seed(
        self,
        repo_id: str,
        *,
        domain_label: str = "커스텀 씨앗",
        domain_query: str = "mcp OR agent OR skill",
        is_active: bool = True,
        source: str = "manual",
    ) -> None:
        """Insert or update an awesome-* seed repository."""
        clean_id = repo_id.strip()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO awesome_seeds (
                    repo_id, url, domain_label, domain_query, is_active, added_source
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_id) DO UPDATE SET
                    domain_label = excluded.domain_label,
                    domain_query = excluded.domain_query,
                    is_active = excluded.is_active,
                    added_source = excluded.added_source
                """,
                (
                    clean_id,
                    f"https://github.com/{clean_id}",
                    domain_label.strip() or "커스텀 씨앗",
                    domain_query.strip() or "mcp OR agent OR skill",
                    int(is_active),
                    source,
                ),
            )

    def toggle_awesome_seed(self, repo_id: str, is_active: bool) -> bool:
        """Enable or disable an awesome-* seed repository."""
        with self.write_tx() as conn:
            cur = conn.execute(
                "UPDATE awesome_seeds SET is_active = ? WHERE LOWER(repo_id) = LOWER(?)",
                (int(is_active), repo_id),
            )
            return cur.rowcount > 0

    def record_seed_harvest(
        self,
        repo_id: str,
        snapshot_repos: list[str],
        newly_queued_count: int,
    ) -> None:
        """Update snapshot_repos_json, harvested_count, and last_harvested_at for a seed."""
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE awesome_seeds
                SET snapshot_repos_json = ?,
                    harvested_count = harvested_count + ?,
                    last_harvested_at = CURRENT_TIMESTAMP
                WHERE LOWER(repo_id) = LOWER(?)
                """,
                (
                    json.dumps(snapshot_repos, ensure_ascii=False),
                    max(0, newly_queued_count),
                    repo_id,
                ),
            )

    def backup_snapshot(
        self,
        backup_dir: Path | None = None,
        keep_days: int = 7,
    ) -> Path:
        """Create a non-blocking SQLite WAL snapshot via VACUUM INTO and prune old files."""
        target_dir = backup_dir or (self.db_path.parent / "backups")
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        snapshot_path = target_dir / f"{self.db_path.stem}_{stamp}.db"
        if snapshot_path.exists():
            snapshot_path.unlink()

        escaped = str(snapshot_path).replace("'", "''")
        with self.connect() as conn:
            conn.execute(f"VACUUM INTO '{escaped}'")

        if keep_days > 0:
            cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).timestamp()
            for old_file in target_dir.glob(f"{self.db_path.stem}_*.db"):
                if old_file != snapshot_path and old_file.stat().st_mtime < cutoff:
                    old_file.unlink(missing_ok=True)
        return snapshot_path

    def replace_trending_snapshot(
        self,
        period: TrendingPeriod,
        items: Sequence[TrendingRepoItem],
        *,
        fetched_at: str | None = None,
    ) -> int:
        """Atomically replace cached GitHub Trending items for a period; keep cache if empty."""
        if not items:
            return 0
        stamp = fetched_at or datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        with self.write_tx() as conn:
            conn.execute("DELETE FROM github_trending_cache WHERE period = ?", (period,))
            conn.executemany(
                """
                INSERT INTO github_trending_cache (
                    period, rank, repo_id, url, description, language,
                    stars, forks, stars_delta, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        period,
                        item.rank,
                        item.repo_id,
                        item.url,
                        item.description,
                        item.language or "Unknown",
                        max(0, item.stars),
                        max(0, item.forks),
                        max(0, item.stars_delta),
                        stamp,
                    )
                    for item in items
                ],
            )
        return len(items)

    def list_trending_snapshot(
        self,
        period: TrendingPeriod,
    ) -> tuple[list[TrendingRepoItem], str]:
        """Return cached GitHub Trending items ordered by rank plus latest fetched_at."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT period, rank, repo_id, url, description, language,
                       stars, forks, stars_delta, fetched_at
                FROM github_trending_cache
                WHERE period = ?
                ORDER BY rank ASC
                """,
                (period,),
            ).fetchall()
        items = [
            TrendingRepoItem(
                period=row["period"],
                rank=int(row["rank"]),
                repo_id=str(row["repo_id"]),
                url=str(row["url"]),
                description=str(row["description"] or ""),
                language=str(row["language"] or "Unknown"),
                stars=int(row["stars"] or 0),
                forks=int(row["forks"] or 0),
                stars_delta=int(row["stars_delta"] or 0),
                fetched_at=str(row["fetched_at"] or ""),
            )
            for row in rows
        ]
        latest = items[0].fetched_at if items else ""
        return items, latest

    def get_parts_by_repo_ids(self, repo_ids: Sequence[str]) -> dict[str, PartRecord]:
        """Batch-load PartRecords by repo_id (case-insensitive) keyed by lowercase repo_id."""
        cleaned = list({rid.strip().lower() for rid in repo_ids if rid and rid.strip()})
        if not cleaned:
            return {}
        placeholders = ", ".join("?" for _ in cleaned)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM parts_catalog WHERE LOWER(repo_id) IN ({placeholders})",
                cleaned,
            ).fetchall()
        return {str(row["repo_id"]).lower(): _row_to_part(row) for row in rows}

    def list_catalog_digest(
        self,
        *,
        days: int,
        component_type: str | None = None,
        limit: int = 30,
    ) -> list[PartRecord]:
        """List ANALYZED parts created within the past N days ranked by score and stars."""
        safe_days = max(1, int(days))
        safe_limit = max(1, min(200, int(limit)))
        clauses = ["status = 'ANALYZED'", "created_at >= datetime('now', ?)"]
        params: list[object] = [f"-{safe_days} days"]
        if component_type:
            clauses.append("component_type = ?")
            params.append(component_type)
        params.append(safe_limit)
        where_sql = " AND ".join(clauses)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM parts_catalog
                WHERE {where_sql}
                ORDER BY total_score DESC, stars DESC, created_at DESC, LOWER(repo_id) ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [_row_to_part(row) for row in rows]


def _row_to_part(row: sqlite3.Row) -> PartRecord:
    return PartRecord(
        repo_id=row["repo_id"],
        url=row["url"],
        default_branch=row["default_branch"],
        source_track=row["source_track"],
        priority=row["priority"],
        status=row["status"],
        last_commit_sha=row["last_commit_sha"],
        static_metrics=StaticMetrics(
            stars=row["stars"],
            forks=row["forks"],
            main_language=row["main_language"],
            dependency_weight=row["dependency_weight"],
            dependency_summary=row["dependency_summary"],
            has_tests=bool(row["has_tests"]),
        ),
        is_valuable_prob=row["is_valuable_prob"],
        is_standalone_component=bool(row["is_standalone_component"]),
        has_mcp_support=bool(row["has_mcp_support"]),
        has_reusable_prompts=bool(row["has_reusable_prompts"]),
        component_type=row["component_type"],
        taxonomy_l1=row["taxonomy_l1"],
        taxonomy_l2=row["taxonomy_l2"],
        scores=RubricScores(
            quality=row["score_quality"],
            performance=row["score_performance"],
            trend=row["score_trend"],
            compatibility=row["score_compatibility"],
            maintenance=row["score_maintenance"],
            lightness=row["score_lightness"],
            future_value=row["score_future_value"],
            total_score=row["total_score"],
            confidence=row["confidence"],
        ),
        core_code_paths=json.loads(row["core_code_paths_json"]),
        core_prompt_paths=json.loads(row["core_prompt_paths_json"]),
        core_spec_paths=json.loads(row["core_spec_paths_json"]),
        one_line_pitch=row["one_line_pitch"],
        problem_solved=row["problem_solved"],
        key_features=json.loads(row["key_features_json"]),
        embedding_blob=row["embedding_blob"],
        primary_repo_id=row["primary_repo_id"],
        drop_stage=row["drop_stage"],
        drop_reason=row["drop_reason"],
        use_count=row["use_count"],
        last_used_at=row["last_used_at"],
        user_rating=row["user_rating"],
        adoption_status=row["adoption_status"],
        analyzed_by=row["analyzed_by"],
        is_provisional=bool(row["is_provisional"]),
        needs_review=bool(row["needs_review"]),
        is_favorite=bool(row["is_favorite"]),
        skill_audit=(
            json.loads(row["skill_audit_json"])
            if "skill_audit_json" in row.keys() and row["skill_audit_json"]
            else None
        ),
        repo_health=(
            row["repo_health"]
            if "repo_health" in row.keys() and row["repo_health"]
            else "ACTIVE"
        ),
        health_reason=(
            str(row["health_reason"] or "") if "health_reason" in row.keys() else ""
        ),
        hygiene_flags=(
            json.loads(row["hygiene_flags_json"] or "[]")
            if "hygiene_flags_json" in row.keys()
            else []
        ),
        github_etag=(
            str(row["github_etag"] or "") if "github_etag" in row.keys() else ""
        ),
        repo_created_at=(
            row["repo_created_at"] if "repo_created_at" in row.keys() else None
        ),
        repo_pushed_at=(
            row["repo_pushed_at"] if "repo_pushed_at" in row.keys() else None
        ),
        metadata_refreshed_at=(
            row["metadata_refreshed_at"]
            if "metadata_refreshed_at" in row.keys()
            else None
        ),
        ai_analyzed_at=(
            row["ai_analyzed_at"] if "ai_analyzed_at" in row.keys() else None
        ),
        analyzed_commit_sha=(
            str(row["analyzed_commit_sha"] or "")
            if "analyzed_commit_sha" in row.keys()
            else ""
        ),
        readme_sha256=(
            str(row["readme_sha256"] or "") if "readme_sha256" in row.keys() else ""
        ),
        needs_reanalysis=(
            bool(row["needs_reanalysis"]) if "needs_reanalysis" in row.keys() else False
        ),
        stars_at_analysis=(
            int(row["stars_at_analysis"] or 0)
            if "stars_at_analysis" in row.keys()
            else 0
        ),
        retry_count=row["retry_count"],
        next_retry_at=row["next_retry_at"],
        error_message=row["error_message"],
        manual_summarized_at=(
            row["manual_summarized_at"] if "manual_summarized_at" in row.keys() else None
        ),
        community_source=(
            str(row["community_source"] or "") if "community_source" in row.keys() else ""
        ),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
