from pathlib import Path

from fastapi.testclient import TestClient

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.models import MissedViralLog, PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app


def _seed_db(tmp_path: Path) -> CatalogDB:
    db = CatalogDB(tmp_path / "web.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/demo",
            url="https://github.com/o/demo",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=3200, main_language="Python", dependency_weight=2),
            is_valuable_prob=0.91,
            component_type="Code_Tool",
            taxonomy_l1="AI_Coding_Dev",
            taxonomy_l2="ai_coding_dev.codebase_analysis",
            scores=RubricScores(
                quality=4.5, performance=4.3, trend=4.4, compatibility=4.6,
                maintenance=4.5, lightness=4.0, future_value=4.2,
                total_score=4.36, confidence=0.9,
            ),
            core_code_paths=["src/main.py"],
            one_line_pitch="Original pitch for demo tool",
            problem_solved="Solves codebase indexing.",
            key_features=["codebase", "index"],
        )
    )
    db.log_missed_viral(
        MissedViralLog(
            repo_id="o/missed",
            url="https://github.com/o/missed",
            miss_category="KEYWORD_BLIND_SPOT",
            diagnostic_detail="Missing topic: a2a",
            repo_topics=["a2a"],
            stars_at_discovery=2400,
        )
    )
    return db


def test_web_console_auth_crud_fts_settings_and_remote_mcp(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")

    with TestClient(app) as client:
        # 1. Health endpoint is public
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["parts_total"] == 1

        # 2. Protected routes reject unauthenticated requests
        assert client.get("/", follow_redirects=False).status_code == 303
        assert client.post("/parts/o/demo", data={"one_line_pitch": "hack"}).status_code == 401
        mcp_unauth = client.post(
            "/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        )
        assert mcp_unauth.status_code == 401

        headers = {"Authorization": "Bearer secret123"}

        # 3. Dashboard filtering
        dash = client.get("/?status=ANALYZED&min_stars=1000", headers=headers)
        assert dash.status_code == 200
        assert "o/demo" in dash.text

        # 4. Detail page and edit + FTS5 sync
        detail = client.get("/parts/o/demo", headers=headers)
        assert detail.status_code == 200
        assert "Original pitch for demo tool" in detail.text

        edit_resp = client.post(
            "/parts/o/demo",
            headers=headers,
            data={
                "status": "ANALYZED",
                "component_type": "MCP_Server",
                "taxonomy_l2": "agent_mcp_skill.mcp_server_client",
                "one_line_pitch": "Updated FastMCP pitch",
                "problem_solved": "Updated problem description",
                "key_features": "FastMCP, updated",
                "core_code_paths": "src/main.py",
                "core_prompt_paths": "",
                "core_spec_paths": "",
                "primary_repo_id": "",
            },
            follow_redirects=False,
        )
        assert edit_resp.status_code == 303

        updated = db.get_part("o/demo")
        assert updated is not None
        assert updated.taxonomy_l1 == "Agent_MCP_Skill"
        assert updated.one_line_pitch == "Updated FastMCP pitch"

        with db.connect() as conn:
            fts_row = conn.execute(
                "SELECT one_line_pitch FROM parts_fts WHERE repo_id = ?",
                ("o/demo",),
            ).fetchone()
        assert fts_row is not None
        assert fts_row[0] == "Updated FastMCP pitch"

        # 5. Settings, config, keyword toggle, and missed logs
        settings_page = client.get("/settings", headers=headers)
        assert settings_page.status_code == 200
        assert "o/missed" in settings_page.text

        cfg_resp = client.post(
            "/settings/config",
            headers=headers,
            data={"config_key": "gate.min_stars.default", "config_value": "2500"},
            follow_redirects=False,
        )
        assert cfg_resp.status_code == 303
        assert db.get_config("gate.min_stars.default") == "2500"

        kw_resp = client.post(
            "/settings/keywords",
            headers=headers,
            data={"keyword": "a2a", "track_target": "track1"},
            follow_redirects=False,
        )
        assert kw_resp.status_code == 303
        assert "a2a" in db.get_active_keywords("track1")

        tog_resp = client.post(
            "/settings/keywords/a2a/toggle",
            headers=headers,
            data={"is_active": "0"},
            follow_redirects=False,
        )
        assert tog_resp.status_code == 303
        assert "a2a" not in db.get_active_keywords("track1")

        # 6. Remote MCP /mcp Streamable HTTP initialize
        mcp_resp = client.post(
            "/mcp/",
            headers={
                **headers,
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert mcp_resp.status_code == 200
        assert "git-my-parts-mcp" in mcp_resp.text

        # 6b. Resummarize endpoint returns 501 when analyzer is unconfigured
        resum_resp = client.post("/parts/o/demo/resummarize", headers=headers)
        assert resum_resp.status_code == 501

        # 7. Delete part cleans both parts_catalog and parts_fts
        del_resp = client.post("/parts/o/demo/delete", headers=headers, follow_redirects=False)
        assert del_resp.status_code == 303
        assert db.get_part("o/demo") is None
        with db.connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM parts_fts WHERE repo_id = ?",
                ("o/demo",),
            ).fetchone()[0]
        assert cnt == 0
