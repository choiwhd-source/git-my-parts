"""Zero-token ETag + Tiered TTL repository hygiene worker and backfill runner."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from git_my_parts.collector.hygiene_scanner import (
    compute_days_ago,
    compute_readme_fingerprint,
    detect_semantic_drift,
    detect_zombie_hype,
    has_mcp_or_prompt_signature,
    resolve_repo_health,
    scan_security_hygiene,
)
from git_my_parts.collector.preprocessor import diet_readme
from git_my_parts.collector.trending import (
    GitHubRateLimitError,
    is_github_rate_limit_response,
)
from git_my_parts.models import PartRecord
from git_my_parts.storage.db import CatalogDB

logger = logging.getLogger("uvicorn.error")

HOT_TTL_DAYS = 7
ACTIVE_TTL_DAYS = 30
STALE_TTL_DAYS = 90
MAX_README_BYTES = 100_000


class HygieneRunStats(BaseModel):
    """Outcome summary for a zero-token hygiene refresh or backfill pass."""

    model_config = ConfigDict(frozen=True)

    checked: int = 0
    updated: int = 0
    not_modified_304: int = 0
    sunset: int = 0
    archived: int = 0
    quarantined: int = 0
    drift_marked: int = 0
    probation_promoted: int = 0
    failed: int = 0
    rate_limited: bool = False
    dry_run: bool = False


def is_protected_part(part: PartRecord) -> bool:
    """Return True if a repository is actively used, adopted, or favorited by the user."""
    return part.is_favorite or part.adoption_status == "ADOPTED" or part.use_count > 0


def _required_ttl_days(part: PartRecord) -> int:
    if is_protected_part(part) or part.repo_health == "PROBATION":
        return HOT_TTL_DAYS
    if part.repo_health == "STALE":
        return STALE_TTL_DAYS
    return ACTIVE_TTL_DAYS


def select_due_parts(
    db: CatalogDB,
    *,
    backfill: bool = False,
    limit: int = 25,
    repo_id: str | None = None,
    now: datetime | None = None,
) -> list[PartRecord]:
    """Select ANALYZED parts due for a zero-token hygiene scan."""
    if repo_id:
        single = db.get_part(repo_id)
        return [single] if single is not None else []

    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM parts_catalog
            WHERE status = 'ANALYZED'
            ORDER BY
                (metadata_refreshed_at IS NOT NULL) ASC,
                metadata_refreshed_at ASC,
                is_favorite DESC,
                use_count DESC,
                total_score DESC
            """
        ).fetchall()

    from git_my_parts.storage.db import _row_to_part

    all_parts = [_row_to_part(r) for r in rows]
    if backfill:
        return all_parts if limit <= 0 else all_parts[:limit]

    ref = now or datetime.now(tz=UTC)
    due: list[PartRecord] = []
    for part in all_parts:
        if part.repo_health in {"SUNSET", "QUARANTINED"}:
            continue
        days = compute_days_ago(part.metadata_refreshed_at, now=ref)
        if days is None or days >= _required_ttl_days(part):
            due.append(part)
            if limit > 0 and len(due) >= limit:
                break
    return due


async def _fetch_hygiene_bundle(
    client: httpx.AsyncClient,
    repo_id: str,
    etag: str = "",
) -> dict[str, Any]:
    """Fetch GitHub metadata with ETag conditional request, plus Tree and README on 200."""
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag

    meta_resp = await client.get(f"https://api.github.com/repos/{repo_id}", headers=headers)
    if meta_resp.status_code == 304:
        return {"status": 304}
    if meta_resp.status_code in {404, 451}:
        return {"status": meta_resp.status_code}
    if is_github_rate_limit_response(meta_resp):
        raise GitHubRateLimitError(f"GitHub rate limit exceeded for {repo_id}")
    meta_resp.raise_for_status()

    meta = meta_resp.json()
    new_etag = meta_resp.headers.get("ETag", "")
    branch = str(meta.get("default_branch") or "main")

    tree_paths: list[str] = []
    tree_resp = await client.get(
        f"https://api.github.com/repos/{repo_id}/git/trees/{branch}?recursive=1"
    )
    if tree_resp.status_code == 200:
        tree_data = tree_resp.json()
        tree_paths = [
            str(e.get("path", ""))
            for e in (tree_data.get("tree") or [])
            if e.get("type") == "blob"
        ]
    elif is_github_rate_limit_response(tree_resp):
        raise GitHubRateLimitError(f"GitHub rate limit exceeded fetching tree for {repo_id}")

    readme_text = ""
    readme_resp = await client.get(
        f"https://raw.githubusercontent.com/{repo_id}/{branch}/README.md"
    )
    if readme_resp.status_code == 200:
        readme_text = readme_resp.text[:MAX_README_BYTES]

    return {
        "status": 200,
        "etag": new_etag,
        "meta": meta,
        "tree_paths": tree_paths,
        "readme_text": readme_text,
    }


HygieneFetcher = Callable[[str, str], Awaitable[dict[str, Any]]]


async def run_hygiene_pass(
    db: CatalogDB,
    *,
    github_token: str = "",
    backfill: bool = False,
    limit: int = 25,
    dry_run: bool = False,
    repo_id: str | None = None,
    fetcher: HygieneFetcher | None = None,
) -> HygieneRunStats:
    """Execute zero-token hygiene checks using ETag conditional requests and Tiered TTL."""
    targets = select_due_parts(db, backfill=backfill, limit=limit, repo_id=repo_id)
    updated = not_mod = sunset = archived = quarantined = drift_marked = promoted = failed = 0
    rate_limited = False
    now = datetime.now(tz=UTC)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    client: httpx.AsyncClient | None = None
    if fetcher is None:
        headers = {"User-Agent": "git-my-parts-hygiene"}
        if github_token:
            headers["Authorization"] = f"Bearer {github_token}"
        client = httpx.AsyncClient(
            timeout=15.0,
            headers=headers,
            follow_redirects=True,
            max_redirects=5,
        )

    try:
        for part in targets:
            try:
                if fetcher is not None:
                    bundle = await fetcher(part.repo_id, part.github_etag)
                else:
                    assert client is not None
                    bundle = await _fetch_hygiene_bundle(client, part.repo_id, part.github_etag)
            except GitHubRateLimitError as exc:
                logger.warning(
                    "Hygiene pass stopped at repo=%s due to rate limit: %s",
                    part.repo_id,
                    exc,
                )
                rate_limited = True
                break
            except Exception as exc:
                logger.warning(
                    "Hygiene pass failed for repo=%s (%s): %s",
                    part.repo_id,
                    type(exc).__name__,
                    exc,
                )
                failed += 1
                continue

            status_code = int(bundle.get("status", 200))
            protected = is_protected_part(part)
            manual_keep = part.health_reason == "manual_keep"

            if status_code == 304:
                not_mod += 1
                repo_age = compute_days_ago(part.repo_created_at, now=now)
                if (
                    part.repo_health == "PROBATION"
                    and repo_age is not None
                    and repo_age >= 30
                ):
                    promoted += 1
                    new_health = "ACTIVE"
                    new_reason = "probation_graduated"
                else:
                    new_health = part.repo_health
                    new_reason = part.health_reason
                if not dry_run:
                    with db.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE parts_catalog
                            SET metadata_refreshed_at = ?,
                                repo_health = ?,
                                health_reason = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE repo_id = ?
                            """,
                            (now_str, new_health, new_reason, part.repo_id),
                        )
                continue

            if status_code in {404, 451}:
                new_health, new_reason, set_review = resolve_repo_health(
                    is_protected=protected,
                    current_health=part.repo_health,
                    manual_keep=False,
                    http_404=True,
                    component_type=part.component_type,
                )
                if status_code == 451:
                    new_reason = "http_451_dmca"
                if new_health == "SUNSET":
                    sunset += 1
                updated += 1
                if not dry_run:
                    with db.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE parts_catalog
                            SET repo_health = ?,
                                health_reason = ?,
                                needs_review = CASE WHEN ? THEN 1 ELSE needs_review END,
                                metadata_refreshed_at = ?,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE repo_id = ?
                            """,
                            (new_health, new_reason, int(set_review), now_str, part.repo_id),
                        )
                continue

            meta = bundle.get("meta") or {}
            tree_paths = [str(p) for p in (bundle.get("tree_paths") or [])]
            readme_raw = str(bundle.get("readme_text") or "")
            new_etag = str(bundle.get("etag") or part.github_etag)
            new_stars = int(meta.get("stargazers_count", part.static_metrics.stars))
            new_forks = int(meta.get("forks_count", part.static_metrics.forks))
            is_archived = bool(meta.get("archived", False))
            repo_created = meta.get("created_at") or part.repo_created_at
            repo_pushed = meta.get("pushed_at") or part.repo_pushed_at
            has_license = bool(meta.get("license"))
            has_releases = any(
                p.lower().rsplit("/", 1)[-1].startswith(("changelog", "releases"))
                for p in tree_paths
            )

            files_to_scan: list[tuple[str, str]] = []
            if readme_raw:
                files_to_scan.append(("README.md", readme_raw))
            for extra_name, extra_text in (bundle.get("extra_files") or ()):
                files_to_scan.append((str(extra_name), str(extra_text)))

            sec = scan_security_hygiene(
                files_to_scan,
                tree_paths=tree_paths,
                has_license=has_license,
                stars=new_stars,
                forks=new_forks,
            )
            is_zombie = detect_zombie_hype(
                part.component_type,
                repo_created,
                repo_pushed,
                has_releases=has_releases,
                use_count=part.use_count,
                now=now,
            )

            rescanned = {"ZOMBIE_HYPE", "NO_LICENSE_BINARY", "LOW_ENGAGEMENT_RATIO"}
            # A failed README fetch must not clear a security warning.
            if readme_raw:
                rescanned.add("README_HIDDEN_UNICODE")
            flags = [f for f in part.hygiene_flags if f not in rescanned]
            for mf in sec.medium_flags:
                if mf not in flags:
                    flags.append(mf)
            if is_zombie and "ZOMBIE_HYPE" not in flags:
                flags.append("ZOMBIE_HYPE")

            new_readme_fp = (
                compute_readme_fingerprint(diet_readme(readme_raw))
                if readme_raw
                else part.readme_sha256
            )
            old_core_paths = [*part.core_code_paths, *part.core_prompt_paths, *part.core_spec_paths]
            had_mcp_prompt = part.has_mcp_support or part.has_reusable_prompts
            has_mcp_prompt_now = has_mcp_or_prompt_signature(tree_paths)
            drifted, drift_reasons = detect_semantic_drift(
                old_readme_fp=part.readme_sha256,
                new_readme_fp=new_readme_fp,
                old_core_paths=old_core_paths,
                new_tree_paths=tree_paths,
                had_mcp_or_prompt=had_mcp_prompt,
                has_mcp_or_prompt_now=has_mcp_prompt_now,
                stars_at_analysis=part.stars_at_analysis,
                current_stars=new_stars,
            )
            if drifted:
                drift_marked += 1
                if "core_paths_missing" in drift_reasons and "CORE_PATHS_DRIFTED" not in flags:
                    flags.append("CORE_PATHS_DRIFTED")

            repo_age = compute_days_ago(repo_created, now=now)
            pushed_days = compute_days_ago(repo_pushed, now=now)
            new_health, new_reason, set_review = resolve_repo_health(
                is_protected=protected,
                current_health=part.repo_health,
                manual_keep=manual_keep,
                security_risk_level=sec.risk_level,
                http_404=False,
                is_archived=is_archived,
                repo_age_days=repo_age,
                pushed_days_ago=pushed_days,
                metadata_days_ago=0,
                component_type=part.component_type,
            )
            if new_health == "QUARANTINED":
                quarantined += 1
            elif new_health == "ARCHIVED":
                archived += 1
            elif new_health == "SUNSET":
                sunset += 1
            elif part.repo_health == "PROBATION" and new_health == "ACTIVE":
                promoted += 1

            skill_audit_payload = dict(part.skill_audit or {})
            if sec.high_warnings or sec.medium_flags:
                skill_audit_payload["security_warnings"] = [
                    *sec.high_warnings,
                    *sec.medium_flags,
                ]
                skill_audit_payload["has_high_risk_security"] = sec.risk_level == "HIGH"
                skill_audit_payload["risk_level"] = sec.risk_level

            updated += 1
            if not dry_run:
                import json

                with db.write_tx() as conn:
                    conn.execute(
                        """
                        UPDATE parts_catalog
                        SET stars = ?,
                            forks = ?,
                            github_etag = ?,
                            repo_created_at = ?,
                            repo_pushed_at = ?,
                            metadata_refreshed_at = ?,
                            repo_health = ?,
                            health_reason = ?,
                            hygiene_flags_json = ?,
                            skill_audit_json = ?,
                            needs_review = CASE WHEN ? THEN 1 ELSE needs_review END,
                            needs_reanalysis = CASE WHEN ? THEN 1 ELSE needs_reanalysis END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE repo_id = ?
                        """,
                        (
                            new_stars,
                            new_forks,
                            new_etag,
                            repo_created,
                            repo_pushed,
                            now_str,
                            new_health,
                            new_reason,
                            json.dumps(flags, ensure_ascii=False),
                            json.dumps(skill_audit_payload, ensure_ascii=False)
                            if skill_audit_payload
                            else "",
                            int(set_review),
                            int(drifted),
                            part.repo_id,
                        ),
                    )
    finally:
        if client is not None:
            await client.aclose()

    return HygieneRunStats(
        checked=len(targets),
        updated=updated,
        not_modified_304=not_mod,
        sunset=sunset,
        archived=archived,
        quarantined=quarantined,
        drift_marked=drift_marked,
        probation_promoted=promoted,
        failed=failed,
        rate_limited=rate_limited,
        dry_run=dry_run,
    )
