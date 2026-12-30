"""GitHub Raw lazy file fetcher with commit SHA fallback and local LRU disk cache."""

import os
import time
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict

from git_my_parts.extractor.slicer import SliceMode, slice_content

DEFAULT_TIMEOUT_SECONDS = 10.0


class FetchedFile(BaseModel):
    """Result of fetching and slicing a single repository file."""

    model_config = ConfigDict(frozen=True)

    repo_id: str
    file_path: str
    resolved_ref: str
    from_cache: bool
    was_sliced: bool
    content: str
    used_sha_fallback: bool = False


def validate_relative_path(raw_path: str) -> str:
    """Validate and normalize a repository-relative path, blocking traversal attacks."""
    if not raw_path or "\x00" in raw_path:
        raise ValueError(f"Invalid empty or null-byte path: {raw_path!r}")
    normalized = raw_path.replace("\\", "/").strip()
    if normalized.startswith("/") or ":" in normalized:
        raise ValueError(f"Absolute or drive-qualified path is forbidden: {raw_path!r}")
    parts = [p for p in normalized.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        raise ValueError(f"Path traversal segment is forbidden: {raw_path!r}")
    return "/".join(parts)


class LocalLruCache:
    """Bounded disk cache evicting least-recently-used files when exceeding max_bytes."""

    def __init__(self, cache_dir: Path | str, max_bytes: int = 200 * 1024 * 1024) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_bytes = max_bytes

    def _entry_path(self, repo_id: str, ref: str, file_path: str) -> Path:
        safe_repo = validate_relative_path(repo_id).replace("/", "__")
        safe_ref = validate_relative_path(ref).replace("/", "__")
        safe_rel = validate_relative_path(file_path)
        root = self.cache_dir.resolve()
        target = (root / safe_repo / safe_ref / safe_rel).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Resolved cache path escapes root: {target}")
        return target

    def get(self, repo_id: str, ref: str, file_path: str) -> str | None:
        """Return cached file text and touch mtime if present."""
        target = self._entry_path(repo_id, ref, file_path)
        if not target.is_file():
            return None
        now = time.time()
        os.utime(target, (now, now))
        return target.read_text(encoding="utf-8", errors="replace")

    def put(self, repo_id: str, ref: str, file_path: str, content: str) -> None:
        """Write file to cache and evict oldest entries if cache exceeds max_bytes."""
        target = self._entry_path(repo_id, ref, file_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._evict_if_needed()

    def total_bytes(self) -> int:
        """Return total size in bytes of all cached files."""
        if not self.cache_dir.exists():
            return 0
        return sum(p.stat().st_size for p in self.cache_dir.rglob("*") if p.is_file())

    def _evict_if_needed(self) -> None:
        if not self.cache_dir.exists():
            return
        files = [p for p in self.cache_dir.rglob("*") if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total <= self.max_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for path in files:
            if total <= self.max_bytes:
                break
            size = path.stat().st_size
            path.unlink(missing_ok=True)
            total -= size


class CodeFetcher:
    """Async GitHub Raw extractor with commit SHA fallback and LRU caching."""

    def __init__(
        self,
        cache: LocalLruCache,
        *,
        github_token: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cache = cache
        self.github_token = github_token
        self.timeout_seconds = timeout_seconds
        self.transport = transport

    async def fetch_file(
        self,
        repo_id: str,
        file_path: str,
        default_branch: str = "main",
        last_commit_sha: str = "",
        mode: SliceMode = "smart",
    ) -> FetchedFile:
        """Fetch raw file from cache or GitHub Raw (with SHA fallback) and slice it."""
        safe_path = validate_relative_path(file_path)
        cache_ref = last_commit_sha or default_branch

        cached = self.cache.get(repo_id, cache_ref, safe_path)
        if cached is not None:
            sliced = slice_content(safe_path, cached, mode=mode)
            return FetchedFile(
                repo_id=repo_id,
                file_path=safe_path,
                resolved_ref=cache_ref,
                from_cache=True,
                was_sliced=sliced.was_sliced,
                content=sliced.content,
            )

        headers = {"User-Agent": "git-my-parts-extractor"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        raw_text: str | None = None
        resolved_ref = default_branch
        used_sha_fallback = False

        async with httpx.AsyncClient(
            timeout=self.timeout_seconds,
            headers=headers,
            transport=self.transport,
            follow_redirects=True,
            max_redirects=5,
        ) as client:
            primary_url = f"https://raw.githubusercontent.com/{repo_id}/{default_branch}/{safe_path}"
            resp = await client.get(primary_url)
            if resp.status_code == 200:
                raw_text = resp.text
            elif resp.status_code == 404 and last_commit_sha:
                fallback_url = (
                    f"https://raw.githubusercontent.com/{repo_id}/{last_commit_sha}/{safe_path}"
                )
                fb_resp = await client.get(fallback_url)
                if fb_resp.status_code == 200:
                    raw_text = fb_resp.text
                    resolved_ref = last_commit_sha
                    used_sha_fallback = True
                else:
                    fb_resp.raise_for_status()
            else:
                resp.raise_for_status()

        assert raw_text is not None
        self.cache.put(repo_id, cache_ref, safe_path, raw_text)
        sliced = slice_content(safe_path, raw_text, mode=mode)
        return FetchedFile(
            repo_id=repo_id,
            file_path=safe_path,
            resolved_ref=resolved_ref,
            from_cache=False,
            was_sliced=sliced.was_sliced,
            content=sliced.content,
            used_sha_fallback=used_sha_fallback,
        )
