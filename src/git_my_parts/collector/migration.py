"""Seed migration from legacy github_trend_vault SQLite database."""

import sqlite3
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from git_my_parts.models import PartRecord, Priority, StaticMetrics
from git_my_parts.storage.db import CatalogDB


class MigrationStats(BaseModel):
    """Summary counts from migrating legacy vault_state.db rows."""

    model_config = ConfigDict(frozen=True)

    total_candidates: int = 0
    migrated: int = 0
    skipped_existing: int = 0
    skipped_low_stars: int = 0


def migrate_vault_seed(
    vault_db_path: Path | str,
    catalog_db: CatalogDB,
    *,
    min_stars: int = 1000,
) -> MigrationStats:
    """Import ARCHIVED/SAVING/NOTIFIED repos from vault_state.db as PENDING items."""
    path = Path(vault_db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Vault database not found: {path}")

    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT repo_full_name, url, total_stars, language, status, problem_solved
            FROM repos
            WHERE status IN ('ARCHIVED', 'SAVING', 'NOTIFIED')
            """
        ).fetchall()
    finally:
        conn.close()

    migrated = 0
    skipped_existing = 0
    skipped_low_stars = 0

    for row in rows:
        repo_id = str(row["repo_full_name"])
        stars = int(row["total_stars"] or 0)
        if stars < min_stars:
            skipped_low_stars += 1
            continue
        if catalog_db.get_part(repo_id) is not None:
            skipped_existing += 1
            continue

        priority: Priority = "P0" if row["status"] == "ARCHIVED" else "P1"
        catalog_db.upsert_part(
            PartRecord(
                repo_id=repo_id,
                url=str(row["url"]),
                source_track="manual",
                priority=priority,
                status="PENDING",
                static_metrics=StaticMetrics(
                    stars=stars,
                    main_language=str(row["language"] or "Unknown"),
                ),
                problem_solved=str(row["problem_solved"] or ""),
            )
        )
        migrated += 1

    return MigrationStats(
        total_candidates=len(rows),
        migrated=migrated,
        skipped_existing=skipped_existing,
        skipped_low_stars=skipped_low_stars,
    )
