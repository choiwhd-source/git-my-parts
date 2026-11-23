from pathlib import Path

import httpx
import pytest

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache, validate_relative_path


@pytest.mark.parametrize(
    "bad_path",
    [
        "../secret.txt",
        "src/../../etc/passwd",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "a\x00b.py",
        "",
    ],
)
def test_validate_relative_path_blocks_traversal(bad_path: str) -> None:
    with pytest.raises(ValueError):
        validate_relative_path(bad_path)


async def test_code_fetcher_sha_fallback_and_lru_cache(tmp_path: Path) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "/main/src/moved.py" in url:
            return httpx.Response(404, text="Not Found")
        if "/deadbeef/src/moved.py" in url:
            return httpx.Response(200, text="def ok() -> int:\n    return 1\n")
        if "/main/docs/a.md" in url:
            return httpx.Response(200, text="A" * 80)
        if "/main/docs/b.md" in url:
            return httpx.Response(200, text="B" * 80)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    cache = LocalLruCache(cache_dir=tmp_path / "cache", max_bytes=120)
    fetcher = CodeFetcher(cache=cache, transport=transport)

    # 1. HEAD 404 -> SHA fallback 200
    first = await fetcher.fetch_file(
        repo_id="owner/repo",
        file_path="src/moved.py",
        default_branch="main",
        last_commit_sha="deadbeef",
        mode="smart",
    )
    assert first.from_cache is False
    assert first.resolved_ref == "deadbeef"
    assert "def ok()" in first.content

    # 2. Second request hits local LRU cache with zero network calls
    before_calls = len(requested_urls)
    second = await fetcher.fetch_file(
        repo_id="owner/repo",
        file_path="src/moved.py",
        default_branch="main",
        last_commit_sha="deadbeef",
        mode="smart",
    )
    assert second.from_cache is True
    assert len(requested_urls) == before_calls

    # 3. LRU eviction keeps total cache bytes <= max_bytes (120)
    await fetcher.fetch_file("owner/repo", "docs/a.md", "main", "deadbeef")
    await fetcher.fetch_file("owner/repo", "docs/b.md", "main", "deadbeef")
    assert cache.total_bytes() <= 120
