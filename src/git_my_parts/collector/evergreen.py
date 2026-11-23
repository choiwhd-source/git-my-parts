"""Track 2: Evergreen proven-masterpiece collector and Awesome repo link extractor."""

import re
from datetime import UTC, date, datetime, timedelta

import httpx

from git_my_parts.collector.preprocessor import DEFAULT_MIN_STARS, NICHE_MIN_STARS
from git_my_parts.collector.trending import PROVEN_RECENCY_DAYS, search_github_repositories
from git_my_parts.models import PartRecord, StaticMetrics
from git_my_parts.storage.db import CatalogDB

_GITHUB_REPO_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")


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
        """Run Evergreen queries and enqueue new proven repositories as P2 PENDING."""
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

        headers = {"User-Agent": "git-my-parts-evergreen"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        queued: list[str] = []
        async with httpx.AsyncClient(
            timeout=15.0,
            headers=headers,
            transport=self.transport,
        ) as client:
            for q in queries:
                if len(queued) >= limit:
                    break
                items = await search_github_repositories(
                    client,
                    q,
                    per_page=min(20, limit - len(queued)),
                    max_backoff_seconds=self.max_backoff_seconds,
                )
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
