from pathlib import Path

import httpx
import pytest

from git_my_parts.collector.diagnostics import RepoMetadataSnapshot
from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService, create_mcp_server
from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import vector_to_blob


def _seed_part(db: CatalogDB) -> None:
    db.upsert_part(
        PartRecord(
            repo_id="owner/pdf-mcp",
            url="https://github.com/owner/pdf-mcp",
            default_branch="main",
            last_commit_sha="sha123",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=900, main_language="Python", dependency_weight=1),
            is_valuable_prob=0.92,
            has_mcp_support=True,
            has_reusable_prompts=True,
            component_type="MCP_Server",
            taxonomy_l1="Data_RAG_Utility",
            taxonomy_l2="data_rag_utility.doc_pdf_parsing",
            scores=RubricScores(
                quality=4.6,
                performance=4.4,
                trend=4.5,
                compatibility=4.8,
                maintenance=4.7,
                lightness=5.0,
                future_value=4.5,
                total_score=4.64,
                confidence=0.92,
            ),
            core_code_paths=["src/server.py"],
            core_prompt_paths=["prompts/sys.md"],
            core_spec_paths=[],
            one_line_pitch="FastMCP PDF 표 추출 서버",
            problem_solved="PDF 표를 마크다운으로 변환",
            key_features=["PDF", "FastMCP", "markdown"],
            embedding_blob=vector_to_blob([1.0, 0.0, 0.0]),
        )
    )


async def test_mcp_service_search_fetch_and_manual_repo(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "mcp.db")
    db.initialize()
    _seed_part(db)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/src/server.py"):
            return httpx.Response(200, text="def serve() -> None:\n    pass\n")
        if url.endswith("/prompts/sys.md"):
            return httpx.Response(200, text="# System Prompt\nExtract tables cleanly.\n")
        return httpx.Response(404)

    fetcher = CodeFetcher(
        cache=LocalLruCache(tmp_path / "cache"),
        transport=httpx.MockTransport(handler),
    )

    class _StubEmbedder:
        async def embed(self, text: str) -> list[float] | None:
            return [1.0, 0.0, 0.0]

    class _StubMetaFetcher:
        async def fetch_metadata(self, repo_id: str) -> RepoMetadataSnapshot:
            return RepoMetadataSnapshot(
                repo_id=repo_id,
                stars=2500,
                created_days_ago=14,
                pushed_days_ago=1,
                topics=["a2a", "context-engineering"],
                description="Context blueprint",
            )

    class _StubAnalyzer:
        async def analyze(self, repo_id: str, url: str) -> PartRecord:
            part = PartRecord(
                repo_id=repo_id,
                url=url,
                source_track="manual",
                priority="P0",
                status="ANALYZED",
                component_type="Planning_Spec_Workflow",
                taxonomy_l1="AI_Coding_Dev",
                taxonomy_l2="ai_coding_dev.planning_spec_sdd",
                scores=RubricScores(
                    quality=4.5, performance=4.3, trend=4.4, compatibility=4.7,
                    maintenance=4.5, lightness=5.0, future_value=4.6,
                    total_score=4.57, confidence=0.90,
                ),
                core_spec_paths=["specs/CONTEXT_BLUEPRINT.md"],
            )
            db.upsert_part(part)
            return part

    service = PartsMcpService(
        db=db,
        fetcher=fetcher,
        embedder=_StubEmbedder(),
        metadata_fetcher=_StubMetaFetcher(),
        manual_analyzer=_StubAnalyzer(),
    )

    # 1. search_parts must NOT increment use_count
    search_res = await service.search_parts(query="PDF FastMCP", only_mcp=True)
    assert len(search_res["matches"]) == 1
    assert search_res["matches"][0]["repo_id"] == "owner/pdf-mcp"
    assert db.get_part("owner/pdf-mcp").use_count == 0  # type: ignore[union-attr]

    # 2. fetch_part_code auto-selects core paths and increments use_count
    fetch_res = await service.fetch_part_code(repo_id="owner/pdf-mcp", mode="smart")
    assert len(fetch_res["files"]) == 2
    assert db.get_part("owner/pdf-mcp").use_count == 1  # type: ignore[union-attr]

    with pytest.raises(ValueError):
        await service.fetch_part_code(repo_id="owner/missing")

    # 3. add_manual_repo runs Why Missed? + P0 immediate analysis
    add_res = await service.add_manual_repo(
        url="https://github.com/owner/viral-repo",
        analyze_now=True,
    )
    assert add_res["repo_id"] == "owner/viral-repo"
    assert add_res["status"] == "ANALYZED"
    assert add_res["why_missed_diagnosis"]["miss_category"] == "KEYWORD_BLIND_SPOT"
    assert add_res["why_missed_diagnosis"]["logged_to_missed_viral_logs"] is True
    assert add_res["catalog_summary"]["taxonomy_l2"] == "ai_coding_dev.planning_spec_sdd"


async def test_create_mcp_server_registers_three_tools(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "srv.db")
    db.initialize()
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    mcp = create_mcp_server(service=service)
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert {"search_parts", "fetch_part_code", "add_manual_repo"}.issubset(tool_names)
