"""Track 1b: Keyless community viral collector (Hacker News + Reddit Arctic Shift + Lobste.rs)."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import BaseModel, ConfigDict

from git_my_parts.collector.trending import (
    GitHubRateLimitError,
    compute_rate_limit_wait_seconds,
    is_github_rate_limit_response,
)
from git_my_parts.models import (
    COMMUNITY_MIN_STARS,
    DEFAULT_COMMUNITY_SUBREDDITS,
    PartRecord,
    StaticMetrics,
)
from git_my_parts.storage.db import CatalogDB

logger = logging.getLogger("uvicorn.error")

HN_ALGOLIA_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
ARCTIC_SHIFT_SEARCH_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
LOBSTERS_HOTTEST_URL = "https://lobste.rs/hottest.json"

_GITHUB_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
)

_NON_REPO_OWNERS: frozenset[str] = frozenset(
    {
        "topics",
        "trending",
        "explore",
        "orgs",
        "settings",
        "marketplace",
        "sponsors",
        "features",
        "pricing",
        "login",
        "signup",
        "about",
        "issues",
        "pulls",
        "notifications",
        "search",
        "collections",
        "events",
        "new",
        "apps",
        "users",
        "site",
        "customer-stories",
        "enterprise",
        "security",
        "team",
    }
)

DEFAULT_COMMUNITY_INTEREST_KEYWORDS: tuple[str, ...] = (
    "mcp",
    "claude",
    "gemini",
    "agent",
    "skill",
    "harness",
    "cli",
    "llm",
    "ollama",
    "vllm",
    "ocr",
    "browser",
    "design",
    "ui",
    "unity",
    "godot",
    "pixel",
    "game",
    "embedded",
    "hardware",
    "codebase",
    "context",
    "eval",
    "workflow",
)

COMMUNITY_RECENCY_DAYS = 90
COMMUNITY_LOOKBACK_DAYS = 30
HN_MIN_POINTS = 100
REDDIT_MIN_SCORE = 50
LOBSTERS_MIN_SCORE = 15
REDDIT_SEARCH_LIMIT = 100
GITHUB_META_PROBE_MAX = 50


class CommunityCandidate(BaseModel):
    """Normalized GitHub repository candidate discovered from developer communities."""

    model_config = ConfigDict(frozen=True)

    repo_id: str
    community_source: str
    score: int = 0
    mentions: int = 1


def extract_github_repos_from_text(text: str) -> list[str]:
    """Extract unique canonical 'owner/repo' strings from arbitrary URLs or markdown text."""
    if not text:
        return []
    repos: list[str] = []
    seen: set[str] = set()
    for match in _GITHUB_URL_RE.finditer(text):
        owner = match.group(1).strip()
        repo = match.group(2).rstrip(").,;\"'").removesuffix(".git")
        if not owner or not repo:
            continue
        if owner.lower() in _NON_REPO_OWNERS:
            continue
        repo_id = f"{owner}/{repo}"
        key = repo_id.lower()
        if key not in seen:
            seen.add(key)
            repos.append(repo_id)
    return repos


def matches_community_interests(
    text: str,
    keywords: Sequence[str] = DEFAULT_COMMUNITY_INTEREST_KEYWORDS,
) -> bool:
    """Return True if text matches at least one keyword on word boundaries."""
    if not text:
        return False
    for kw in keywords:
        cleaned = kw.strip()
        if not cleaned:
            continue
        if re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", text, re.IGNORECASE):
            return True
    return False


def _select_round_robin_candidates(
    buckets: Sequence[Sequence[CommunityCandidate]],
    *,
    limit: int,
) -> list[CommunityCandidate]:
    if limit <= 0 or not buckets:
        return []
    selected: list[CommunityCandidate] = []
    seen: set[str] = set()
    pointers = [0] * len(buckets)
    while len(selected) < limit:
        progressed = False
        for b_idx, bucket in enumerate(buckets):
            while pointers[b_idx] < len(bucket):
                cand = bucket[pointers[b_idx]]
                pointers[b_idx] += 1
                key = cand.repo_id.lower()
                if key in seen:
                    continue
                seen.add(key)
                selected.append(cand)
                progressed = True
                break
            if len(selected) >= limit:
                break
        if not progressed:
            break
    return selected


def _merge_and_select_candidates(
    hn_cands: Sequence[CommunityCandidate],
    lob_cands: Sequence[CommunityCandidate],
    reddit_buckets: Sequence[Sequence[CommunityCandidate]],
    *,
    limit: int,
) -> list[CommunityCandidate]:
    """Promote cross-mentioned repos first, then balance HN, Reddit pool, and Lobsters."""
    if limit <= 0:
        return []

    mention_counts: dict[str, int] = {}
    best_by_repo: dict[str, CommunityCandidate] = {}
    all_groups: list[Sequence[CommunityCandidate]] = [hn_cands, lob_cands, *reddit_buckets]
    for group in all_groups:
        seen_in_group: set[str] = set()
        for cand in group:
            key = cand.repo_id.lower()
            mention_counts[key] = mention_counts.get(key, 0) + 1
            prev = best_by_repo.get(key)
            if prev is None or cand.score > prev.score:
                best_by_repo[key] = cand
            seen_in_group.add(key)

    multi_mentioned = sorted(
        (
            cand.model_copy(update={"mentions": mention_counts[key]})
            for key, cand in best_by_repo.items()
            if mention_counts[key] >= 2
        ),
        key=lambda c: (c.mentions, c.score),
        reverse=True,
    )
    multi_keys = {c.repo_id.lower() for c in multi_mentioned}

    def _filter_single(items: Sequence[CommunityCandidate]) -> list[CommunityCandidate]:
        return sorted(
            [c for c in items if c.repo_id.lower() not in multi_keys],
            key=lambda c: c.score,
            reverse=True,
        )

    hn_pool = _filter_single(hn_cands)
    lob_pool = _filter_single(lob_cands)
    filtered_reddit_buckets = [
        b for b in (_filter_single(sub_b) for sub_b in reddit_buckets) if b
    ]
    reddit_pool = _select_round_robin_candidates(
        filtered_reddit_buckets,
        limit=sum(len(b) for b in filtered_reddit_buckets),
    )

    source_pools = [p for p in (hn_pool, reddit_pool, lob_pool) if p]
    single_selected = _select_round_robin_candidates(
        source_pools,
        limit=max(0, limit - len(multi_mentioned)),
    )
    return [*multi_mentioned[:limit], *single_selected][:limit]


class CommunityCollector:
    """Keyless Track 1b collector across HN Algolia, Reddit Arctic Shift, and Lobste.rs."""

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

    async def _fetch_hn_candidates(
        self,
        client: httpx.AsyncClient,
        *,
        days: int = COMMUNITY_LOOKBACK_DAYS,
    ) -> list[CommunityCandidate]:
        cutoff_ts = int((datetime.now(tz=UTC) - timedelta(days=days)).timestamp())
        params = {
            "tags": "story",
            "query": "github.com",
            "numericFilters": f"points>={HN_MIN_POINTS},created_at_i>={cutoff_ts}",
            "hitsPerPage": "50",
        }
        try:
            resp = await client.get(HN_ALGOLIA_SEARCH_URL, params=params, timeout=10.0)
            if resp.status_code != 200:
                logger.warning("HN Algolia returned HTTP %s", resp.status_code)
                return []
            hits = resp.json().get("hits", [])
        except Exception as exc:
            logger.warning("HN Algolia fetch failed: %s", exc)
            return []

        candidates: list[CommunityCandidate] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            title = str(hit.get("title") or "")
            points = int(hit.get("points") or 0)
            if points < HN_MIN_POINTS:
                continue
            if not matches_community_interests(title):
                continue
            raw_text = f"{hit.get('url') or ''} {hit.get('story_text') or ''}"
            for repo_id in extract_github_repos_from_text(raw_text):
                candidates.append(
                    CommunityCandidate(
                        repo_id=repo_id,
                        community_source=f"HN {points}pts",
                        score=points,
                    )
                )
        candidates.sort(key=lambda c: c.score, reverse=True)
        return candidates

    async def _fetch_reddit_arctic_candidates(
        self,
        client: httpx.AsyncClient,
        subreddits: Sequence[str],
        *,
        days: int = COMMUNITY_LOOKBACK_DAYS,
    ) -> list[list[CommunityCandidate]]:
        after_str = (datetime.now(tz=UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        buckets: list[list[CommunityCandidate]] = []
        for raw_sub in subreddits:
            sub = raw_sub.strip()
            if not sub:
                continue
            params = {
                "subreddit": sub,
                "query": "github.com",
                "after": after_str,
                "limit": str(REDDIT_SEARCH_LIMIT),
                "sort": "desc",
            }
            try:
                resp = await client.get(ARCTIC_SHIFT_SEARCH_URL, params=params, timeout=10.0)
                if resp.status_code != 200:
                    logger.warning(
                        "Arctic Shift r/%s returned HTTP %s (skipped)", sub, resp.status_code
                    )
                    continue
                posts = resp.json().get("data", [])
            except Exception as exc:
                logger.warning("Arctic Shift r/%s fetch failed (skipped): %s", sub, exc)
                continue

            sub_cands: list[CommunityCandidate] = []
            for post in posts:
                if not isinstance(post, dict):
                    continue
                score = int(post.get("score") or 0)
                if score < REDDIT_MIN_SCORE:
                    continue
                raw_text = f"{post.get('url') or ''} {post.get('selftext') or ''}"
                label = f"r/{sub} {score}↑"
                for repo_id in extract_github_repos_from_text(raw_text):
                    sub_cands.append(
                        CommunityCandidate(
                            repo_id=repo_id,
                            community_source=label,
                            score=score,
                        )
                    )
            if sub_cands:
                sub_cands.sort(key=lambda c: c.score, reverse=True)
                buckets.append(sub_cands)
        return buckets

    async def _fetch_lobsters_candidates(
        self,
        client: httpx.AsyncClient,
    ) -> list[CommunityCandidate]:
        try:
            resp = await client.get(LOBSTERS_HOTTEST_URL, timeout=10.0)
            if resp.status_code != 200:
                logger.warning("Lobste.rs returned HTTP %s", resp.status_code)
                return []
            stories = resp.json()
        except Exception as exc:
            logger.warning("Lobste.rs fetch failed: %s", exc)
            return []

        if not isinstance(stories, list):
            return []
        candidates: list[CommunityCandidate] = []
        for story in stories:
            if not isinstance(story, dict):
                continue
            score = int(story.get("score") or 0)
            if score < LOBSTERS_MIN_SCORE:
                continue
            title = str(story.get("title") or "")
            tags = " ".join(str(t) for t in story.get("tags", []))
            if not matches_community_interests(f"{title} {tags}"):
                continue
            url = str(story.get("url") or "")
            for repo_id in extract_github_repos_from_text(url):
                candidates.append(
                    CommunityCandidate(
                        repo_id=repo_id,
                        community_source=f"Lobsters {score}↑",
                        score=score,
                    )
                )
        candidates.sort(key=lambda c: c.score, reverse=True)
        return candidates

    async def collect(self, *, limit: int = 10) -> list[str]:
        """Discover GitHub repos from HN, Reddit Arctic Shift, and Lobste.rs."""
        if limit <= 0:
            return []

        min_stars = int(
            self.db.get_config("gate.min_stars.community", str(COMMUNITY_MIN_STARS))
            or COMMUNITY_MIN_STARS
        )
        raw_subs = (
            self.db.get_config("community.subreddits", DEFAULT_COMMUNITY_SUBREDDITS)
            or DEFAULT_COMMUNITY_SUBREDDITS
        )
        subreddits = [s.strip() for s in raw_subs.split(",") if s.strip()]

        comm_headers = {"User-Agent": "git-my-parts-community/0.1"}
        async with httpx.AsyncClient(
            timeout=10.0,
            headers=comm_headers,
            transport=self.transport,
        ) as comm_client:
            hn_cands = await self._fetch_hn_candidates(comm_client)
            lob_cands = await self._fetch_lobsters_candidates(comm_client)
            reddit_buckets = await self._fetch_reddit_arctic_candidates(comm_client, subreddits)

        fresh_hn = [c for c in hn_cands if self.db.get_part(c.repo_id) is None]
        fresh_lob = [c for c in lob_cands if self.db.get_part(c.repo_id) is None]
        fresh_reddit = [
            [c for c in bucket if self.db.get_part(c.repo_id) is None]
            for bucket in reddit_buckets
        ]
        ordered_candidates = _merge_and_select_candidates(
            fresh_hn,
            fresh_lob,
            fresh_reddit,
            limit=min(limit * 5, GITHUB_META_PROBE_MAX),
        )
        if not ordered_candidates:
            return []

        gh_headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "git-my-parts-community/0.1",
        }
        if self.github_token:
            gh_headers["Authorization"] = f"Bearer {self.github_token}"

        now = datetime.now(tz=UTC)
        cutoff_dt = now - timedelta(days=COMMUNITY_RECENCY_DAYS)
        queued: list[str] = []

        async with httpx.AsyncClient(
            timeout=15.0,
            headers=gh_headers,
            transport=self.transport,
        ) as gh_client:
            for cand in ordered_candidates:
                if len(queued) >= limit:
                    break
                resp = await gh_client.get(f"https://api.github.com/repos/{cand.repo_id}")
                if is_github_rate_limit_response(resp):
                    wait_s = compute_rate_limit_wait_seconds(resp)
                    logger.warning(
                        "CommunityCollector stopped early on GitHub rate limit (queued=%d): %s",
                        len(queued),
                        GitHubRateLimitError(
                            f"GitHub API rate limit exceeded for {cand.repo_id}",
                            retry_after_seconds=wait_s,
                        ),
                    )
                    break
                if resp.status_code != 200:
                    continue
                meta = resp.json()
                if bool(meta.get("archived", False)) or bool(meta.get("fork", False)):
                    continue
                stars = int(meta.get("stargazers_count") or 0)
                if stars < min_stars:
                    continue
                pushed_raw = str(meta.get("pushed_at") or "")
                if pushed_raw:
                    pushed_at = datetime.fromisoformat(pushed_raw.replace("Z", "+00:00"))
                    if pushed_at < cutoff_dt:
                        continue

                canonical_id = str(meta.get("full_name") or cand.repo_id)
                if self.db.get_part(canonical_id) is not None:
                    continue
                self.db.upsert_part(
                    PartRecord(
                        repo_id=canonical_id,
                        url=str(meta.get("html_url") or f"https://github.com/{canonical_id}"),
                        default_branch=str(meta.get("default_branch") or "main"),
                        source_track="trend",
                        priority="P1",
                        status="PENDING",
                        community_source=cand.community_source,
                        static_metrics=StaticMetrics(
                            stars=stars,
                            forks=int(meta.get("forks_count") or 0),
                            main_language=str(meta.get("language") or "Unknown"),
                        ),
                    )
                )
                queued.append(canonical_id)
        return queued
