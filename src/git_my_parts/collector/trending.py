"""Track 1: proven-popularity repository collector using dynamic keywords."""

import asyncio
import logging
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from git_my_parts.collector.preprocessor import DEFAULT_MIN_STARS, NICHE_MIN_STARS, NICHE_TOPICS
from git_my_parts.models import PartRecord, StaticMetrics
from git_my_parts.storage.db import CatalogDB

MAX_OR_TERMS_PER_QUERY = 5
MAX_GITHUB_QUERY_LEN = 256
PROVEN_RECENCY_DAYS = 180
DEFAULT_SEARCH_TIMEOUT = 15.0

logger = logging.getLogger("uvicorn.error")


class GitHubRateLimitError(RuntimeError):
    """Raised when GitHub API returns 403/429 rate limit exceeded."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def is_github_rate_limit_response(resp: httpx.Response) -> bool:
    """Return True if an HTTP response indicates GitHub API rate-limit exhaustion."""
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    if resp.headers.get("X-RateLimit-Remaining") == "0":
        return True
    return "rate limit" in resp.text.lower()


def compute_rate_limit_wait_seconds(
    resp: httpx.Response, *, now_ts: float | None = None
) -> float | None:
    """Compute seconds to wait from Retry-After or X-RateLimit-Reset headers."""
    retry_after = resp.headers.get("Retry-After")
    if retry_after is not None:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            pass
    reset_hdr = resp.headers.get("X-RateLimit-Reset")
    if reset_hdr is not None:
        try:
            reset_ts = float(reset_hdr)
            return max(0.0, reset_ts - (now_ts if now_ts is not None else time.time()))
        except ValueError:
            pass
    return None


def build_trend_queries(
    keywords: Sequence[str],
    *,
    default_min_stars: int = DEFAULT_MIN_STARS,
    niche_min_stars: int = NICHE_MIN_STARS,
    reference_date: date | None = None,
) -> list[str]:
    """Batch active keywords into <=256-char GitHub Search queries with OR operators."""
    ref = reference_date or date.today()
    cutoff = (ref - timedelta(days=PROVEN_RECENCY_DAYS)).isoformat()

    niche_kws = [k.strip() for k in keywords if k.strip() and k.strip().lower() in NICHE_TOPICS]
    general_kws = [
        k.strip() for k in keywords if k.strip() and k.strip().lower() not in NICHE_TOPICS
    ]

    queries: list[str] = []
    for kws, min_stars in ((niche_kws, niche_min_stars), (general_kws, default_min_stars)):
        suffix = f" stars:>={min_stars} pushed:>={cutoff} archived:false"
        batch: list[str] = []
        for kw in kws:
            candidate = [*batch, kw]
            expr = f"({' OR '.join(candidate)}){suffix}"
            if len(candidate) > MAX_OR_TERMS_PER_QUERY or len(expr) > MAX_GITHUB_QUERY_LEN:
                if batch:
                    queries.append(f"({' OR '.join(batch)}){suffix}")
                batch = [kw]
            else:
                batch = candidate
        if batch:
            queries.append(f"({' OR '.join(batch)}){suffix}")
    return queries


async def search_github_repositories(
    client: httpx.AsyncClient,
    query: str,
    *,
    per_page: int = 20,
    max_backoff_seconds: float = 30.0,
) -> list[dict[str, Any]]:
    """Query GitHub Search API with 403/429 Retry-After backoff."""
    url = "https://api.github.com/search/repositories"
    params: dict[str, str | int] = {
        "q": query,
        "sort": "stars",
        "order": "desc",
        "per_page": per_page,
    }
    for attempt in range(3):
        resp = await client.get(url, params=params)
        if resp.status_code == 200:
            return list(resp.json().get("items", []))
        if is_github_rate_limit_response(resp):
            wait = compute_rate_limit_wait_seconds(resp)
            if attempt < 2 and wait is not None and wait <= max_backoff_seconds:
                await asyncio.sleep(max(0.0, wait))
                continue
            if attempt < 2 and wait is None:
                await asyncio.sleep(min(2.0 * (attempt + 1), max_backoff_seconds))
                continue
            raise GitHubRateLimitError(
                f"GitHub Search API rate limit exceeded (status={resp.status_code}, wait={wait}s)",
                retry_after_seconds=wait,
            )
        resp.raise_for_status()
    return []


class TrendCollector:
    """Track 1 collector queuing proven-popularity repositories as P1 PENDING."""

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
        """Run Track 1 queries and enqueue newly discovered repos as P1 PENDING."""
        default_min = int(
            self.db.get_config("gate.min_stars.default", str(DEFAULT_MIN_STARS))
            or DEFAULT_MIN_STARS
        )
        niche_min = int(
            self.db.get_config("gate.min_stars.niche", str(NICHE_MIN_STARS)) or NICHE_MIN_STARS
        )
        keywords = self.db.get_active_keywords("track1")
        queries = build_trend_queries(
            keywords,
            default_min_stars=default_min,
            niche_min_stars=niche_min,
            reference_date=datetime.now(tz=UTC).date(),
        )

        headers = {"User-Agent": "git-my-parts-collector"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        queued: list[str] = []
        async with httpx.AsyncClient(
            timeout=DEFAULT_SEARCH_TIMEOUT,
            headers=headers,
            transport=self.transport,
        ) as client:
            for q in queries:
                if len(queued) >= limit:
                    break
                try:
                    items = await search_github_repositories(
                        client,
                        q,
                        per_page=min(20, limit - len(queued)),
                        max_backoff_seconds=self.max_backoff_seconds,
                    )
                except GitHubRateLimitError as exc:
                    logger.warning(
                        "TrendCollector stopped early due to GitHub rate limit (queued=%d): %s",
                        len(queued),
                        exc,
                    )
                    break
                for item in items:
                    if len(queued) >= limit:
                        break
                    repo_id = str(item["full_name"])
                    if self.db.get_part(repo_id) is not None:
                        continue
                    self.db.upsert_part(
                        PartRecord(
                            repo_id=repo_id,
                            url=str(item["html_url"]),
                            default_branch=str(item.get("default_branch", "main")),
                            source_track="trend",
                            priority="P1",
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
