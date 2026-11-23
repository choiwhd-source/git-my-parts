"""SQLite WAL catalog persistence layer with FTS5 synchronization."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from git_my_parts.models import (
    DEFAULT_SEED_KEYWORDS,
    DEFAULT_SYSTEM_CONFIG,
    MissedViralLog,
    ModelTier,
    PartRecord,
    QuotaUsage,
    RubricScores,
    StaticMetrics,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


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

    def upsert_part(self, record: PartRecord) -> None:
        """Insert or update a PartRecord and keep parts_fts synchronized."""
        sm = record.static_metrics
        sc = record.scores
        key_features_json = json.dumps(record.key_features, ensure_ascii=False)
        with self.write_tx() as conn:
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
                    drop_stage, drop_reason, use_count, last_used_at, analyzed_by,
                    is_provisional, needs_review, retry_count, next_retry_at,
                    error_message, updated_at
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
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, CURRENT_TIMESTAMP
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
                    analyzed_by = excluded.analyzed_by,
                    is_provisional = excluded.is_provisional,
                    needs_review = excluded.needs_review,
                    retry_count = excluded.retry_count,
                    next_retry_at = excluded.next_retry_at,
                    error_message = excluded.error_message,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    record.repo_id,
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
                    record.analyzed_by,
                    int(record.is_provisional),
                    int(record.needs_review),
                    record.retry_count,
                    record.next_retry_at,
                    record.error_message,
                ),
            )
            conn.execute("DELETE FROM parts_fts WHERE repo_id = ?", (record.repo_id,))
            if record.status == "ANALYZED":
                conn.execute(
                    """
                    INSERT INTO parts_fts (
                        repo_id, one_line_pitch, problem_solved, key_features_json,
                        component_type, taxonomy_l1, taxonomy_l2, main_language
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.repo_id,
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
        """Fetch a single PartRecord by repo_id, or None if not found."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM parts_catalog WHERE repo_id = ?",
                (repo_id,),
            ).fetchone()
        if row is None:
            return None
        return _row_to_part(row)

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
        """Insert a Why-Missed diagnostic entry and return its row id."""
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO missed_viral_logs (
                    repo_id, url, miss_category, diagnostic_detail,
                    repo_topics_json, stars_at_discovery, recovered_total_score
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    log.repo_id,
                    log.url,
                    log.miss_category,
                    log.diagnostic_detail,
                    json.dumps(log.repo_topics, ensure_ascii=False),
                    log.stars_at_discovery,
                    log.recovered_total_score,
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

    def add_keyword(
        self,
        keyword: str,
        track_target: str = "track1",
        source: str = "manual",
    ) -> None:
        """Insert or reactivate a dynamic collection keyword."""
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
        analyzed_by=row["analyzed_by"],
        is_provisional=bool(row["is_provisional"]),
        needs_review=bool(row["needs_review"]),
        retry_count=row["retry_count"],
        next_retry_at=row["next_retry_at"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
