"""Self-Healing worker for P0->P1->P2 queue processing and provisional score upgrades."""

import logging
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict

from git_my_parts.collector.trending import GitHubRateLimitError
from git_my_parts.models import Priority, SourceTrack
from git_my_parts.pipeline import RepoPipeline
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.dedup_grouper import reevaluate_cluster_primary

MAX_RETRY_COUNT = 3
logger = logging.getLogger("uvicorn.error")


class QueueRunStats(BaseModel):
    """Outcome summary for pending queue processing."""

    model_config = ConfigDict(frozen=True)

    processed: int = 0
    succeeded: int = 0
    retried: int = 0
    failed_permanent: int = 0


class HealRunStats(BaseModel):
    """Outcome summary for provisional record re-scoring."""

    model_config = ConfigDict(frozen=True)

    checked: int = 0
    upgraded: int = 0
    still_provisional: int = 0


class SelfHealingWorker:
    """Processes PENDING queue in P0->P1->P2 order and upgrades provisional scores."""

    def __init__(self, db: CatalogDB, pipeline: RepoPipeline) -> None:
        self.db = db
        self.pipeline = pipeline

    async def process_pending_queue(self, *, limit: int = 10) -> QueueRunStats:
        """Analyze due PENDING items ordered by priority (P0 -> P1 -> P2)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT repo_id, url, source_track, priority, retry_count
                FROM parts_catalog
                WHERE status = 'PENDING'
                  AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)
                ORDER BY
                    CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END ASC,
                    created_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        succeeded = retried = failed_permanent = 0
        for row in rows:
            repo_id = str(row["repo_id"])
            url = str(row["url"])
            track: SourceTrack = row["source_track"]
            prio: Priority = row["priority"]
            prev_retries = int(row["retry_count"] or 0)

            try:
                await self.pipeline.analyze(
                    repo_id,
                    url,
                    source_track=track,
                    priority=prio,
                )
                succeeded += 1
            except GitHubRateLimitError as exc:
                logger.warning(
                    "Pending queue stopped early at repo=%s due to GitHub rate limit: %s",
                    repo_id,
                    exc,
                )
                break
            except Exception as exc:
                next_retry_num = prev_retries + 1
                if next_retry_num >= MAX_RETRY_COUNT:
                    with self.db.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE parts_catalog
                            SET status = 'FAILED',
                                retry_count = ?,
                                error_message = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE repo_id = ?
                            """,
                            (next_retry_num, str(exc)[:500], repo_id),
                        )
                    failed_permanent += 1
                else:
                    backoff_mins = 5 * (2**prev_retries)
                    next_at = (
                        datetime.now(tz=UTC) + timedelta(minutes=backoff_mins)
                    ).strftime("%Y-%m-%d %H:%M:%S")
                    with self.db.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE parts_catalog
                            SET retry_count = ?,
                                next_retry_at = ?,
                                error_message = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE repo_id = ?
                            """,
                            (next_retry_num, next_at, str(exc)[:500], repo_id),
                        )
                    retried += 1

        return QueueRunStats(
            processed=len(rows),
            succeeded=succeeded,
            retried=retried,
            failed_permanent=failed_permanent,
        )

    async def heal_provisional_parts(self, *, limit: int = 5) -> HealRunStats:
        """Re-score provisional ANALYZED parts and re-elect duplicate cluster primaries."""
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT repo_id, url, source_track, priority
                FROM parts_catalog
                WHERE status = 'ANALYZED' AND is_provisional = 1
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        upgraded = 0
        still_provisional = 0
        for row in rows:
            repo_id = str(row["repo_id"])
            try:
                updated = await self.pipeline.analyze(
                    repo_id,
                    str(row["url"]),
                    source_track=row["source_track"],
                    priority=row["priority"],
                )
            except GitHubRateLimitError as exc:
                logger.warning(
                    "Provisional heal stopped early at repo=%s due to GitHub rate limit: %s",
                    repo_id,
                    exc,
                )
                break
            except Exception as exc:
                logger.warning(
                    "Provisional heal failed for repo=%s (%s): %s",
                    repo_id,
                    type(exc).__name__,
                    exc,
                )
                still_provisional += 1
                continue
            if not updated.is_provisional:
                upgraded += 1
                reevaluate_cluster_primary(self.db, repo_id)
            else:
                still_provisional += 1

        return HealRunStats(
            checked=len(rows),
            upgraded=upgraded,
            still_provisional=still_provisional,
        )
