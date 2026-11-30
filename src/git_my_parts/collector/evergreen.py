"""Track 2: Evergreen proven-masterpiece collector and Awesome repo link extractor."""

import logging
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

import httpx

from git_my_parts.collector.preprocessor import DEFAULT_MIN_STARS, NICHE_MIN_STARS
from git_my_parts.collector.trending import (
    PROVEN_RECENCY_DAYS,
    GitHubRateLimitError,
    search_github_repositories,
)
from git_my_parts.models import PartRecord, StaticMetrics
from git_my_parts.storage.db import CatalogDB

_GITHUB_REPO_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
EVERGREEN_FETCH_PER_QUERY = 50  # GitHub Search API max is 100; 50 skips already-indexed top-10
logger = logging.getLogger("uvicorn.error")


def build_evergreen_queries(
    *,
    default_min_stars: int = DEFAULT_MIN_STARS,
    niche_min_stars: int = NICHE_MIN_STARS,
    reference_date: date | None = None,
) -> list[str]:
    """Generate dynamic-date Evergreen GitHub Search queries."""
    ref = reference_date or date.today()
    cutoff = (ref - timedelta(days=PROVEN_RECENCY_DAYS)).isoformat()
    return [
        f"topic:mcp-server stars:>={niche_min_stars} pushed:>={cutoff} archived:false",
        f"topic:llm-agent stars:>={default_min_stars} pushed:>={cutoff} archived:false",
        (
            f"(local-llm OR ollama OR vllm OR llama.cpp) "
            f"stars:>={default_min_stars} pushed:>={cutoff} archived:false"
        ),
        (
            f"(embedded OR stm32 OR firmware) (ai OR llm OR mcp) "
            f"stars:>={niche_min_stars} pushed:>={cutoff} archived:false"
        ),
        (
            f"(spec-driven OR prd OR cursorrules OR claude-code) "
            f"stars:>={niche_min_stars} pushed:>={cutoff} archived:false"
        ),
        (
            f"(unity-mcp OR godot-mcp OR unreal-mcp OR gamedev) "
            f"in:name,description stars:>={niche_min_stars} pushed:>={cutoff} archived:false"
        ),
    ]


def select_round_robin_items(
    buckets: Sequence[Sequence[dict[str, object]]],
    *,
    limit: int,
) -> list[dict[str, object]]:
    """Select up to `limit` unique repos in round-robin order across query buckets."""
    if limit <= 0 or not buckets:
        return []
    selected: list[dict[str, object]] = []
    seen: set[str] = set()
    pointers = [0] * len(buckets)
    while len(selected) < limit:
        progressed = False
        for b_idx, bucket in enumerate(buckets):
            while pointers[b_idx] < len(bucket):
                item = bucket[pointers[b_idx]]
                pointers[b_idx] += 1
                key = str(item.get("full_name") or "").lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                selected.append(item)
                progressed = True
                break
            if len(selected) >= limit:
                break
        if not progressed:
            break
    return selected


def extract_awesome_github_repos(readme_text: str) -> list[str]:
    """Extract unique 'owner/repo' identifiers referenced in an Awesome README."""
    repos: list[str] = []
    seen: set[str] = set()
    for match in _GITHUB_REPO_RE.finditer(readme_text):
        repo_id = match.group(1).rstrip(").,;\"'").removesuffix(".git")
        if repo_id.lower() not in seen:
            seen.add(repo_id.lower())
            repos.append(repo_id)
    return repos


def compute_seed_delta_repos(
    current_repos: list[str],
    snapshot_repos: list[str],
    *,
    seed_repo_id: str = "",
) -> list[str]:
    """Compute newly added repos (S_current \\ S_snapshot) excluding the seed repo itself."""
    snap_lower = {r.lower() for r in snapshot_repos}
    seed_lower = seed_repo_id.lower()
    return [
        r
        for r in current_repos
        if r.lower() not in snap_lower and r.lower() != seed_lower
    ]


class AwesomeSeedHarvester:
    """Track 2b 2-stage fast harvester (Reverse Intersection + Weekly Snapshot Diff)."""

    def __init__(
        self,
        db: CatalogDB,
        *,
        github_token: str = "",
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
        max_backoff_seconds: float = 30.0,
    ) -> None:
        self.db = db
        self.github_token = github_token
        self.transport = transport
        self.max_backoff_seconds = max_backoff_seconds

    async def _fetch_seed_readme(self, client: httpx.AsyncClient, repo_id: str) -> str:
        for branch in ("HEAD", "main", "master"):
            raw_url = f"https://raw.githubusercontent.com/{repo_id}/{branch}/README.md"
            resp = await client.get(raw_url)
            if resp.status_code == 200 and resp.text.strip():
                return resp.text
        return ""

    def _enqueue_item(self, item: dict[str, object]) -> str | None:
        repo_id = str(item["full_name"])
        if self.db.get_part(repo_id) is not None:
            return None
        self.db.upsert_part(
            PartRecord(
                repo_id=repo_id,
                url=str(item["html_url"]),
                default_branch=str(item.get("default_branch", "main")),
                source_track="evergreen",
                priority="P2",
                status="PENDING",
                static_metrics=StaticMetrics(
                    stars=int(item.get("stargazers_count", 0) or 0),
                    forks=int(item.get("forks_count", 0) or 0),
                    main_language=str(item.get("language") or "Unknown"),
                ),
            )
        )
        return repo_id

    async def harvest_seed(
        self,
        repo_id: str,
        *,
        limit: int = 3,
        reference_date: date | None = None,
    ) -> list[str]:
        """Harvest up to `limit` proven repositories from a single awesome-* seed repo."""
        seed = self.db.get_awesome_seed(repo_id)
        if seed is None:
            self.db.add_awesome_seed(repo_id, source="manual")
            seed = self.db.get_awesome_seed(repo_id)
        if seed is None:
            return []

        niche_min = int(
            self.db.get_config("gate.min_stars.niche", str(NICHE_MIN_STARS)) or NICHE_MIN_STARS
        )
        ref = reference_date or datetime.now(tz=UTC).date()
        cutoff = (ref - timedelta(days=PROVEN_RECENCY_DAYS)).isoformat()

        headers = {"User-Agent": "git-my-parts-seed-harvester"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        queued: list[str] = []
        async with httpx.AsyncClient(
            timeout=15.0,
            headers=headers,
            transport=self.transport,
        ) as client:
            readme_text = await self._fetch_seed_readme(client, str(seed["repo_id"]))
            if not readme_text:
                return []
            current_repos = extract_awesome_github_repos(readme_text)
            awesome_lower = {
                r.lower()
                for r in current_repos
                if r.lower() != str(seed["repo_id"]).lower()
            }
            snapshot_repos = list(seed.get("snapshot_repos") or [])

            # Stage 2: Weekly Snapshot Diff (only check newly added PR links)
            if snapshot_repos:
                delta_repos = compute_seed_delta_repos(
                    current_repos,
                    snapshot_repos,
                    seed_repo_id=str(seed["repo_id"]),
                )
                for candidate in delta_repos:
                    if len(queued) >= limit:
                        break
                    if self.db.get_part(candidate) is not None:
                        continue
                    meta_resp = await client.get(f"https://api.github.com/repos/{candidate}")
                    if meta_resp.status_code != 200:
                        continue
                    meta = meta_resp.json()
                    pushed = str(meta.get("pushed_at") or "")[:10]
                    stars = int(meta.get("stargazers_count", 0) or 0)
                    if bool(meta.get("archived", False)) or stars < niche_min or pushed < cutoff:
                        continue
                    added = self._enqueue_item(meta)
                    if added:
                        queued.append(added)

            # Stage 1 (or fallback when delta yielded 0): 1-call Reverse Intersection
            if not queued:
                domain_q = str(seed.get("domain_query") or "mcp OR agent OR skill")
                search_q = (
                    f"({domain_q}) stars:>={niche_min} pushed:>={cutoff} archived:false"
                )
                try:
                    items = await search_github_repositories(
                        client,
                        search_q,
                        per_page=100,
                        max_backoff_seconds=self.max_backoff_seconds,
                    )
                except GitHubRateLimitError as exc:
                    logger.warning(
                        "AwesomeSeedHarvester stopped early for seed=%s due to rate limit: %s",
                        seed["repo_id"],
                        exc,
                    )
                    return queued
                for item in items:
                    if len(queued) >= limit:
                        break
                    full_name = str(item.get("full_name") or "")
                    if full_name.lower() not in awesome_lower:
                        continue
                    added = self._enqueue_item(item)
                    if added:
                        queued.append(added)

            self.db.record_seed_harvest(str(seed["repo_id"]), current_repos, len(queued))
        return queued

    async def harvest_active_seeds(
        self,
        *,
        per_seed_limit: int = 3,
        total_limit: int = 10,
    ) -> dict[str, list[str]]:
        """Harvest from all active awesome-* seeds up to per_seed_limit and total_limit."""
        results: dict[str, list[str]] = {}
        total_queued = 0
        for seed in self.db.list_all_awesome_seeds():
            if not seed.get("is_active") or total_queued >= total_limit:
                continue
            rem = min(per_seed_limit, total_limit - total_queued)
            repo_id = str(seed["repo_id"])
            harvested = await self.harvest_seed(repo_id, limit=rem)
            results[repo_id] = harvested
            total_queued += len(harvested)
        return results


class EvergreenCollector:
    """Track 2 collector queuing established open-source masterpieces as P2 PENDING."""

    def __init__(
        self,
        db: CatalogDB,
        *,
        github_token: str = "",
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
        max_backoff_seconds: float = 30.0,
    ) -> None:
        self.db = db
        self.github_token = github_token
        self.transport = transport
        self.max_backoff_seconds = max_backoff_seconds

    async def collect(self, *, limit: int = 20) -> list[str]:
        """Run Evergreen queries and enqueue new proven repositories in round-robin order."""
        default_min = int(
            self.db.get_config("gate.min_stars.default", str(DEFAULT_MIN_STARS))
            or DEFAULT_MIN_STARS
        )
        niche_min = int(
            self.db.get_config("gate.min_stars.niche", str(NICHE_MIN_STARS)) or NICHE_MIN_STARS
        )
        queries = build_evergreen_queries(
            default_min_stars=default_min,
            niche_min_stars=niche_min,
            reference_date=datetime.now(tz=UTC).date(),
        )
        if limit <= 0 or not queries:
            return []

        headers = {"User-Agent": "git-my-parts-evergreen"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        per_query_fetch = max(EVERGREEN_FETCH_PER_QUERY, min(100, limit))
        buckets: list[list[dict[str, object]]] = []
        async with httpx.AsyncClient(
            timeout=15.0,
            headers=headers,
            transport=self.transport,
        ) as client:
            for q in queries:
                try:
                    items = await search_github_repositories(
                        client,
                        q,
                        per_page=per_query_fetch,
                        max_backoff_seconds=self.max_backoff_seconds,
                    )
                except GitHubRateLimitError as exc:
                    logger.warning(
                        "EvergreenCollector stopped early due to GitHub rate limit "
                        "(queries_fetched=%d/%d): %s",
                        len(buckets),
                        len(queries),
                        exc,
                    )
                    break
                fresh_items = [
                    item for item in items if self.db.get_part(str(item["full_name"])) is None
                ]
                buckets.append(fresh_items)

        selected = select_round_robin_items(buckets, limit=limit)
        queued: list[str] = []
        for item in selected:
            repo_id = str(item["full_name"])
            self.db.upsert_part(
                PartRecord(
                    repo_id=repo_id,
                    url=str(item["html_url"]),
                    default_branch=str(item.get("default_branch", "main")),
                    source_track="evergreen",
                    priority="P2",
                    status="PENDING",
                    static_metrics=StaticMetrics(
                        stars=int(item.get("stargazers_count", 0)),
                        forks=int(item.get("forks_count", 0)),
                        main_language=str(item.get("language") or "Unknown"),
                    ),
                )
            )
            queued.append(repo_id)
        return queued
