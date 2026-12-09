from pathlib import Path

from fastapi.testclient import TestClient

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app


def _part(repo_id: str) -> PartRecord:
    return PartRecord(
        repo_id=repo_id,
        url=f"https://github.com/{repo_id}",
        source_track="trend",
        priority="P1",
        status="ANALYZED",
        static_metrics=StaticMetrics(stars=100, main_language="Python", dependency_weight=1),
        is_valuable_prob=0.9,
        component_type="Code_Tool",
        taxonomy_l1="AI_Coding_Dev",
        taxonomy_l2="ai_coding_dev.codebase_analysis",
        scores=RubricScores(total_score=4.0, confidence=0.9),
        one_line_pitch="pitch",
        problem_solved="problem",
    )


def _db(tmp_path: Path) -> CatalogDB:
    db = CatalogDB(tmp_path / "fav.db")
    db.initialize()
    db.upsert_part(_part("o/a"))
    db.upsert_part(_part("o/b"))
    return db


def test_set_favorite_is_idempotent_and_filterable(tmp_path: Path) -> None:
    db = _db(tmp_path)
    assert db.get_part("o/a").is_favorite is False
    assert db.set_favorite("o/a", True) is True
    assert db.set_favorite("o/a", True) is True
    assert db.get_part("o/a").is_favorite is True
    assert [p.repo_id for p in db.list_parts(favorite=True)] == ["o/a"]
    assert db.count_parts(favorite=True) == 1
    assert db.count_parts() == 2
    assert db.set_favorite("o/a", False) is True
    assert db.count_parts(favorite=True) == 0
    assert db.set_favorite("o/missing", True) is False


def test_upsert_does_not_reset_favorite(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_favorite("o/a", True)
    db.upsert_part(_part("o/a").model_copy(update={"one_line_pitch": "re-analyzed"}))
    refreshed = db.get_part("o/a")
    assert refreshed.is_favorite is True
    assert refreshed.one_line_pitch == "re-analyzed"


def test_initialize_migrates_existing_db_without_column(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with db.connect() as conn:
        conn.execute("ALTER TABLE parts_catalog DROP COLUMN is_favorite")
    db.initialize()
    assert db.set_favorite("o/a", True) is True


def test_web_toggle_and_dashboard_filter(tmp_path: Path) -> None:
    db = _db(tmp_path)
    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}
    with TestClient(app) as client:
        r = client.post(
            "/parts/o/a/favorite",
            headers=headers,
            data={"value": "1", "next_url": "https://evil.com"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/parts/o/a"
        assert db.get_part("o/a").is_favorite is True

        dash = client.get("/?favorite=1", headers=headers)
        assert "o/a" in dash.text and "o/b" not in dash.text
        assert 'name="favorite" value="1" onchange="this.form.submit()" checked' in dash.text

        r = client.post(
            "/parts/o/a/favorite",
            headers=headers,
            data={"value": "0", "next_url": "/?favorite=1"},
            follow_redirects=False,
        )
        assert r.headers["location"] == "/?favorite=1"
        assert db.get_part("o/a").is_favorite is False

        missing = client.post("/parts/o/none/favorite", headers=headers, data={"value": "1"})
        assert missing.status_code == 404
