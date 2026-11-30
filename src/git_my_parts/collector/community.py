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

HN_ALGOLIA_SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"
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
HN_DEFAULT_MIN_POINTS = 30
HN_SHOW_MIN_POINTS = 20


class CommunityCandidate(BaseModel):
    """Normalized GitHub repository candidate discovered from developer communities."""

    model_config = ConfigDict(frozen=True)

    repo_id: str
    community_source: str
    score: int = 0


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
    """Return True if text matches at least one personalized developer interest keyword."""
    lowered = text.lower()
    return any(kw.lower() in lowered for kw in keywords)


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
        days: int = 7,
    ) -> list[CommunityCandidate]:
        cutoff_ts = int((datetime.now(tz=UTC) - timedelta(days=days)).timestamp())
        params = {
            "tags": "story",
            "query": "github.com",
            "numericFilters": f"points>={HN_SHOW_MIN_POINTS},created_at_i>={cutoff_ts}",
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
            is_show_hn = title.lower().startswith("show hn")
            if not is_show_hn and points < HN_DEFAULT_MIN_POINTS:
                continue
            if not is_show_hn and not matches_community_interests(title):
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
        return candidates

    async def _fetch_reddit_arctic_candidates(
        self,
        client: httpx.AsyncClient,
        subreddits: Sequence[str],
        *,
        days: int = 7,
    ) -> list[list[CommunityCandidate]]:
        after_str = (datetime.now(tz=UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        buckets: list[list[CommunityCandidate]] = []
        for raw_sub in subreddits:
            sub = raw_sub.strip()
            if not sub:
                continue
            params = {
                "subreddit": sub,
                "after": after_str,
                "limit": "25",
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
                raw_text = f"{post.get('url') or ''} {post.get('selftext') or ''}"
                label = f"r/{sub} {score}↑" if score > 0 else f"r/{sub}"
                for repo_id in extract_github_repos_from_text(raw_text):
                    sub_cands.append(
                        CommunityCandidate(
                            repo_id=repo_id,
                            community_source=label,
                            score=score,
                        )
                    )
            if sub_cands:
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
            title = str(story.get("title") or "")
            tags = " ".join(str(t) for t in story.get("tags", []))
            if not matches_community_interests(f"{title} {tags}"):
                continue
            score = int(story.get("score") or 0)
            url = str(story.get("url") or "")
            for repo_id in extract_github_repos_from_text(url):
                candidates.append(
                    CommunityCandidate(
                        repo_id=repo_id,
                        community_source=f"Lobsters {score}↑",
                        score=score,
                    )
                )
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

        raw_buckets: list[list[CommunityCandidate]] = []
        if hn_cands:
            raw_buckets.append(hn_cands)
        if lob_cands:
            raw_buckets.append(lob_cands)
        raw_buckets.extend(reddit_buckets)

        fresh_buckets = [
            [c for c in bucket if self.db.get_part(c.repo_id) is None]
            for bucket in raw_buckets
        ]
        ordered_candidates = _select_round_robin_candidates(
            fresh_buckets, limit=min(limit * 3, 30)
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
