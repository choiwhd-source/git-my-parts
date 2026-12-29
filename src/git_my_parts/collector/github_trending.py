"""Track 1d: GitHub Trending (daily/weekly/monthly) HTML scraper and hybrid collector."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence

import httpx

from git_my_parts.collector.community import (
    DEFAULT_COMMUNITY_INTEREST_KEYWORDS,
    matches_community_interests,
)
from git_my_parts.models import PartRecord, StaticMetrics, TrendingPeriod, TrendingRepoItem
from git_my_parts.storage.db import CatalogDB

logger = logging.getLogger("uvicorn.error")

GITHUB_TRENDING_BASE_URL = "https://github.com/trending"
TRENDING_PERIODS: tuple[TrendingPeriod, ...] = ("daily", "weekly", "monthly")
DEFAULT_TRENDING_TIMEOUT = 15.0
TRENDING_CACHE_TTL_HOURS = 6
_USER_AGENT = "git-my-parts/1.0"

_ARTICLE_RE = re.compile(r"<article[^>]*Box-row[^>]*>(.*?)</article>", re.S | re.I)
_REPO_HREF_RE = re.compile(
    r'<h2[^>]*>.*?<a[^>]*href="/([^/"?#\s]+/[^/"?#\s]+)"',
    re.S | re.I,
)
_DESC_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S | re.I)
_LANG_RE = re.compile(
    r'<span[^>]*itemprop=["\']programmingLanguage["\'][^>]*>(.*?)</span>',
    re.S | re.I,
)
_DELTA_RE = re.compile(
    r"([\d,]+)\s+stars?\s+(?:today|this\s+week|this\s+month)",
    re.I,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NUM_RE = re.compile(r"[\d,]+")


def _clean_text(raw: str) -> str:
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _parse_int(raw: str) -> int:
    match = _NUM_RE.search(raw)
    if not match:
        return 0
    try:
        return max(0, int(match.group(0).replace(",", "")))
    except ValueError:
        return 0


def _extract_link_count(block: str, repo_id: str, suffix: str) -> int:
    pattern = re.compile(
        rf'href="/{re.escape(repo_id)}/{re.escape(suffix)}"[^>]*>(.*?)</a>',
        re.S | re.I,
    )
    match = pattern.search(block)
    if not match:
        return 0
    return _parse_int(_clean_text(match.group(1)))


def parse_github_trending_html(
    raw_html: str,
    period: TrendingPeriod,
) -> list[TrendingRepoItem]:
    """Parse GitHub Trending HTML into immutable TrendingRepoItem records."""
    if not raw_html:
        return []
    items: list[TrendingRepoItem] = []
    seen: set[str] = set()
    for block in _ARTICLE_RE.findall(raw_html):
        href_match = _REPO_HREF_RE.search(block)
        if not href_match:
            continue
        repo_id = href_match.group(1).strip().strip("/")
        parts = repo_id.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            continue
        key = repo_id.lower()
        if key in seen:
            continue
        seen.add(key)

        desc_match = _DESC_RE.search(block)
        description = _clean_text(desc_match.group(1)) if desc_match else ""

        lang_match = _LANG_RE.search(block)
        language = _clean_text(lang_match.group(1)) if lang_match else ""
        if not language:
            language = "Unknown"

        stars = _extract_link_count(block, repo_id, "stargazers")
        forks = _extract_link_count(block, repo_id, "forks")

        delta_match = _DELTA_RE.search(block)
        stars_delta = _parse_int(delta_match.group(1)) if delta_match else 0

        items.append(
            TrendingRepoItem(
                period=period,
                rank=len(items) + 1,
                repo_id=repo_id,
                url=f"https://github.com/{repo_id}",
                description=description,
                language=language,
                stars=stars,
                forks=forks,
                stars_delta=stars_delta,
            )
        )
    return items


def load_interest_filter_keywords(db: CatalogDB) -> tuple[list[str], list[str]]:
    """Return (interest_keywords, blocked_keywords) used for trending filtering."""
    dynamic_kws = db.get_active_keywords("track1")
    interest_keywords = list(
        dict.fromkeys([*dynamic_kws, *DEFAULT_COMMUNITY_INTEREST_KEYWORDS])
    )
    blocked_kws = db.list_active_blocked_keywords()
    return interest_keywords, blocked_kws


def is_interest_trending_item(
    item: TrendingRepoItem,
    interest_keywords: Sequence[str],
    blocked_keywords: Sequence[str],
) -> bool:
    """Return True if a trending item matches interest keywords and is not blocked."""
    haystack = f"{item.repo_id} {item.description}"
    if blocked_keywords and matches_community_interests(haystack, blocked_keywords):
        return False
    return matches_community_interests(haystack, interest_keywords)


class GitHubTrendingCollector:
    """Fetches GitHub Trending snapshots and queues keyword-matched new repos as P1 PENDING."""

    def __init__(
        self,
        db: CatalogDB,
        *,
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
        timeout: float = DEFAULT_TRENDING_TIMEOUT,
    ) -> None:
        self.db = db
        self.transport = transport
        self.timeout = timeout

    async def fetch_period(self, period: TrendingPeriod) -> list[TrendingRepoItem]:
        """Fetch and cache a single trending period; preserves prior cache on empty/error."""
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        }
        async with httpx.AsyncClient(
            headers=headers,
            transport=self.transport,
            timeout=self.timeout,
            follow_redirects=True,
        ) as client:
            resp = await client.get(GITHUB_TRENDING_BASE_URL, params={"since": period})
            resp.raise_for_status()
            items = parse_github_trending_html(resp.text, period)
        if not items:
            logger.warning(
                "GitHub Trending (%s) returned 0 parsed items; keeping prior cache",
                period,
            )
            return []
        self.db.replace_trending_snapshot(period, items)
        return items

    async def refresh_all(
        self,
        periods: Sequence[TrendingPeriod] = TRENDING_PERIODS,
    ) -> dict[str, int]:
        """Refresh all requested periods with per-period error isolation."""
        counts: dict[str, int] = {}
        for period in periods:
            try:
                items = await self.fetch_period(period)
                counts[period] = len(items)
            except Exception as exc:
                logger.warning("GitHub Trending (%s) refresh failed: %s", period, exc)
                counts[period] = 0
        return counts

    async def collect(
        self,
        *,
        periods: Sequence[TrendingPeriod] = TRENDING_PERIODS,
        limit: int = 20,
    ) -> list[str]:
        """Refresh trending cache and enqueue keyword-matched unseen repos as P1 PENDING."""
        await self.refresh_all(periods)
        if limit <= 0:
            return []

        interest_keywords, blocked_kws = load_interest_filter_keywords(self.db)

        merged: list[TrendingRepoItem] = []
        seen: set[str] = set()
        for period in periods:
            items, _ = self.db.list_trending_snapshot(period)
            for item in items:
                key = item.repo_id.lower()
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)

        queued: list[str] = []
        for item in merged:
            if len(queued) >= limit:
                break
            if not is_interest_trending_item(item, interest_keywords, blocked_kws):
                continue
            if self.db.get_part(item.repo_id) is not None:
                continue
            self.db.upsert_part(
                PartRecord(
                    repo_id=item.repo_id,
                    url=item.url,
                    source_track="trend",
                    priority="P1",
                    status="PENDING",
                    community_source="github_trending",
                    static_metrics=StaticMetrics(
                        stars=item.stars,
                        forks=item.forks,
                        main_language=item.language,
                    ),
                )
            )
            queued.append(item.repo_id)
        return queued
