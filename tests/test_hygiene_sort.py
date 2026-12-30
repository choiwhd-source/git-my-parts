"""Tests for column sorting on the /hygiene triage console."""

from pathlib import Path

from fastapi.testclient import TestClient

from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app


def _seed(
    db: CatalogDB, repo_id: str, stars: int, refreshed: str | None, analyzed: str | None
) -> None:
    db.upsert_part(
        PartRecord(
            repo_id=repo_id,
            url=f"https://github.com/{repo_id}",
            status="ANALYZED",
            component_type="Code_Tool",
            static_metrics=StaticMetrics(stars=stars, forks=0, main_language="Python"),
            scores=RubricScores(total_score=4.0, confidence=0.9),
            repo_health="STALE",
            metadata_refreshed_at=refreshed,
            ai_analyzed_at=analyzed,
        )
    )


def _make_db(tmp_path: Path) -> CatalogDB:
    db = CatalogDB(tmp_path / "sort.db")
    db.initialize()
    # Mixed timestamp formats on the same day: plain string order would be wrong for "analyzed".
    _seed(db, "a/b-mid", 20, "2026-02-01T00:00:00+00:00", "2026-03-01T01:00:00+00:00")
    _seed(db, "a/A-low", 10, None, "2026-03-01 23:00:00")
    _seed(db, "a/c-top", 30, "2026-01-01T00:00:00+00:00", None)
    return db


def test_list_hygiene_parts_sort_orders(tmp_path: Path) -> None:
    db = _make_db(tmp_path)

    def ids(sort: str, limit: int = 100) -> list[str]:
        return [p.repo_id[2] for p in db.list_hygiene_parts("stale", limit=limit, sort=sort)]

    assert ids("name") == ["A", "b", "c"]
    assert ids("name_desc") == ["c", "b", "A"]
    assert ids("stars") == ["c", "b", "A"]
    assert ids("stars_asc") == ["A", "b", "c"]
    assert ids("refreshed") == ["A", "c", "b"]
    assert ids("refreshed_desc") == ["b", "c", "A"]
    assert ids("analyzed") == ["c", "b", "A"]
    assert ids("analyzed_desc") == ["A", "b", "c"]
    # Sorting happens before the row cap.
    assert ids("stars", limit=1) == ["c"]
    # Unknown values keep the default order.
    assert ids("bogus; DROP TABLE parts_catalog") == ids("")


def test_web_hygiene_sort_links_and_bulk_keeps_sort(tmp_path: Path) -> None:
    client = TestClient(create_web_app(db=_make_db(tmp_path)))

    page = client.get("/hygiene?bucket=stale&sort=stars").text
    assert page.index("a/c-top") < page.index("a/b-mid") < page.index("a/A-low")
    assert 'href="/hygiene?bucket=stale&amp;sort=stars_asc"' in page
    assert 'href="/hygiene?bucket=stale&amp;sort=refreshed"' in page
    assert 'name="sort" value="stars"' in page

    assert 'name="sort" value=""' in client.get("/hygiene?sort=nope").text

    for sent, suffix in (("stars", "&sort=stars"), ("nope", ""), ("", "")):
        resp = client.post(
            "/hygiene/bulk",
            data={"action": "keep", "bucket": "stale", "sort": sent},
            follow_redirects=False,
        )
        assert resp.headers["location"] == f"/hygiene?bucket=stale&notice=bulk_done{suffix}"
