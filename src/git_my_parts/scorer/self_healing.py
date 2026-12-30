"""Self-Healing worker for P0->P1->P2 queue processing and provisional score upgrades."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

from git_my_parts.collector.manifest_fetcher import fetch_manifests
from git_my_parts.collector.preprocessor import extract_dependency_weight
from git_my_parts.collector.trending import (
    GitHubRateLimitError,
    compute_rate_limit_wait_seconds,
    is_github_rate_limit_response,
)
from git_my_parts.models import (
    ComponentType,
    Priority,
    ScoringPolicy,
    SourceTrack,
    StaticMetrics,
)
from git_my_parts.pipeline import RepoPipeline
from git_my_parts.scorer.fact_scorer import compute_fact_scores
from git_my_parts.scorer.summarizer import PROBLEM_SOLVED_MARKERS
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


def _is_summary_healthy(problem_solved: str) -> bool:
    return not problem_solved or all(marker in problem_solved for marker in PROBLEM_SOLVED_MARKERS)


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
        """Re-score provisional parts and re-summarize summaries lacking required markers."""
        no_marker_sql = (
            "(" + " OR ".join("instr(problem_solved, ?) = 0" for _ in PROBLEM_SOLVED_MARKERS) + ")"
        )
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT repo_id, url, source_track, priority, analyzed_by
                FROM parts_catalog
                WHERE status = 'ANALYZED'
                  AND (is_provisional = 1 OR (problem_solved != '' AND {no_marker_sql}))
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (*PROBLEM_SOLVED_MARKERS, limit),
            ).fetchall()

        upgraded = 0
        still_provisional = 0
        for row in rows:
            repo_id = str(row["repo_id"])
            analyzed_by = str(row["analyzed_by"] or "")
            try:
                if analyzed_by == "gemini-decision-1" and callable(
                    getattr(self.pipeline, "resummarize", None)
                ):
                    updated = await self.pipeline.resummarize(repo_id)
                else:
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
            if not updated.is_provisional and _is_summary_healthy(updated.problem_solved):
                upgraded += 1
                reevaluate_cluster_primary(self.db, repo_id)
            else:
                still_provisional += 1

        return HealRunStats(
            checked=len(rows),
            upgraded=upgraded,
            still_provisional=still_provisional,
        )

    async def heal_reanalysis_queue(
        self,
        *,
        limit: int = 5,
        daily_decision_limit: int = 200,
    ) -> HealRunStats:
        """Gradually re-analyze drifted parts using only spare batch quota (<=80% of daily cap)."""
        if limit <= 0:
            return HealRunStats()

        today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
        usage = self.db.get_quota_usage(today, "decision-1")
        batch_cap = int(daily_decision_limit * 0.8)
        used_calls = (usage.p0_calls + usage.batch_calls) if usage is not None else 0
        spare = max(0, batch_cap - used_calls)
        if spare <= 0:
            return HealRunStats()

        effective_limit = min(limit, spare)
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT repo_id, url, source_track
                FROM parts_catalog
                WHERE status = 'ANALYZED'
                  AND needs_reanalysis = 1
                  AND repo_health NOT IN ('SUNSET', 'QUARANTINED')
                ORDER BY
                    is_favorite DESC,
                    (adoption_status = 'ADOPTED') DESC,
                    use_count DESC,
                    stars DESC
                LIMIT ?
                """,
                (effective_limit,),
            ).fetchall()

        upgraded = still_pending = 0
        for row in rows:
            repo_id = str(row["repo_id"])
            url = str(row["url"])
            track: SourceTrack = row["source_track"]
            try:
                updated = await self.pipeline.analyze(
                    repo_id,
                    url,
                    source_track=track,
                    priority="P2",
                )
            except GitHubRateLimitError as exc:
                logger.warning(
                    "Reanalysis queue stopped early at repo=%s due to GitHub rate limit: %s",
                    repo_id,
                    exc,
                )
                break
            except Exception as exc:
                logger.warning(
                    "Reanalysis failed for repo=%s (%s): %s",
                    repo_id,
                    type(exc).__name__,
                    exc,
                )
                still_pending += 1
                continue

            if not updated.needs_reanalysis:
                upgraded += 1
                reevaluate_cluster_primary(self.db, repo_id)
            else:
                still_pending += 1

        return HealRunStats(
            checked=len(rows),
            upgraded=upgraded,
            still_provisional=still_pending,
        )


class RescoreRunStats(BaseModel):
    """Outcome summary for zero-LLM-token fact rescoring of ANALYZED parts."""

    model_config = ConfigDict(frozen=True)

    checked: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    rate_limited: bool = False
    mode: Literal["db_only", "refresh_github"] = "db_only"


async def _fetch_lightweight_github_facts(
    client: httpx.AsyncClient,
    repo_id: str,
) -> dict[str, Any]:
    """Fetch only repo metadata, tree paths, and first dependency manifest (0 LLM tokens)."""
    meta_resp = await client.get(f"https://api.github.com/repos/{repo_id}")
    if is_github_rate_limit_response(meta_resp):
        raise GitHubRateLimitError(
            f"GitHub API rate limit exceeded for {repo_id}",
            retry_after_seconds=compute_rate_limit_wait_seconds(meta_resp),
        )
    meta_resp.raise_for_status()
    meta = meta_resp.json()
    canonical_repo_id = str(meta.get("full_name") or repo_id)
    branch = str(meta.get("default_branch", "main"))

    tree_resp = await client.get(
        f"https://api.github.com/repos/{canonical_repo_id}/git/trees/{branch}?recursive=1"
    )
    if is_github_rate_limit_response(tree_resp):
        raise GitHubRateLimitError(
            f"GitHub Trees API rate limit exceeded for {canonical_repo_id}",
            retry_after_seconds=compute_rate_limit_wait_seconds(tree_resp),
        )
    commit_sha = branch
    raw_paths: list[str] = []
    if tree_resp.status_code == 200:
        tree_data = tree_resp.json()
        commit_sha = str(tree_data.get("sha", branch))
        raw_paths = [
            str(item["path"])
            for item in tree_data.get("tree", [])
            if item.get("type") == "blob"
        ]
        if tree_data.get("truncated") and not raw_paths:
            root_resp = await client.get(
                f"https://api.github.com/repos/{canonical_repo_id}/git/trees/{branch}"
            )
            if root_resp.status_code == 200:
                raw_paths = [
                    str(item["path"])
                    for item in root_resp.json().get("tree", [])
                    if item.get("type") == "blob"
                ]

    manifests = await fetch_manifests(client, canonical_repo_id, branch, raw_paths)

    return {
        "meta": meta,
        "commit_sha": commit_sha,
        "raw_paths": raw_paths,
        "manifest_name": manifests.root_name,
        "manifest_content": manifests.root_content,
        "extra_manifests": manifests.extras,
    }


def _compute_pushed_days_ago(meta: dict[str, Any]) -> int:
    pushed_raw = str(meta.get("pushed_at") or "").strip()
    if not pushed_raw:
        return 0
    pushed_at = datetime.fromisoformat(pushed_raw.replace("Z", "+00:00"))
    return max(0, (datetime.now(tz=UTC) - pushed_at).days)


async def rescore_analyzed_facts(
    db: CatalogDB,
    *,
    refresh_github: bool = False,
    github_token: str | None = None,
    github_fetcher: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
) -> RescoreRunStats:
    """Recompute deterministic fact scores for ANALYZED parts using current ScoringPolicy."""
    policy = ScoringPolicy.from_config(db.list_all_config())
    mode: Literal["db_only", "refresh_github"] = (
        "refresh_github" if refresh_github else "db_only"
    )

    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT repo_id, component_type, stars, forks, dependency_weight,
                   dependency_summary, has_tests, last_commit_sha,
                   score_quality, score_performance, score_trend,
                   score_compatibility, score_maintenance, score_lightness,
                   score_future_value, total_score
            FROM parts_catalog
            WHERE status = 'ANALYZED'
            ORDER BY stars DESC, repo_id ASC
            """
        ).fetchall()

    updated = 0
    unchanged = 0
    failed = 0
    rate_limited = False

    client: httpx.AsyncClient | None = None
    if refresh_github and github_fetcher is None:
        headers = {"User-Agent": "git-my-parts-rescore"}
        if github_token:
            headers["Authorization"] = f"Bearer {github_token}"
        client = httpx.AsyncClient(
            timeout=15.0,
            headers=headers,
            follow_redirects=True,
            max_redirects=5,
        )

    try:
        for row in rows:
            repo_id = str(row["repo_id"])
            comp_type: ComponentType = row["component_type"]
            old_stars = int(row["stars"] or 0)
            old_forks = int(row["forks"] or 0)
            old_dep_weight = int(row["dependency_weight"] or 3)
            old_dep_summary = str(row["dependency_summary"] or "")
            old_has_tests = bool(row["has_tests"])
            old_sha = str(row["last_commit_sha"] or "")

            score_quality = float(row["score_quality"])
            score_performance = float(row["score_performance"])
            old_trend = float(row["score_trend"])
            score_compatibility = float(row["score_compatibility"])
            old_maintenance = float(row["score_maintenance"])
            old_lightness = float(row["score_lightness"])
            score_future_value = float(row["score_future_value"])
            old_total = float(row["total_score"])

            if not refresh_github:
                metrics = StaticMetrics(
                    stars=old_stars,
                    forks=old_forks,
                    dependency_weight=old_dep_weight,
                    dependency_summary=old_dep_summary,
                    has_tests=old_has_tests,
                )
                fact = compute_fact_scores(metrics, comp_type, policy=policy)
                new_trend = fact.trend
                new_lightness = fact.lightness
                new_total = round(
                    (
                        score_quality
                        + score_performance
                        + new_trend
                        + score_compatibility
                        + old_maintenance
                        + new_lightness
                        + score_future_value
                    )
                    / 7.0,
                    2,
                )
                if (new_trend, new_lightness, new_total) == (
                    old_trend,
                    old_lightness,
                    old_total,
                ):
                    unchanged += 1
                    continue
                with db.write_tx() as conn:
                    conn.execute(
                        """
                        UPDATE parts_catalog
                        SET score_trend = ?,
                            score_lightness = ?,
                            total_score = ?
                        WHERE repo_id = ?
                        """,
                        (new_trend, new_lightness, new_total, repo_id),
                    )
                updated += 1
                continue

            try:
                if github_fetcher is not None:
                    bundle = await github_fetcher(repo_id)
                else:
                    assert client is not None
                    bundle = await _fetch_lightweight_github_facts(client, repo_id)
            except GitHubRateLimitError as exc:
                logger.warning(
                    "Fact rescore stopped early at repo=%s due to GitHub rate limit: %s",
                    repo_id,
                    exc,
                )
                rate_limited = True
                break
            except Exception as exc:
                logger.warning(
                    "Fact rescore failed for repo=%s (%s): %s",
                    repo_id,
                    type(exc).__name__,
                    exc,
                )
                failed += 1
                continue

            meta = bundle.get("meta") or {}
            raw_paths = [str(p) for p in (bundle.get("raw_paths") or [])]
            lower_paths = [p.lower() for p in raw_paths]
            new_stars = int(meta.get("stargazers_count", old_stars))
            new_forks = int(meta.get("forks_count", old_forks))
            new_sha = str(bundle.get("commit_sha") or old_sha)
            has_changelog = any(
                p.rsplit("/", 1)[-1].startswith(("changelog", "releases"))
                for p in lower_paths
            )
            new_has_tests = (
                any(
                    p.startswith(("tests/", "test/", "__tests__/")) or "/tests/" in p
                    for p in lower_paths
                )
                if raw_paths
                else old_has_tests
            )
            dep = extract_dependency_weight(
                bundle.get("manifest_name"),
                bundle.get("manifest_content"),
                tree_paths=raw_paths,
                extra_manifests=bundle.get("extra_manifests") or (),
            )
            metrics = StaticMetrics(
                stars=new_stars,
                forks=new_forks,
                dependency_weight=dep.weight,
                dependency_summary=dep.summary,
                has_tests=new_has_tests,
                pushed_days_ago=_compute_pushed_days_ago(meta),
                open_issues_count=int(meta.get("open_issues_count", 0)),
                has_releases=has_changelog,
            )
            fact = compute_fact_scores(metrics, comp_type, policy=policy)
            new_maintenance = fact.maintenance
            new_trend = fact.trend
            new_lightness = fact.lightness
            new_total = round(
                (
                    score_quality
                    + score_performance
                    + new_trend
                    + score_compatibility
                    + new_maintenance
                    + new_lightness
                    + score_future_value
                )
                / 7.0,
                2,
            )
            changed = (
                new_stars,
                new_forks,
                dep.weight,
                dep.summary,
                new_has_tests,
                new_sha,
                new_maintenance,
                new_trend,
                new_lightness,
                new_total,
            ) != (
                old_stars,
                old_forks,
                old_dep_weight,
                old_dep_summary,
                old_has_tests,
                old_sha,
                old_maintenance,
                old_trend,
                old_lightness,
                old_total,
            )
            if not changed:
                unchanged += 1
                continue
            with db.write_tx() as conn:
                conn.execute(
                    """
                    UPDATE parts_catalog
                    SET stars = ?,
                        forks = ?,
                        dependency_weight = ?,
                        dependency_summary = ?,
                        has_tests = ?,
                        last_commit_sha = ?,
                        score_maintenance = ?,
                        score_trend = ?,
                        score_lightness = ?,
                        total_score = ?
                    WHERE repo_id = ?
                    """,
                    (
                        new_stars,
                        new_forks,
                        dep.weight,
                        dep.summary,
                        int(new_has_tests),
                        new_sha,
                        new_maintenance,
                        new_trend,
                        new_lightness,
                        new_total,
                        repo_id,
                    ),
                )
            updated += 1
    finally:
        if client is not None:
            await client.aclose()

    return RescoreRunStats(
        checked=len(rows),
        updated=updated,
        unchanged=unchanged,
        failed=failed,
        rate_limited=rate_limited,
        mode=mode,
    )
