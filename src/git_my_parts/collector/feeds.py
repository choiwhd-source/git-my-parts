"""Track 1c: Keyless curated RSS/Atom & web aggregator collector."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict

from git_my_parts.collector.community import (
    _NON_REPO_OWNERS,
    COMMUNITY_RECENCY_DAYS,
    GITHUB_META_PROBE_MAX,
    CommunityCandidate,
    _select_round_robin_candidates,
    extract_github_repos_from_text,
    matches_community_interests,
)
from git_my_parts.collector.trending import (
    GitHubRateLimitError,
    compute_rate_limit_wait_seconds,
    is_github_rate_limit_response,
)
from git_my_parts.models import (
    COMMUNITY_MIN_STARS,
    DEFAULT_CURATED_FEEDS,
    PartRecord,
    StaticMetrics,
)
from git_my_parts.storage.db import CatalogDB

logger = logging.getLogger("uvicorn.error")

MAX_ITEMS_PER_FEED = 30
MAX_REPOS_PER_FEED_ITEM = 3
MAX_HTML_FALLBACK_BYTES = 1_572_864
SAME_HOST_DELAY_SECONDS = 1.5
CURATOR_EXEMPT_LABELS: frozenset[str] = frozenset(
    {
        "geeknews",
        "simon willison",
        "latent space",
        "trendshift",
    }
)


def _is_keyword_exempt_feed(feed: FeedSource) -> bool:
    """Return True for curated feeds or /best/* category pages exempt from keyword filtering."""
    if feed.label.strip().lower() in CURATOR_EXEMPT_LABELS:
        return True
    return "gittrend.io/best/" in feed.url.lower()

_JSONLD_SCRIPT_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.DOTALL | re.IGNORECASE,
)
_RELATIVE_REPO_HREF_RE = re.compile(
    r"href=[\"']/repo[s]?/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)[\"']"
)
_REPO_SEGMENT_RE = re.compile(r"/repo[s]?/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
_OWNER_REPO_NAME_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")


class FeedSource(BaseModel):
    """Normalized curated feed configuration entry."""

    model_config = ConfigDict(frozen=True)

    label: str
    url: str


def parse_curated_feeds_config(raw: str) -> list[FeedSource]:
    """Parse newline-delimited 'Label|URL' curated feed entries."""
    feeds: list[FeedSource] = []
    seen_urls: set[str] = set()
    for line in raw.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#") or "|" not in cleaned:
            continue
        label, url = cleaned.split("|", 1)
        label = label.strip()
        url = url.strip()
        if not label or not url.startswith(("http://", "https://")):
            continue
        key = url.lower()
        if key in seen_urls:
            continue
        seen_urls.add(key)
        feeds.append(FeedSource(label=label, url=url))
    return feeds


def serialize_curated_feeds_config(feeds: Sequence[FeedSource]) -> str:
    """Serialize FeedSource entries into newline-delimited 'Label|URL' text."""
    return "\n".join(f"{f.label}|{f.url}" for f in feeds)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _extract_xml_item_text(item: ET.Element) -> tuple[str, str]:
    """Return (match_text, link_and_body_text) from an RSS <item> or Atom <entry>."""
    title_parts: list[str] = []
    body_parts: list[str] = []
    for child in item:
        name = _local_tag(child.tag)
        text = "".join(child.itertext()).strip()
        if name == "title" and text:
            title_parts.append(text)
        elif name == "link":
            href = (child.attrib.get("href") or "").strip()
            if href:
                body_parts.append(href)
            if text:
                body_parts.append(text)
        elif name in {"description", "summary", "content", "encoded"} and text:
            body_parts.append(text)
    title_text = " ".join(title_parts)
    full_body = " ".join([title_text, *body_parts]).strip()
    return title_text, full_body


def _normalize_repo_pair(owner: str, repo: str) -> str | None:
    o = owner.strip()
    r = repo.strip().rstrip(").,;\"'").removesuffix(".git")
    if not o or not r or o.lower() in _NON_REPO_OWNERS:
        return None
    return f"{o}/{r}"


def _extract_repos_from_jsonld_itemlist(html: str) -> list[str]:
    """Extract canonical 'owner/repo' entries from Schema.org ItemList JSON-LD blocks."""
    repos: list[str] = []
    seen: set[str] = set()
    for block in _JSONLD_SCRIPT_RE.findall(html):
        try:
            payload = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        objects = payload if isinstance(payload, list) else [payload]
        for obj in objects:
            if not isinstance(obj, dict) or obj.get("@type") != "ItemList":
                continue
            elems = obj.get("itemListElement")
            if not isinstance(elems, list):
                continue
            for elem in elems:
                if not isinstance(elem, dict):
                    continue
                item = elem.get("item") if isinstance(elem.get("item"), dict) else {}
                candidate_url = str(elem.get("url") or item.get("url") or "")
                candidate_name = str(elem.get("name") or item.get("name") or "")
                repo_id: str | None = None
                seg_match = _REPO_SEGMENT_RE.search(candidate_url)
                if seg_match:
                    repo_id = _normalize_repo_pair(seg_match.group(1), seg_match.group(2))
                if repo_id is None and candidate_name:
                    name_match = _OWNER_REPO_NAME_RE.match(candidate_name.strip())
                    if name_match:
                        repo_id = _normalize_repo_pair(name_match.group(1), name_match.group(2))
                if repo_id is None:
                    continue
                key = repo_id.lower()
                if key not in seen:
                    seen.add(key)
                    repos.append(repo_id)
    return repos


def _extract_repos_from_relative_repo_links(html: str) -> list[str]:
    """Extract canonical 'owner/repo' entries from relative '/repo/owner/repo' hrefs."""
    repos: list[str] = []
    seen: set[str] = set()
    for match in _RELATIVE_REPO_HREF_RE.finditer(html):
        repo_id = _normalize_repo_pair(match.group(1), match.group(2))
        if repo_id is None:
            continue
        key = repo_id.lower()
        if key not in seen:
            seen.add(key)
            repos.append(repo_id)
    return repos


def parse_feed_candidates(
    body: str,
    *,
    feed_label: str,
    require_keyword_match: bool = False,
) -> list[CommunityCandidate]:
    """Extract GitHub repository candidates from RSS/Atom XML or HTML fallback."""
    if not body or not body.strip():
        return []

    candidates: list[CommunityCandidate] = []
    seen_repos: set[str] = set()
    items: list[ET.Element] = []
    try:
        root = ET.fromstring(body.strip())
        if _local_tag(root.tag) in {"rss", "feed", "rdf"}:
            items = [el for el in root.iter() if _local_tag(el.tag) in {"item", "entry"}]
    except ET.ParseError:
        items = []

    if not items:
        trimmed = body[:MAX_HTML_FALLBACK_BYTES]
        raw_repos = _extract_repos_from_jsonld_itemlist(trimmed)
        if not raw_repos:
            combined: list[str] = []
            seen_raw: set[str] = set()
            for r in (
                *_extract_repos_from_relative_repo_links(trimmed),
                *extract_github_repos_from_text(trimmed),
            ):
                if r.lower() not in seen_raw:
                    seen_raw.add(r.lower())
                    combined.append(r)
            raw_repos = combined
        for repo_id in raw_repos:
            if require_keyword_match and not matches_community_interests(repo_id):
                continue
            key = repo_id.lower()
            if key in seen_repos:
                continue
            seen_repos.add(key)
            candidates.append(
                CommunityCandidate(
                    repo_id=repo_id,
                    community_source=feed_label,
                    score=1,
                )
            )
        return candidates[:MAX_ITEMS_PER_FEED]

    for item in items[:MAX_ITEMS_PER_FEED]:
        title_text, full_body = _extract_xml_item_text(item)
        if require_keyword_match and not matches_community_interests(f"{title_text} {full_body}"):
            continue
        item_repos = extract_github_repos_from_text(full_body)[:MAX_REPOS_PER_FEED_ITEM]
        for repo_id in item_repos:
            key = repo_id.lower()
            if key in seen_repos:
                continue
            seen_repos.add(key)
            candidates.append(
                CommunityCandidate(
                    repo_id=repo_id,
                    community_source=feed_label,
                    score=1,
                )
            )
    return candidates


def select_feed_candidates(
    feed_buckets: Sequence[Sequence[CommunityCandidate]],
    *,
    limit: int,
) -> list[CommunityCandidate]:
    """Promote multi-feed repos first, then balance single-feed items via round-robin."""
    if limit <= 0 or not feed_buckets:
        return []

    mention_counts: dict[str, int] = {}
    first_by_repo: dict[str, CommunityCandidate] = {}
    for bucket in feed_buckets:
        for cand in bucket:
            key = cand.repo_id.lower()
            mention_counts[key] = mention_counts.get(key, 0) + 1
            if key not in first_by_repo:
                first_by_repo[key] = cand

    multi_mentioned = sorted(
        (
            cand.model_copy(update={"mentions": mention_counts[key]})
            for key, cand in first_by_repo.items()
            if mention_counts[key] >= 2
        ),
        key=lambda c: c.mentions,
        reverse=True,
    )
    multi_keys = {c.repo_id.lower() for c in multi_mentioned}
    filtered_buckets = [
        [c for c in bucket if c.repo_id.lower() not in multi_keys]
        for bucket in feed_buckets
    ]
    single_selected = _select_round_robin_candidates(
        filtered_buckets,
        limit=max(0, limit - len(multi_mentioned)),
    )
    return [*multi_mentioned[:limit], *single_selected][:limit]


class CuratedFeedCollector:
    """Keyless Track 1c collector across curated RSS/Atom feeds and aggregators."""

    def __init__(
        self,
        db: CatalogDB,
        *,
        github_token: str = "",
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
        same_host_delay_seconds: float = SAME_HOST_DELAY_SECONDS,
    ) -> None:
        self.db = db
        self.github_token = github_token
        self.transport = transport
        self.same_host_delay_seconds = same_host_delay_seconds

    async def _fetch_feed_bucket(
        self,
        client: httpx.AsyncClient,
        feed: FeedSource,
    ) -> list[CommunityCandidate]:
        try:
            resp = await client.get(feed.url, timeout=12.0, follow_redirects=True)
            if resp.status_code != 200:
                logger.warning(
                    "CuratedFeed %s returned HTTP %s (skipped)", feed.label, resp.status_code
                )
                return []
            require_kw = not _is_keyword_exempt_feed(feed)
            return parse_feed_candidates(
                resp.text,
                feed_label=feed.label,
                require_keyword_match=require_kw,
            )
        except Exception as exc:
            logger.warning("CuratedFeed %s fetch failed (skipped): %s", feed.label, exc)
            return []

    async def collect(self, *, limit: int = 10) -> list[str]:
        """Discover GitHub repos from configured curated RSS/Atom and web feeds."""
        if limit <= 0:
            return []

        min_stars = int(
            self.db.get_config("gate.min_stars.community", str(COMMUNITY_MIN_STARS))
            or COMMUNITY_MIN_STARS
        )
        raw_feeds = (
            self.db.get_config("curated.feeds", DEFAULT_CURATED_FEEDS)
            or DEFAULT_CURATED_FEEDS
        )
        feeds = parse_curated_feeds_config(raw_feeds)
        if not feeds:
            return []

        feed_headers = {"User-Agent": "git-my-parts-feeds/0.1"}
        raw_buckets: list[list[CommunityCandidate]] = []
        seen_hosts: set[str] = set()
        async with httpx.AsyncClient(
            timeout=12.0,
            headers=feed_headers,
            transport=self.transport,
        ) as feed_client:
            for feed in feeds:
                host = urlparse(feed.url).netloc.lower()
                if host in seen_hosts and self.same_host_delay_seconds > 0:
                    await asyncio.sleep(self.same_host_delay_seconds)
                seen_hosts.add(host)
                bucket = await self._fetch_feed_bucket(feed_client, feed)
                if bucket:
                    raw_buckets.append(bucket)

        fresh_buckets = [
            [c for c in bucket if self.db.get_part(c.repo_id) is None]
            for bucket in raw_buckets
        ]
        ordered_candidates = select_feed_candidates(
            fresh_buckets,
            limit=min(limit * 5, GITHUB_META_PROBE_MAX),
        )
        if not ordered_candidates:
            return []

        gh_headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "git-my-parts-feeds/0.1",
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
                        "CuratedFeedCollector stopped early on GitHub rate limit (queued=%d): %s",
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
