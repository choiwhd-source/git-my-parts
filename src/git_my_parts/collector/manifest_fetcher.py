"""Fetch the root dependency manifest and, for empty workspace roots, a few member manifests."""

import logging
from collections.abc import Sequence

import httpx

from git_my_parts.collector.preprocessor import (
    MANIFEST_FILENAMES,
    root_manifest_is_empty,
    select_extra_manifest_paths,
)

logger = logging.getLogger(__name__)

RAW_BASE_URL = "https://raw.githubusercontent.com"


class FetchedManifests:
    """Root manifest plus workspace member manifests as (path, content) pairs."""

    def __init__(
        self,
        root_name: str | None,
        root_content: str | None,
        extras: list[tuple[str, str]],
    ) -> None:
        self.root_name = root_name
        self.root_content = root_content
        self.extras = extras


async def fetch_manifests(
    client: httpx.AsyncClient,
    repo_id: str,
    branch: str,
    tree_paths: Sequence[str],
) -> FetchedManifests:
    """Fetch the first root manifest; add up to 3 member manifests only if the root is empty."""
    path_set = set(tree_paths)
    root_name: str | None = None
    root_content: str | None = None
    for cand in MANIFEST_FILENAMES:
        if cand in path_set:
            resp = await client.get(f"{RAW_BASE_URL}/{repo_id}/{branch}/{cand}")
            if resp.status_code == 200:
                root_name, root_content = cand, resp.text
                break

    extras: list[tuple[str, str]] = []
    if root_manifest_is_empty(root_name, root_content):
        for path in select_extra_manifest_paths(tree_paths):
            try:
                resp = await client.get(f"{RAW_BASE_URL}/{repo_id}/{branch}/{path}")
            except httpx.HTTPError as exc:
                logger.warning("extra manifest failed repo=%s path=%s: %s", repo_id, path, exc)
                continue
            if resp.status_code == 200:
                extras.append((path.rsplit("/", 1)[-1], resp.text))
    return FetchedManifests(root_name, root_content, extras)
