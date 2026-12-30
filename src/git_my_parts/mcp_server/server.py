"""FastMCP server (gmp-mcp) exposing search_parts, fetch_part_code, and add_manual_repo."""

from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from fastmcp import FastMCP

from git_my_parts.collector.diagnostics import (
    RepoMetadataSnapshot,
    diagnose_why_missed,
    parse_github_repo_id,
)
from git_my_parts.config import get_settings
from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.extractor.slicer import SliceMode
from git_my_parts.models import AdoptionStatus, PartRecord, PartReview, SortPreference
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import HybridSearchEngine, SearchFilters


class QueryEmbedder(Protocol):
    """Protocol for generating dense query vectors."""

    async def embed(self, text: str) -> list[float] | None:
        """Return an embedding vector for text or None to fall back to FTS5+Rubric."""
        ...


class RepoMetadataFetcher(Protocol):
    """Protocol for fetching GitHub repository metadata for Why-Missed diagnosis."""

    async def fetch_metadata(self, repo_id: str) -> RepoMetadataSnapshot:
        """Fetch current stars, timestamps, topics, and description."""
        ...


class ManualAnalyzer(Protocol):
    """Protocol for immediate P0 analysis of manually submitted repositories."""

    async def analyze(self, repo_id: str, url: str) -> PartRecord:
        """Analyze, score, and persist a P0 repository."""
        ...


class GitHubApiMetadataFetcher:
    """Default async GitHub REST metadata fetcher with 10s timeout."""

    def __init__(self, github_token: str = "") -> None:
        self.github_token = github_token

    async def fetch_metadata(self, repo_id: str) -> RepoMetadataSnapshot:
        """Fetch repository metadata from GitHub REST API."""
        headers = {"User-Agent": "git-my-parts-mcp"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        async with httpx.AsyncClient(
            timeout=10.0,
            headers=headers,
            follow_redirects=True,
            max_redirects=5,
        ) as client:
            resp = await client.get(f"https://api.github.com/repos/{repo_id}")
            resp.raise_for_status()
            data = resp.json()

        now = datetime.now(tz=UTC)
        created = datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
        pushed = datetime.fromisoformat(data["pushed_at"].replace("Z", "+00:00"))
        return RepoMetadataSnapshot(
            repo_id=repo_id,
            stars=int(data.get("stargazers_count", 0)),
            created_days_ago=max(0, (now - created).days),
            pushed_days_ago=max(0, (now - pushed).days),
            topics=[str(t) for t in data.get("topics", [])],
            description=str(data.get("description") or ""),
        )


class PartsMcpService:
    """Core service backing the 3 FastMCP tools."""

    def __init__(
        self,
        db: CatalogDB,
        fetcher: CodeFetcher,
        *,
        embedder: QueryEmbedder | None = None,
        metadata_fetcher: RepoMetadataFetcher | None = None,
        manual_analyzer: ManualAnalyzer | None = None,
    ) -> None:
        self.db = db
        self.fetcher = fetcher
        self.embedder = embedder
        self.metadata_fetcher = metadata_fetcher
        self.manual_analyzer = manual_analyzer
        self.search_engine = HybridSearchEngine(db=db)

    async def search_parts(
        self,
        query: str,
        component_type: str | None = None,
        taxonomy_l1: str | None = None,
        taxonomy_l2: str | None = None,
        language: str | None = None,
        sort_preference: SortPreference = "balanced",
        max_dep_weight: int = 5,
        only_mcp: bool = False,
        only_prompts: bool = False,
        min_stars: int = 0,
        include_archived: bool = False,
        include_sunset: bool = False,
        limit: int = 3,
    ) -> dict[str, Any]:
        """Search the parts catalog without mutating use_count."""
        query_vec = await self.embedder.embed(query) if self.embedder else None
        filters = SearchFilters(
            component_type=component_type,
            taxonomy_l1=taxonomy_l1,
            taxonomy_l2=taxonomy_l2,
            language=language,
            sort_preference=sort_preference,
            max_dep_weight=max_dep_weight,
            only_mcp=only_mcp,
            only_prompts=only_prompts,
            min_stars=min_stars,
            include_archived=include_archived,
            include_sunset=include_sunset,
            limit=limit,
        )
        matches = self.search_engine.search(query, query_vector=query_vec, filters=filters)
        return {"matches": [m.model_dump() for m in matches]}

    async def fetch_part_code(
        self,
        repo_id: str,
        file_paths: list[str] | None = None,
        mode: SliceMode = "smart",
    ) -> dict[str, Any]:
        """Lazily fetch core files via GitHub Raw/LRU cache and increment use_count."""
        part = self.db.get_part(repo_id)
        if part is None:
            raise ValueError(f"Repository not found in catalog: {repo_id!r}")
        if part.repo_health == "QUARANTINED":
            raise ValueError(
                f"Repository is quarantined due to security/hygiene risk "
                f"({part.health_reason or 'security_high'}): {repo_id!r}"
            )

        target_paths = file_paths or [
            *part.core_code_paths,
            *part.core_prompt_paths,
            *part.core_spec_paths,
        ]
        if not target_paths:
            target_paths = ["README.md"]

        fetched_files = []
        core_paths_drifted = False
        for path in target_paths:
            item = await self.fetcher.fetch_file(
                repo_id=repo_id,
                file_path=path,
                default_branch=part.default_branch,
                last_commit_sha=part.last_commit_sha,
                mode=mode,
            )
            if item.used_sha_fallback:
                core_paths_drifted = True
            fetched_files.append(item.model_dump())

        if core_paths_drifted:
            self.db.mark_core_paths_drifted(repo_id)

        self.db.increment_use_count(repo_id)
        latest_review = self.db.get_latest_review(repo_id)
        return {
            "repo_id": repo_id,
            "mode": mode,
            "repo_health": part.repo_health,
            "hygiene_flags": part.hygiene_flags,
            "core_paths_drifted": core_paths_drifted,
            "files": fetched_files,
            "my_review": latest_review.model_dump() if latest_review else None,
        }

    async def record_part_review(
        self,
        repo_id: str,
        satisfaction: int,
        adoption_status: AdoptionStatus = "ADOPTED",
        project_name: str = "",
        review_note: str = "",
        feedback_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record practical usage satisfaction, adoption status, and troubleshooting notes."""
        if self.db.get_part(repo_id) is None:
            raise ValueError(f"Repository not found in catalog: {repo_id!r}")
        review = PartReview(
            repo_id=repo_id,
            project_name=project_name,
            adoption_status=adoption_status,
            satisfaction=satisfaction,
            feedback_tags=list(feedback_tags or []),
            review_note=review_note,
        )
        review_id = self.db.add_part_review(review)
        return {"review_id": review_id, **review.model_dump()}

    async def add_manual_repo(
        self,
        url: str,
        analyze_now: bool = True,
    ) -> dict[str, Any]:
        """Run zero-token Why-Missed diagnosis and register/analyze a P0 repository."""
        repo_id = parse_github_repo_id(url)
        existing = self.db.get_part(repo_id)
        already_existed = existing is not None
        previous_status = existing.status if existing is not None else None

        meta: RepoMetadataSnapshot | None = None
        if (existing is None or existing.status != "SKIPPED") and self.metadata_fetcher:
            meta = await self.metadata_fetcher.fetch_metadata(repo_id)

        diagnosis = diagnose_why_missed(self.db, url, metadata=meta)

        if existing is not None and existing.status == "ANALYZED":
            return {
                "repo_id": repo_id,
                "status": existing.status,
                "already_existed": True,
                "previous_status": previous_status,
                "why_missed_diagnosis": diagnosis.model_dump(),
                "catalog_summary": {
                    "component_type": existing.component_type,
                    "taxonomy_l1": existing.taxonomy_l1,
                    "taxonomy_l2": existing.taxonomy_l2,
                    "total_score": existing.scores.total_score,
                    "core_code_paths": existing.core_code_paths,
                    "core_prompt_paths": existing.core_prompt_paths,
                    "core_spec_paths": existing.core_spec_paths,
                },
            }

        if analyze_now and self.manual_analyzer is not None:
            analyzed = await self.manual_analyzer.analyze(repo_id, f"https://github.com/{repo_id}")
            return {
                "repo_id": repo_id,
                "status": analyzed.status,
                "already_existed": already_existed,
                "previous_status": previous_status,
                "why_missed_diagnosis": diagnosis.model_dump(),
                "catalog_summary": {
                    "component_type": analyzed.component_type,
                    "taxonomy_l1": analyzed.taxonomy_l1,
                    "taxonomy_l2": analyzed.taxonomy_l2,
                    "total_score": analyzed.scores.total_score,
                    "core_code_paths": analyzed.core_code_paths,
                    "core_prompt_paths": analyzed.core_prompt_paths,
                    "core_spec_paths": analyzed.core_spec_paths,
                },
            }

        pending = PartRecord(
            repo_id=repo_id,
            url=f"https://github.com/{repo_id}",
            source_track="manual",
            priority="P0",
            status="PENDING",
        )
        self.db.upsert_part(pending)
        return {
            "repo_id": repo_id,
            "status": "PENDING",
            "already_existed": already_existed,
            "previous_status": previous_status,
            "why_missed_diagnosis": diagnosis.model_dump(),
            "catalog_summary": None,
        }


def create_mcp_server(service: PartsMcpService | None = None) -> FastMCP:
    """Build and configure the FastMCP server with the 3 catalog tools."""
    if service is None:
        settings = get_settings()
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        cache = LocalLruCache(
            cache_dir=settings.cache_dir,
            max_bytes=settings.cache_max_mb * 1024 * 1024,
        )
        fetcher = CodeFetcher(cache=cache, github_token=settings.github_token)
        embedder = None
        manual_analyzer = None
        if settings.gemini_api_key:
            from git_my_parts.pipeline import RepoPipeline

            pipeline = RepoPipeline(
                db=db,
                gemini_api_key=settings.gemini_api_key,
                github_token=settings.github_token,
            )
            embedder = pipeline.embedder
            manual_analyzer = pipeline

        service = PartsMcpService(
            db=db,
            fetcher=fetcher,
            embedder=embedder,
            metadata_fetcher=GitHubApiMetadataFetcher(github_token=settings.github_token),
            manual_analyzer=manual_analyzer,
        )

    mcp = FastMCP("git-my-parts-mcp")

    @mcp.tool
    async def search_parts(
        query: str,
        component_type: str | None = None,
        taxonomy_l1: str | None = None,
        taxonomy_l2: str | None = None,
        language: str | None = None,
        sort_preference: SortPreference = "balanced",
        max_dep_weight: int = 5,
        only_mcp: bool = False,
        only_prompts: bool = False,
        min_stars: int = 0,
        include_archived: bool = False,
        include_sunset: bool = False,
        limit: int = 3,
    ) -> dict[str, Any]:
        """Search reusable code, MCP server, prompt, and spec-workflow parts."""
        return await service.search_parts(
            query=query,
            component_type=component_type,
            taxonomy_l1=taxonomy_l1,
            taxonomy_l2=taxonomy_l2,
            language=language,
            sort_preference=sort_preference,
            max_dep_weight=max_dep_weight,
            only_mcp=only_mcp,
            only_prompts=only_prompts,
            min_stars=min_stars,
            include_archived=include_archived,
            include_sunset=include_sunset,
            limit=limit,
        )

    @mcp.tool
    async def fetch_part_code(
        repo_id: str,
        file_paths: list[str] | None = None,
        mode: SliceMode = "smart",
    ) -> dict[str, Any]:
        """Lazily fetch core part files from GitHub Raw with smart context slicing."""
        return await service.fetch_part_code(
            repo_id=repo_id,
            file_paths=file_paths,
            mode=mode,
        )

    @mcp.tool
    async def add_manual_repo(
        url: str,
        analyze_now: bool = True,
    ) -> dict[str, Any]:
        """Diagnose why a GitHub repo was missed and queue/analyze it with P0 priority."""
        return await service.add_manual_repo(url=url, analyze_now=analyze_now)

    @mcp.tool
    async def record_part_review(
        repo_id: str,
        satisfaction: int,
        adoption_status: AdoptionStatus = "ADOPTED",
        project_name: str = "",
        review_note: str = "",
        feedback_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record real-world usage review, satisfaction (1-5), and troubleshooting notes."""
        return await service.record_part_review(
            repo_id=repo_id,
            satisfaction=satisfaction,
            adoption_status=adoption_status,
            project_name=project_name,
            review_note=review_note,
            feedback_tags=feedback_tags,
        )

    return mcp


def main() -> None:
    """Run personal MCP server over stdio transport."""
    create_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
