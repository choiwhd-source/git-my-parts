"""Tests for hygiene labels, unique triage counts, and stale flag clearing."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from git_my_parts.models import PartRecord
from git_my_parts.scorer.hygiene_worker import run_hygiene_pass
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app, hygiene_badge


def _db(tmp_path: Path, *parts: PartRecord) -> CatalogDB:
    db = CatalogDB(tmp_path / "labels.db")
    db.initialize()
    for part in parts:
        db.upsert_part(part)
    return db


def _part(repo_id: str, **fields: object) -> PartRecord:
    return PartRecord(
        repo_id=repo_id,
        url=f"https://github.com/{repo_id}",
        status="ANALYZED",
        **fields,  # type: ignore[arg-type]
    )


def test_all_count_is_unique_and_excludes_sunset(tmp_path: Path) -> None:
    db = _db(
        tmp_path,
        _part("a/both", repo_health="PROBATION", needs_reanalysis=True),
        _part("a/gone", repo_health="SUNSET", needs_reanalysis=True,
              hygiene_flags=["ZOMBIE_HYPE"]),
    )
    assert db.get_hygiene_counts()["all"] == 1
    assert [p.repo_id for p in db.list_hygiene_parts("all")] == ["a/both"]


def test_pages_show_korean_badges_and_keep_unknown_codes(tmp_path: Path) -> None:
    db = _db(tmp_path, _part("a/x", repo_health="PROBATION", hygiene_flags=["NEW_CODE"]))
    client = TestClient(create_web_app(db=db))
    for url in ("/hygiene", "/parts/a/x"):
        text = client.get(url).text
        assert 'title="PROBATION: ' in text
        assert ">NEW_CODE</span>" in text
    assert "&lt;b&gt;" in hygiene_badge("<b>")


@pytest.mark.asyncio
@pytest.mark.parametrize(("readme", "kept"), [("clean readme", False), ("", True)])
async def test_hidden_unicode_flag_clears_only_after_readme_rescan(
    tmp_path: Path, readme: str, kept: bool
) -> None:
    db = _db(tmp_path, _part("a/u", hygiene_flags=["README_HIDDEN_UNICODE"]))

    async def fetcher(repo_id: str, etag: str) -> dict[str, object]:
        return {"status": 200, "meta": {}, "tree_paths": [], "readme_text": readme}

    await run_hygiene_pass(db, backfill=True, limit=0, fetcher=fetcher)
    part = db.get_part("a/u")
    assert part is not None
    assert ("README_HIDDEN_UNICODE" in part.hygiene_flags) is kept
