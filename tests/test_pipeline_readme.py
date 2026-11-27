"""Tests for RepoPipeline GitHub README API-first fetching with Raw fallback."""

from pathlib import Path

import httpx
import pytest

from git_my_parts.pipeline import RepoPipeline
from git_my_parts.storage.db import CatalogDB


@pytest.mark.asyncio
async def test_fetch_github_bundle_prefers_readme_api_and_falls_back_to_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = CatalogDB(tmp_path / "pipe.db")
    db.initialize()
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    requested_urls: list[str] = []

    def handler_api_ok(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        url = str(request.url)
        if url.endswith("/repos/ocornut/imgui"):
            return httpx.Response(200, json={"default_branch": "master", "stargazers_count": 60000})
        if "/git/trees/" in url:
            return httpx.Response(200, json={"sha": "abc123", "tree": []})
        if url.endswith("/repos/ocornut/imgui/readme"):
            assert request.headers.get("accept") == "application/vnd.github.raw+json"
            return httpx.Response(200, text="# Dear ImGui\nFound via /readme API in docs/README.md")
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def mock_client_factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler_api_ok)  # type: ignore[index]
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", mock_client_factory)
    bundle = await pipeline._fetch_github_bundle("ocornut/imgui")
    assert "Found via /readme API" in bundle["readme_text"]
    assert not any("raw.githubusercontent.com" in u for u in requested_urls)

    # Case 2: /readme API returns 404 -> falls back to raw docs/README.md
    requested_urls.clear()

    def handler_raw_fallback(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        url = str(request.url)
        if url.endswith("/repos/o/docs-readme"):
            return httpx.Response(200, json={"default_branch": "main"})
        if "/git/trees/" in url:
            return httpx.Response(200, json={"sha": "def456", "tree": []})
        if url.endswith("/repos/o/docs-readme/readme"):
            return httpx.Response(404)
        if url.endswith("/main/docs/README.md"):
            return httpx.Response(200, text="# Fallback Docs README")
        return httpx.Response(404)

    def mock_client_factory_2(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler_raw_fallback)  # type: ignore[index]
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", mock_client_factory_2)
    bundle2 = await pipeline._fetch_github_bundle("o/docs-readme")
    assert bundle2["readme_text"] == "# Fallback Docs README"
    assert any(u.endswith("/main/docs/README.md") for u in requested_urls)


@pytest.mark.asyncio
async def test_fetch_github_bundle_raises_rate_limit_error_on_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from git_my_parts.collector.trending import GitHubRateLimitError

    db = CatalogDB(tmp_path / "pipe_rl.db")
    db.initialize()
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    def handler_403(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0"},
            json={"message": "API rate limit exceeded"},
        )

    real_async_client = httpx.AsyncClient

    def mock_client_factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler_403)  # type: ignore[index]
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", mock_client_factory)
    with pytest.raises(GitHubRateLimitError):
        await pipeline._fetch_github_bundle("NousResearch/hermes-agent")


@pytest.mark.asyncio
async def test_fetch_github_bundle_fetches_primary_skill_md_from_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = CatalogDB(tmp_path / "pipe_skill.db")
    db.initialize()
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    def handler_skill(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/repos/o/skill-repo"):
            return httpx.Response(200, json={"default_branch": "main", "stargazers_count": 1500})
        if "/git/trees/" in url:
            return httpx.Response(
                200,
                json={
                    "sha": "sha1",
                    "tree": [{"type": "blob", "path": "skills/demo/SKILL.md", "size": 120}],
                },
            )
        if url.endswith("/repos/o/skill-repo/readme"):
            return httpx.Response(200, text="# Skill Repo\nREADME content")
        if url.endswith("/main/skills/demo/SKILL.md"):
            return httpx.Response(200, text="---\nname: demo\ndescription: demo skill\n---\n")
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def mock_client_factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler_skill)  # type: ignore[index]
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", mock_client_factory)
    bundle = await pipeline._fetch_github_bundle("o/skill-repo")
    assert "name: demo" in bundle["skill_md_text"]


@pytest.mark.asyncio
async def test_resummarize_refreshes_stale_skill_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from git_my_parts.models import PartRecord
    from git_my_parts.scorer.summarizer import PartSummary

    db = CatalogDB(tmp_path / "pipe_resum.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/emoji",
            url="https://github.com/o/emoji",
            status="ANALYZED",
            skill_audit={
                "is_skill_repo": True,
                "has_high_risk_security": True,
                "security_warnings": ["Hidden Unicode / BiDi control characters detected"],
                "quality_score": 75,
            },
        )
    )
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    async def fake_bundle(repo_id: str) -> dict:
        from git_my_parts.collector.preprocessor import TreeEntry

        return {
            "meta": {"description": "d", "topics": []},
            "branch": "main",
            "commit_sha": "sha",
            "entries": [TreeEntry(path="SKILL.md", size=10)],
            "readme_text": "[❤️\u200d🩹 A] [🏋️\u200d♂️ B]",
            "manifest_name": None,
            "manifest_content": None,
            "skill_md_text": "---\nname: demo\ndescription: demo skill\n---\n",
        }

    async def fake_generate(**_: object) -> PartSummary:
        return PartSummary(one_line_pitch="p", problem_solved="s", key_features=["k"])

    async def fake_embed(_: str) -> None:
        return None

    monkeypatch.setattr(pipeline, "_fetch_github_bundle", fake_bundle)
    monkeypatch.setattr(pipeline.summarizer, "generate", fake_generate)
    monkeypatch.setattr(pipeline.embedder, "embed", fake_embed)

    updated = await pipeline.resummarize("o/emoji")
    assert updated.skill_audit is not None
    assert updated.skill_audit["has_high_risk_security"] is False
    assert updated.skill_audit["security_warnings"] == []
    assert updated.skill_audit["quality_score"] == 100
