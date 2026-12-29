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


@pytest.mark.asyncio
async def test_analyze_propagates_summary_provisional_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from git_my_parts.collector.preprocessor import TreeEntry
    from git_my_parts.models import RubricScores
    from git_my_parts.scorer.fallback_chain import FallbackOutcome
    from git_my_parts.scorer.summarizer import PartSummary

    db = CatalogDB(tmp_path / "pipe_sum_prov.db")
    db.initialize()
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    async def fake_bundle(repo_id: str) -> dict:
        return {
            "meta": {
                "stargazers_count": 5000,
                "forks_count": 200,
                "language": "Python",
                "topics": ["mcp"],
                "pushed_at": "2026-12-01T00:00:00Z",
                "created_at": "2025-01-01T00:00:00Z",
            },
            "branch": "main",
            "commit_sha": "sha1",
            "entries": [TreeEntry(path="README.md", size=100), TreeEntry(path="main.py", size=100)],
            "readme_text": "Demo repo README body.",
            "manifest_name": None,
            "manifest_content": None,
            "skill_md_text": "",
        }

    async def fake_route(*_: object, **__: object) -> FallbackOutcome:
        return FallbackOutcome(
            status="ANALYZED",
            is_valuable_prob=0.95,
            is_standalone_component=True,
            component_type="Code_Tool",
            taxonomy_l1="ai_coding_dev",
            taxonomy_l2="ai_coding_dev.codebase_analysis",
            scores=RubricScores(
                quality=4.0, performance=4.0, trend=4.0, compatibility=4.0,
                maintenance=4.0, lightness=4.0, future_value=4.0,
                total_score=4.0, confidence=0.9,
            ),
            analyzed_by="gemini-decision-1",
            is_provisional=False,
        )

    async def fake_generate(**_: object) -> PartSummary:
        return PartSummary(
            one_line_pitch="English fallback description",
            problem_solved="English fallback body",
            key_features=["mcp"],
            is_provisional=True,
        )

    async def fake_embed(_: str) -> None:
        return None

    monkeypatch.setattr(pipeline, "_fetch_github_bundle", fake_bundle)
    monkeypatch.setattr(pipeline.router, "evaluate", fake_route)
    monkeypatch.setattr(pipeline.summarizer, "generate", fake_generate)
    monkeypatch.setattr(pipeline.embedder, "embed", fake_embed)

    saved = await pipeline.analyze("o/sum-prov", "https://github.com/o/sum-prov")
    assert saved.status == "ANALYZED"
    assert saved.analyzed_by == "gemini-decision-1"
    assert saved.is_provisional is True


@pytest.mark.asyncio
async def test_resummarize_preserves_existing_on_fallback_and_clears_provisional_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from git_my_parts.collector.preprocessor import TreeEntry
    from git_my_parts.models import PartRecord
    from git_my_parts.scorer.summarizer import PartSummary

    db = CatalogDB(tmp_path / "pipe_resum_guard.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/dec1",
            url="https://github.com/o/dec1",
            status="ANALYZED",
            analyzed_by="gemini-decision-1",
            is_provisional=True,
            one_line_pitch="기존 한국어 요약",
            problem_solved="기존 문제 해결",
            key_features=["기존키워드"],
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/lite",
            url="https://github.com/o/lite",
            status="ANALYZED",
            analyzed_by="gemini-3.5-flash-lite",
            is_provisional=True,
            one_line_pitch="Old fallback",
            problem_solved="Old body",
            key_features=["old"],
        )
    )
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    async def fake_bundle(repo_id: str) -> dict:
        return {
            "meta": {"description": "d", "topics": []},
            "branch": "main",
            "commit_sha": "sha",
            "entries": [TreeEntry(path="README.md", size=10)],
            "readme_text": "hello",
            "manifest_name": None,
            "manifest_content": None,
            "skill_md_text": "",
        }

    state = {"provisional": True}

    async def fake_generate(**_: object) -> PartSummary:
        if state["provisional"]:
            return PartSummary(
                one_line_pitch="English fallback",
                problem_solved="English body",
                key_features=["fb"],
                is_provisional=True,
            )
        return PartSummary(
            one_line_pitch="새 한국어 요약",
            problem_solved="[언제 쓰나] 새 본문",
            key_features=["새키워드"],
            is_provisional=False,
        )

    async def fake_embed(_: str) -> list[float]:
        return [0.1, 0.2, 0.3]

    monkeypatch.setattr(pipeline, "_fetch_github_bundle", fake_bundle)
    monkeypatch.setattr(pipeline.summarizer, "generate", fake_generate)
    monkeypatch.setattr(pipeline.embedder, "embed", fake_embed)

    # 1) Fallback during resummarize preserves existing summary instead of degrading it
    preserved = await pipeline.resummarize("o/dec1")
    assert preserved.one_line_pitch == "기존 한국어 요약"
    assert preserved.problem_solved == "기존 문제 해결"
    assert preserved.is_provisional is True

    # 2) Successful resummarize on gemini-decision-1 clears is_provisional
    state["provisional"] = False
    healed_dec1 = await pipeline.resummarize("o/dec1")
    assert healed_dec1.one_line_pitch == "새 한국어 요약"
    assert healed_dec1.is_provisional is False

    # 3) Successful resummarize on flash-lite keeps is_provisional=True for full Decision 1 heal
    healed_lite = await pipeline.resummarize("o/lite")
    assert healed_lite.one_line_pitch == "새 한국어 요약"
    assert healed_lite.is_provisional is True


@pytest.mark.asyncio
async def test_fetch_github_bundle_follows_301_redirect_and_uses_canonical_repo_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = CatalogDB(tmp_path / "pipe.db")
    db.initialize()
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.endswith("/repos/gumyr/build123d"):
            return httpx.Response(
                301,
                headers={"Location": "https://api.github.com/repositories/510925389"},
            )
        if url.endswith("/repositories/510925389"):
            return httpx.Response(
                200,
                json={
                    "full_name": "build123d/build123d",
                    "default_branch": "main",
                    "stargazers_count": 4361,
                },
            )
        if url.endswith("/repos/build123d/build123d/git/trees/main?recursive=1"):
            return httpx.Response(
                200,
                json={
                    "sha": "deadbeef",
                    "tree": [{"path": "README.md", "type": "blob", "size": 12}],
                },
            )
        if url.endswith("/repos/build123d/build123d/readme"):
            return httpx.Response(200, text="# build123d\nCAD library")
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def mock_client_factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)  # type: ignore[index]
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", mock_client_factory)
    bundle = await pipeline._fetch_github_bundle("gumyr/build123d")
    assert bundle["meta"]["full_name"] == "build123d/build123d"
    assert bundle["commit_sha"] == "deadbeef"
    assert "CAD library" in bundle["readme_text"]
    assert any("/repos/build123d/build123d/git/trees/main" in u for u in requested_urls)
    assert any("/repos/build123d/build123d/readme" in u for u in requested_urls)


@pytest.mark.asyncio
async def test_fetch_github_bundle_raises_on_too_many_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = CatalogDB(tmp_path / "pipe.db")
    db.initialize()
    pipeline = RepoPipeline(db=db, gemini_api_key="dummy-key")

    def loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": str(request.url)})

    real_async_client = httpx.AsyncClient

    def mock_client_factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(loop_handler)  # type: ignore[index]
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", mock_client_factory)
    with pytest.raises(httpx.TooManyRedirects):
        await pipeline._fetch_github_bundle("loop/repo")
