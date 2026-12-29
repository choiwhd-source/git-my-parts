import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.models import MissedViralLog, PartRecord, RubricScores, StaticMetrics
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app, explain_drop_reason, explain_review_reason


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

        # 5. Settings, config, keyword toggle, awesome seeds, and missed logs
        settings_page = client.get("/settings?tab=sources", headers=headers)
        assert settings_page.status_code == 200
        assert "punkpeye/awesome-mcp-servers" in settings_page.text
        assert "Calinou/awesome-godot" in settings_page.text
        settings_missed = client.get("/settings?tab=missed", headers=headers)
        assert settings_missed.status_code == 200
        assert "o/missed" in settings_missed.text

        seed_add = client.post(
            "/settings/seeds",
            headers=headers,
            data={
                "url_or_repo": "https://github.com/avelino/awesome-go",
                "domain_label": "Go 생태계",
                "domain_query": "golang OR mcp",
            },
            follow_redirects=False,
        )
        assert seed_add.status_code == 303
        assert db.get_awesome_seed("avelino/awesome-go") is not None

        seed_tog = client.post(
            "/settings/seeds/avelino/awesome-go/toggle",
            headers=headers,
            data={"is_active": "0"},
            follow_redirects=False,
        )
        assert seed_tog.status_code == 303
        assert db.get_awesome_seed("avelino/awesome-go")["is_active"] is False  # type: ignore[index]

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


def test_web_skipped_explainer_rescue_manual_redirect_and_non_ascii_login(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    skipped = PartRecord(
        repo_id="ruvnet/ruflo",
        url="https://github.com/ruvnet/ruflo",
        status="SKIPPED",
        static_metrics=StaticMetrics(
            stars=82282,
            main_language="TypeScript",
            dependency_weight=4,
            dependency_summary="27 packages (package.json)",
        ),
        is_valuable_prob=0.336,
        is_standalone_component=False,
        component_type="MCP_Server",
        scores=RubricScores(
            quality=4.37,
            performance=3.32,
            trend=4.73,
            compatibility=3.17,
            maintenance=4.55,
            lightness=2.0,
            future_value=3.61,
            total_score=3.68,
        ),
        drop_stage="STAGE_3_DECISION",
        drop_reason="is_valuable_prob(0.34) < 0.70",
        analyzed_by="gemini-decision-1",
    )
    db.upsert_part(skipped)

    stage2_info = explain_drop_reason(
        PartRecord(
            repo_id="o/aw",
            url="https://github.com/o/aw",
            status="SKIPPED",
            drop_stage="STAGE_2_STATIC",
            drop_reason="awesome_link_list",
        )
    )
    assert stage2_info is not None
    assert "Awesome" in stage2_info["summary"]

    stage3_info = explain_drop_reason(skipped)
    assert stage3_info is not None
    assert "34%" in stage3_info["summary"]
    assert any("독립 부품 추출 부적합" in b for b in stage3_info["bullets"])
    assert any("의존성 무거움" in b for b in stage3_info["bullets"])

    class FakeAnalyzer:
        def __init__(self) -> None:
            self.analyzed: list[str] = []
            self.resummarized: list[str] = []

        async def analyze(self, repo_id: str, url: str) -> PartRecord:
            self.analyzed.append(repo_id)
            rec = PartRecord(
                repo_id=repo_id,
                url=url,
                status="ANALYZED",
                one_line_pitch="Analyzed pitch",
            )
            db.upsert_part(rec)
            return rec

        async def resummarize(self, repo_id: str) -> PartRecord:
            self.resummarized.append(repo_id)
            cur = db.get_part(repo_id)
            assert cur is not None
            updated = cur.model_copy(update={"one_line_pitch": "Rescued pitch"})
            db.upsert_part(updated)
            return updated

    analyzer = FakeAnalyzer()
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=analyzer,
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        # 1. Non-ASCII login input returns 401 cleanly instead of 500 TypeError
        bad_login = client.post("/login", data={"token": "한글토큰"})
        assert bad_login.status_code == 401

        # 2. Dashboard and detail show Korean SKIPPED diagnosis + 7-rubric table + bfcache reset
        dash = client.get("/", headers=headers)
        assert dash.status_code == 200
        assert "AI 실무 가치 미달 (34% &lt; 70%)" in dash.text
        assert "pageshow" in dash.text
        assert 'autocomplete="off"' in dash.text

        detail = client.get("/parts/ruvnet/ruflo", headers=headers)
        assert detail.status_code == 200
        assert "독립 부품 추출 부적합" in detail.text
        assert "수동 구제 + AI 요약 생성" in detail.text
        assert "4.37" in detail.text

        # 3. One-click rescue promotes SKIPPED -> ANALYZED and invokes resummarize
        rescue = client.post(
            "/parts/ruvnet/ruflo/rescue",
            headers=headers,
            follow_redirects=False,
        )
        assert rescue.status_code == 303
        assert rescue.headers["location"] == "/parts/ruvnet/ruflo?notice=rescued"
        rescued_part = db.get_part("ruvnet/ruflo")
        assert rescued_part is not None
        assert rescued_part.status == "ANALYZED"
        assert rescued_part.drop_reason == ""
        assert rescued_part.one_line_pitch == "Rescued pitch"
        assert analyzer.resummarized == ["ruvnet/ruflo"]

        # 4. Manual URL submission distinguishes new vs already-ANALYZED vs SKIPPED reanalyze
        manual_ok = client.post(
            "/manual",
            headers=headers,
            data={"url": "https://github.com/affaan-m/ECC/tree/main", "analyze_now": "1"},
            follow_redirects=False,
        )
        assert manual_ok.status_code == 303
        assert manual_ok.headers["location"] == "/parts/affaan-m/ECC?notice=manual_new"
        assert analyzer.analyzed == ["affaan-m/ECC"]

        manual_dup = client.post(
            "/manual",
            headers=headers,
            data={"url": "https://github.com/affaan-m/ECC/tree/main", "analyze_now": "1"},
            follow_redirects=False,
        )
        assert manual_dup.status_code == 303
        assert manual_dup.headers["location"] == "/parts/affaan-m/ECC?notice=manual_exists"
        assert analyzer.analyzed == ["affaan-m/ECC"]  # skipped duplicate AI call

        db.upsert_part(
            PartRecord(
                repo_id="o/old-skip",
                url="https://github.com/o/old-skip",
                status="SKIPPED",
                drop_reason="below_min_stars",
            )
        )
        manual_reanalyze = client.post(
            "/manual",
            headers=headers,
            data={"url": "https://github.com/o/old-skip", "analyze_now": "1"},
            follow_redirects=False,
        )
        assert manual_reanalyze.status_code == 303
        assert manual_reanalyze.headers["location"] == "/parts/o/old-skip?notice=manual_reanalyzed"
        assert analyzer.analyzed == ["affaan-m/ECC", "o/old-skip"]

        manual_bad = client.post(
            "/manual",
            headers=headers,
            data={"url": "https://example.com/not-github", "analyze_now": "1"},
            follow_redirects=False,
        )
        assert manual_bad.status_code == 303
        assert manual_bad.headers["location"].startswith("/?error=")

        # 5. Permanent exclude sets SKIPPED (blocks re-crawl) and removes from FTS5
        exclude = client.post(
            "/parts/o/demo/exclude",
            headers=headers,
            follow_redirects=False,
        )
        assert exclude.status_code == 303
        assert exclude.headers["location"] == "/parts/o/demo?notice=excluded"
        excluded_part = db.get_part("o/demo")
        assert excluded_part is not None
        assert excluded_part.status == "SKIPPED"
        assert excluded_part.drop_reason == "user_excluded"
        with db.connect() as conn:
            fts_cnt = conn.execute(
                "SELECT COUNT(*) FROM parts_fts WHERE repo_id = ?",
                ("o/demo",),
            ).fetchone()[0]
        assert fts_cnt == 0
        excluded_detail = client.get("/parts/o/demo?notice=excluded", headers=headers)
        assert excluded_detail.status_code == 200
        assert "사용자 영구 제외" in excluded_detail.text
        assert "영구 제외 처리되었습니다." in excluded_detail.text

        # 6. Excluded items are hidden from default dashboard and SKIPPED, shown under EXCLUDED
        dash_default = client.get("/", headers=headers)
        assert dash_default.status_code == 200
        assert "o/demo" not in dash_default.text

        dash_skipped = client.get("/?status=SKIPPED", headers=headers)
        assert dash_skipped.status_code == 200
        assert "o/demo" not in dash_skipped.text

        dash_excluded = client.get("/?status=EXCLUDED", headers=headers)
        assert dash_excluded.status_code == 200
        assert "o/demo" in dash_excluded.text
        assert "EXCLUDED" in dash_excluded.text
        assert db.get_catalog_stats()["excluded"] == 1


def test_web_dashboard_sorting_and_source_filtering(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "sort.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="b/manual-tool",
            url="https://github.com/b/manual-tool",
            source_track="manual",
            priority="P0",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=1500, main_language="Python"),
            scores=RubricScores(total_score=4.0),
            user_rating=5.0,
            use_count=3,
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="a/trend-tool",
            url="https://github.com/a/trend-tool",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=50000, main_language="TypeScript"),
            scores=RubricScores(total_score=4.5),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="c/evergreen-tool",
            url="https://github.com/c/evergreen-tool",
            source_track="evergreen",
            priority="P2",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=10000, main_language="Go"),
            scores=RubricScores(total_score=3.8),
        )
    )

    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        # 1. Source filtering
        manual_only = client.get("/?source=manual", headers=headers)
        assert manual_only.status_code == 200
        assert "b/manual-tool" in manual_only.text
        assert "수동 추가" in manual_only.text
        assert "a/trend-tool" not in manual_only.text

        auto_only = client.get("/?source=auto", headers=headers)
        assert auto_only.status_code == 200
        assert "a/trend-tool" in auto_only.text
        assert "c/evergreen-tool" in auto_only.text
        assert "b/manual-tool" not in auto_only.text

        # 2. Sort by stars (50000 -> 10000 -> 1500) and stars_asc (1500 -> 10000 -> 50000)
        by_stars = client.get("/?sort=stars", headers=headers).text
        assert 'onchange="this.form.submit()"' in by_stars
        assert "setSort(" in by_stars
        assert by_stars.index("a/trend-tool") < by_stars.index("c/evergreen-tool")
        assert by_stars.index("c/evergreen-tool") < by_stars.index("b/manual-tool")

        by_stars_asc = client.get("/?sort=stars_asc", headers=headers).text
        assert by_stars_asc.index("b/manual-tool") < by_stars_asc.index("c/evergreen-tool")
        assert by_stars_asc.index("c/evergreen-tool") < by_stars_asc.index("a/trend-tool")

        # 3. Sort by usage / user_rating (b/manual-tool has 5.0★ + 3 uses) and score_asc
        by_usage = client.get("/?sort=usage", headers=headers).text
        assert by_usage.index("b/manual-tool") < by_usage.index("a/trend-tool")

        by_score_asc = client.get("/?sort=score_asc", headers=headers).text
        assert by_score_asc.index("c/evergreen-tool") < by_score_asc.index("b/manual-tool")
        assert by_score_asc.index("b/manual-tool") < by_score_asc.index("a/trend-tool")

        # 4. Sort by name (a -> b -> c) and name_desc (c -> b -> a)
        by_name = client.get("/?sort=name", headers=headers).text
        assert by_name.index("a/trend-tool") < by_name.index("b/manual-tool")
        assert by_name.index("b/manual-tool") < by_name.index("c/evergreen-tool")

        by_name_desc = client.get("/?sort=name_desc", headers=headers).text
        assert by_name_desc.index("c/evergreen-tool") < by_name_desc.index("b/manual-tool")
        assert by_name_desc.index("b/manual-tool") < by_name_desc.index("a/trend-tool")

        # 5. Invalid sort falls back safely to default score order (4.5 -> 4.0 -> 3.8)
        by_invalid = client.get("/?sort=DROP_TABLE", headers=headers).text
        assert by_invalid.index("a/trend-tool") < by_invalid.index("b/manual-tool")
        assert by_invalid.index("b/manual-tool") < by_invalid.index("c/evergreen-tool")


def test_web_needs_review_reason_and_one_click_done(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "review.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/uncertain",
            url="https://github.com/o/uncertain",
            source_track="manual",
            priority="P0",
            status="ANALYZED",
            is_valuable_prob=0.52,
            scores=RubricScores(total_score=4.05, confidence=0.52),
            needs_review=True,
        )
    )
    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        dash = client.get("/?needs_review=1", headers=headers)
        assert dash.status_code == 200
        assert "AI 확신도 52%" in dash.text
        assert "검토 완료" in dash.text

        detail = client.get("/parts/o/uncertain", headers=headers)
        assert detail.status_code == 200
        assert "AI 확신도 52%" in detail.text
        assert "실무 가치 확률 52%" in detail.text
        assert "검토 완료" in detail.text

        # Open redirect URL is rejected and falls back safely to detail notice
        evil = client.post(
            "/parts/o/uncertain/review-done",
            headers=headers,
            data={"next_url": "https://evil.com/phish"},
            follow_redirects=False,
        )
        assert evil.status_code == 303
        assert evil.headers["location"] == "/parts/o/uncertain?notice=reviewed"
        part_after = db.get_part("o/uncertain")
        assert part_after is not None
        assert part_after.needs_review is False

        # Safe local next_url is respected
        db.upsert_part(part_after.model_copy(update={"needs_review": True}))
        local_next = client.post(
            "/parts/o/uncertain/review-done",
            headers=headers,
            data={"next_url": "/?needs_review=1"},
            follow_redirects=False,
        )
        assert local_next.status_code == 303
        assert local_next.headers["location"] == "/?needs_review=1"
        part_final = db.get_part("o/uncertain")
        assert part_final is not None
        assert part_final.needs_review is False

        # Preserves arbitrary dashboard filters (e.g., status=SKIPPED&sort=stars) in next_url
        db.upsert_part(
            PartRecord(
                repo_id="o/skip-review",
                url="https://github.com/o/skip-review",
                status="SKIPPED",
                drop_reason="below_min_stars",
                needs_review=True,
                scores=RubricScores(confidence=0.45),
            )
        )
        dash_skip = client.get("/?status=SKIPPED&sort=stars", headers=headers)
        assert dash_skip.status_code == 200
        assert 'name="next_url" value="/?status=SKIPPED&amp;sort=stars"' in dash_skip.text
        skip_done = client.post(
            "/parts/o/skip-review/review-done",
            headers=headers,
            data={"next_url": "/?status=SKIPPED&sort=stars"},
            follow_redirects=False,
        )
        assert skip_done.status_code == 303
        assert skip_done.headers["location"] == "/?status=SKIPPED&sort=stars"


def test_web_pending_one_click_analyze_and_batch_heal(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "pending_web.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="DeusData/codebase-memory-mcp",
            url="https://github.com/DeusData/codebase-memory-mcp",
            source_track="evergreen",
            priority="P2",
            status="PENDING",
            static_metrics=StaticMetrics(stars=49051, main_language="C"),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/pending-two",
            url="https://github.com/o/pending-two",
            source_track="evergreen",
            priority="P2",
            status="PENDING",
        )
    )

    class _StubAnalyzer:
        async def analyze(
            self,
            repo_id: str,
            url: str,
            *,
            source_track: str = "manual",
            priority: str = "P0",
        ) -> PartRecord:
            cur = db.get_part(repo_id)
            updated = (cur or PartRecord(repo_id=repo_id, url=url)).model_copy(
                update={
                    "status": "ANALYZED",
                    "scores": RubricScores(total_score=4.22, confidence=0.88),
                    "one_line_pitch": "Scored and analyzed",
                }
            )
            db.upsert_part(updated)
            return updated

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=_StubAnalyzer(),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        dash = client.get("/", headers=headers)
        assert dash.status_code == 200
        assert "지금 AI 분석" in dash.text
        assert "3건 분석 실행" in dash.text

        detail = client.get("/parts/DeusData/codebase-memory-mcp", headers=headers)
        assert detail.status_code == 200
        assert "지금 AI 전체 분석 실행" in detail.text

        resp = client.post(
            "/parts/DeusData/codebase-memory-mcp/analyze",
            headers=headers,
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/parts/DeusData/codebase-memory-mcp?notice=analyzed"
        scored = db.get_part("DeusData/codebase-memory-mcp")
        assert scored is not None
        assert scored.status == "ANALYZED"
        assert scored.scores.total_score == 4.22

        heal_resp = client.post(
            "/pending/heal",
            headers=headers,
            data={"limit": "3"},
            follow_redirects=False,
        )
        assert heal_resp.status_code == 303
        scored_two = db.get_part("o/pending-two")
        assert scored_two is not None
        assert scored_two.status == "ANALYZED"


@pytest.mark.asyncio
async def test_web_consecutive_analyze_concurrency_cap_and_guards(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "concurrent.db")
    db.initialize()
    for idx in range(1, 6):
        db.upsert_part(
            PartRecord(
                repo_id=f"o/p{idx}",
                url=f"https://github.com/o/p{idx}",
                source_track="evergreen",
                priority="P2",
                status="PENDING",
            )
        )
    db.upsert_part(
        PartRecord(
            repo_id="o/already",
            url="https://github.com/o/already",
            status="ANALYZED",
            scores=RubricScores(total_score=4.5),
            one_line_pitch="Existing analyzed pitch",
        )
    )

    active = 0
    peak_active = 0
    calls: list[str] = []
    fail_once = {"o/p5": True}

    class _ConcurrentStubAnalyzer:
        async def analyze(self, repo_id: str, url: str) -> PartRecord:
            nonlocal active, peak_active
            calls.append(repo_id)
            active += 1
            peak_active = max(peak_active, active)
            try:
                await asyncio.sleep(0.05)
                if fail_once.pop(repo_id, False):
                    raise RuntimeError("transient error")
                cur = db.get_part(repo_id)
                updated = (cur or PartRecord(repo_id=repo_id, url=url)).model_copy(
                    update={
                        "status": "ANALYZED",
                        "component_type": "MCP_Server",
                        "scores": RubricScores(total_score=4.15, confidence=0.85),
                        "one_line_pitch": f"Pitch for {repo_id}",
                    }
                )
                db.upsert_part(updated)
                return updated
            finally:
                active -= 1

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=_ConcurrentStubAnalyzer(),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123", "Accept": "application/json"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Fire 5 concurrent requests: default cap is 3, p5 fails once to test cleanup
        resps = await asyncio.gather(
            *[
                client.post(f"/parts/o/p{idx}/analyze", headers=headers)
                for idx in range(1, 5)
            ]
        )
        assert all(r.status_code == 200 for r in resps)
        assert 1 <= peak_active <= 3

        payload0 = resps[0].json()
        assert payload0["repo_id"] == "o/p1"
        assert payload0["status"] == "ANALYZED"
        assert payload0["display_status"] == "ANALYZED"
        assert payload0["component_type"] == "MCP_Server"
        assert payload0["total_score"] == 4.15
        assert payload0["one_line_pitch"] == "Pitch for o/p1"
        assert payload0["detail_url"] == "/parts/o/p1"
        assert "drop_summary" in payload0
        assert "drop_stage_label" in payload0

        # 2. Already-ANALYZED repo is a No-Op (does not call analyzer again)
        calls_before = len(calls)
        noop_resp = await client.post("/parts/o/already/analyze", headers=headers)
        assert noop_resp.status_code == 200
        assert noop_resp.json()["one_line_pitch"] == "Existing analyzed pitch"
        assert len(calls) == calls_before

        # 3. Exception returns 502 ERROR, releases semaphore and in_flight_repos so retry succeeds
        fail_resp = await client.post("/parts/o/p5/analyze", headers=headers)
        assert fail_resp.status_code == 502
        assert fail_resp.json()["status"] == "ERROR"
        retry_resp = await client.post("/parts/o/p5/analyze", headers=headers)
        assert retry_resp.status_code == 200
        assert retry_resp.json()["status"] == "ANALYZED"


@pytest.mark.asyncio
async def test_web_analyze_in_flight_duplicate_and_custom_cap(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "inflight.db")
    db.initialize()
    for idx in range(1, 5):
        db.upsert_part(
            PartRecord(
                repo_id=f"o/c{idx}",
                url=f"https://github.com/o/c{idx}",
                status="PENDING",
            )
        )

    gate = asyncio.Event()
    entered_c1 = asyncio.Event()
    active = 0
    peak_active = 0
    c1_calls = 0

    class _GatedAnalyzer:
        async def analyze(self, repo_id: str, url: str) -> PartRecord:
            nonlocal active, peak_active, c1_calls
            active += 1
            peak_active = max(peak_active, active)
            try:
                if repo_id == "o/c1":
                    c1_calls += 1
                    entered_c1.set()
                    await gate.wait()
                else:
                    await asyncio.sleep(0.05)
                rec = PartRecord(
                    repo_id=repo_id,
                    url=url,
                    status="ANALYZED",
                    scores=RubricScores(total_score=4.0),
                    one_line_pitch="Done",
                )
                db.upsert_part(rec)
                return rec
            finally:
                active -= 1

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=_GatedAnalyzer(),
    )
    app = create_web_app(
        db=db,
        service=service,
        bearer_token="secret123",
        max_concurrent_analyses=2,
    )
    headers = {"Authorization": "Bearer secret123", "Accept": "application/json"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first_task = asyncio.create_task(client.post("/parts/o/c1/analyze", headers=headers))
        await entered_c1.wait()

        dup_resp = await client.post("/parts/o/c1/analyze", headers=headers)
        assert dup_resp.status_code == 409
        assert dup_resp.json()["already_running"] is True
        assert c1_calls == 1

        gate.set()
        first_resp = await first_task
        assert first_resp.status_code == 200

        # Verify custom max_concurrent_analyses=2 cap
        peak_active = 0
        batch = await asyncio.gather(
            *[client.post(f"/parts/o/c{idx}/analyze", headers=headers) for idx in (2, 3, 4)]
        )
        assert all(r.status_code == 200 for r in batch)
        assert peak_active == 2

        # Dashboard HTML contains inline fetch hook & data-cell attributes
        dash = await client.get("/", headers={"Authorization": "Bearer secret123"})
        assert dash.status_code == 200
        assert "inline-analyze-form" in dash.text
        assert 'data-cell="status"' in dash.text
        assert "pageshow" in dash.text


@pytest.mark.asyncio
async def test_web_analyze_timeout_releases_slot_and_returns_504(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "timeout.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/slow",
            url="https://github.com/o/slow",
            status="PENDING",
        )
    )

    attempts = 0

    class _SlowThenFastAnalyzer:
        async def analyze(self, repo_id: str, url: str) -> PartRecord:
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                await asyncio.sleep(0.2)
            rec = PartRecord(
                repo_id=repo_id,
                url=url,
                status="ANALYZED",
                scores=RubricScores(total_score=4.1),
                one_line_pitch="Recovered after timeout",
            )
            db.upsert_part(rec)
            return rec

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=_SlowThenFastAnalyzer(),
    )
    app = create_web_app(
        db=db,
        service=service,
        bearer_token="secret123",
        max_concurrent_analyses=1,
        analyze_timeout_seconds=0.05,
    )
    headers = {"Authorization": "Bearer secret123", "Accept": "application/json"}
    html_headers = {"Authorization": "Bearer secret123", "Accept": "text/html"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        timeout_resp = await client.post("/parts/o/slow/analyze", headers=headers)
        assert timeout_resp.status_code == 504
        assert timeout_resp.json()["status"] == "TIMEOUT"

        form_timeout = await client.post(
            "/parts/o/slow/analyze", headers=html_headers, follow_redirects=False
        )
        assert form_timeout.status_code == 303
        assert form_timeout.headers["location"] == "/parts/o/slow?notice=timeout"

        detail_timeout = await client.get("/parts/o/slow?notice=timeout", headers=html_headers)
        assert detail_timeout.status_code == 200
        assert "시간이 초과" in detail_timeout.text

        retry_resp = await client.post("/parts/o/slow/analyze", headers=headers)
        assert retry_resp.status_code == 200
        assert retry_resp.json()["status"] == "ANALYZED"

        dash = await client.get("/", headers={"Authorization": "Bearer secret123"})
        assert "504" in dash.text
        assert "시간 초과 · 재시도" in dash.text

        # /.well-known/* returns 404 directly without /login redirect even unauthenticated
        wk1 = await client.get("/.well-known/oauth-protected-resource/mcp/", follow_redirects=False)
        wk2 = await client.get("/.well-known/oauth-protected-resource", follow_redirects=False)
        assert wk1.status_code == 404
        assert wk2.status_code == 404

        # GET /parts/{repo_id}/analyze redirects cleanly to detail page instead of 404
        get_analyze = await client.get(
            "/parts/o/slow/analyze", headers=html_headers, follow_redirects=False
        )
        assert get_analyze.status_code == 303
        assert get_analyze.headers["location"] == "/parts/o/slow"

        # POST /manual with plain keyword redirects to search instead of error
        manual_kw = await client.post(
            "/manual",
            headers=html_headers,
            data={"url": "context-mode", "analyze_now": "1"},
            follow_redirects=False,
        )
        assert manual_kw.status_code == 303
        assert manual_kw.headers["location"] == "/?q=context-mode"


@pytest.mark.asyncio
async def test_web_analyze_in_progress_rate_limit_and_external_error_ux(tmp_path: Path) -> None:
    from git_my_parts.collector.trending import GitHubRateLimitError

    db = CatalogDB(tmp_path / "web_err.db")
    db.initialize()
    for rid in ("o/inflight", "o/ratelimited", "o/extfail"):
        db.upsert_part(PartRecord(repo_id=rid, url=f"https://github.com/{rid}", status="PENDING"))

    gate = asyncio.Event()
    entered = asyncio.Event()

    class _ErrorAnalyzer:
        async def analyze(self, repo_id: str, url: str) -> PartRecord:
            if repo_id == "o/inflight":
                entered.set()
                await gate.wait()
                return PartRecord(repo_id=repo_id, url=url, status="ANALYZED")
            if repo_id == "o/ratelimited":
                raise GitHubRateLimitError("403 rate limit exceeded", retry_after_seconds=60.0)
            raise RuntimeError("Unexpected external JSON error")

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=_ErrorAnalyzer(),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    json_headers = {"Authorization": "Bearer secret123", "Accept": "application/json"}
    html_headers = {"Authorization": "Bearer secret123", "Accept": "text/html"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. HTML request while in-flight redirects to ?notice=in_progress
        t1 = asyncio.create_task(
            client.post("/parts/o/inflight/analyze", headers=html_headers, follow_redirects=False)
        )
        await entered.wait()
        dup_html = await client.post(
            "/parts/o/inflight/analyze", headers=html_headers, follow_redirects=False
        )
        assert dup_html.status_code == 303
        assert dup_html.headers["location"] == "/parts/o/inflight?notice=in_progress"
        detail_prog = await client.get(
            "/parts/o/inflight?notice=in_progress", headers=html_headers
        )
        assert detail_prog.status_code == 200
        assert "이미 AI 분석이 진행 중" in detail_prog.text
        gate.set()
        await t1

        # 2. GitHubRateLimitError -> 503 JSON / ?notice=rate_limited HTML
        rl_json = await client.post("/parts/o/ratelimited/analyze", headers=json_headers)
        assert rl_json.status_code == 503
        assert rl_json.json()["status"] == "RATE_LIMITED"

        rl_html = await client.post(
            "/parts/o/ratelimited/analyze", headers=html_headers, follow_redirects=False
        )
        assert rl_html.status_code == 303
        assert rl_html.headers["location"] == "/parts/o/ratelimited?notice=rate_limited"
        detail_rl = await client.get(
            "/parts/o/ratelimited?notice=rate_limited", headers=html_headers
        )
        assert detail_rl.status_code == 200
        assert "GitHub API 요청 한도" in detail_rl.text

        # 3. Unexpected external error -> 502 JSON / ?notice=error HTML (no HTTP 500)
        err_json = await client.post("/parts/o/extfail/analyze", headers=json_headers)
        assert err_json.status_code == 502
        assert err_json.json()["status"] == "ERROR"

        err_html = await client.post(
            "/parts/o/extfail/analyze", headers=html_headers, follow_redirects=False
        )
        assert err_html.status_code == 303
        assert err_html.headers["location"] == "/parts/o/extfail?notice=error"
        detail_err = await client.get("/parts/o/extfail?notice=error", headers=html_headers)
        assert detail_err.status_code == 200
        assert "외부 API 오류" in detail_err.text


@pytest.mark.asyncio
async def test_web_dashboard_pagination_added_sort_and_provisional_badge(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "web_page.db")
    db.initialize()
    for i in range(1, 31):
        rid = f"o/item-{i:02d}"
        db.upsert_part(
            PartRecord(
                repo_id=rid,
                url=f"https://github.com/{rid}",
                status="ANALYZED",
                analyzed_by="gemini-3.5-flash-lite" if i == 1 else "gemini-decision-1",
                is_provisional=(i == 1),
                scores=RubricScores(total_score=4.0),
                one_line_pitch=f"Pitch {i:02d}",
            )
        )
    with db.write_tx() as conn:
        for i in range(1, 31):
            day = f"2026-11-{i:02d} 09:00:00"
            conn.execute(
                "UPDATE parts_catalog SET created_at = ? WHERE repo_id = ?",
                (day, f"o/item-{i:02d}"),
            )

    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Page 1 default per_page=25, sort=added (newest first: item-30..item-06)
        p1 = await client.get("/?sort=added", headers=headers)
        assert p1.status_code == 200
        assert "추가일" in p1.text
        assert "2026-11-30" in p1.text
        assert "o/item-30" in p1.text
        assert "o/item-05" not in p1.text
        assert "총 30건 중 1–25건" in p1.text

        # Page 2 shows remaining 5 items (item-05..item-01)
        p2 = await client.get("/?sort=added&page=2&per_page=25", headers=headers)
        assert p2.status_code == 200
        assert "o/item-05" in p2.text
        assert "o/item-01" in p2.text
        assert "o/item-30" not in p2.text
        assert "총 30건 중 26–30건" in p2.text

        # Out-of-range page and invalid per_page clamp safely
        clamped = await client.get("/?sort=added_asc&page=999&per_page=9999", headers=headers)
        assert clamped.status_code == 200
        assert "o/item-30" in clamped.text
        assert "총 30건 중 26–30건" in clamped.text

        bad_page = await client.get("/?page=abc&per_page=50", headers=headers)
        assert bad_page.status_code == 200
        assert "총 30건 중 1–30건" in bad_page.text

        # Detail page distinguishes official vs provisional model
        d_prov = await client.get("/parts/o/item-01", headers=headers)
        assert d_prov.status_code == 200
        assert "임시 폴백" in d_prov.text

        d_official = await client.get("/parts/o/item-30", headers=headers)
        assert d_official.status_code == 200
        assert "정식 채점" in d_official.text


@pytest.mark.asyncio
async def test_web_clickable_stat_cards_review_color_and_mobile_responsive(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "web_ux.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/review-target",
            url="https://github.com/o/review-target",
            status="ANALYZED",
            needs_review=True,
            scores=RubricScores(total_score=4.1, confidence=0.5),
            one_line_pitch="Needs review item",
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/pending-target",
            url="https://github.com/o/pending-target",
            status="PENDING",
        )
    )

    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Default dashboard renders clickable stat cards, --review token, and mobile rules
        home = await client.get("/?sort=added", headers=headers)
        assert home.status_code == 200
        assert "--review: #a78bfa" in home.text
        assert "var(--review)" in home.text
        assert "@media (max-width: 768px)" in home.text
        assert "catalog-table" in home.text
        assert 'data-card="needs_review"' in home.text
        assert 'href="/?needs_review=1"' in home.text
        assert 'data-card="all"' in home.text
        assert "stat-card active" in home.text

        # 2. Clicking 'REVIEW' filters list and toggles back to reset_url when clicked again
        rev_page = await client.get("/?sort=added&needs_review=1", headers=headers)
        assert rev_page.status_code == 200
        assert "o/review-target" in rev_page.text
        assert "o/pending-target" not in rev_page.text
        assert "Reset" in rev_page.text
        expected_toggle = (
            'href="/" class="card stat-card active" data-card="needs_review"'
        )
        assert expected_toggle in rev_page.text

        # 3. Detail, settings, and audit pages include .table-wrap for mobile overflow protection
        detail = await client.get("/parts/o/review-target", headers=headers)
        assert detail.status_code == 200
        assert "table-wrap" in detail.text

        settings_page = await client.get("/settings", headers=headers)
        assert settings_page.status_code == 200
        assert "table-wrap" in settings_page.text

        audit_page = await client.get("/audit", headers=headers)
        assert audit_page.status_code == 200
        assert "table-wrap" in audit_page.text

        # 4. Detail page renders skill_audit compatibility & security card when present
        db.upsert_part(
            PartRecord(
                repo_id="o/skill-card",
                url="https://github.com/o/skill-card",
                status="ANALYZED",
                component_type="Prompt_Skill",
                skill_audit={
                    "is_skill_repo": True,
                    "skill_md_path": "skills/demo/SKILL.md",
                    "compatible_harnesses": ["claude-code", "codex"],
                    "harness_warnings": ["SKILL.md description is 1100 chars (> 1024 limit)"],
                    "security_warnings": ["Potential hardcoded secret detected (GitHub PAT)"],
                    "has_high_risk_security": True,
                    "quality_score": 65,
                },
            )
        )
        skill_detail = await client.get("/parts/o/skill-card", headers=headers)
        assert skill_detail.status_code == 200
        assert "스킬 호환 · 보안 정적 진단" in skill_detail.text
        assert "65 / 100" in skill_detail.text
        assert "claude-code" in skill_detail.text
        assert "Potential hardcoded secret detected" in skill_detail.text

        # 5. Structured /settings UI validates ranges and supports reset to default
        settings_resp = await client.get("/settings?tab=scoring", headers=headers)
        assert settings_resp.status_code == 200
        assert "팩트 채점 공식" in settings_resp.text
        assert "score.trend.star_log_slope" in settings_resp.text

        bad_cfg = await client.post(
            "/settings/config",
            headers=headers,
            data={"config_key": "score.trend.star_log_slope", "config_value": "9.99"},
            follow_redirects=False,
        )
        assert bad_cfg.status_code == 303
        assert db.get_config("score.trend.star_log_slope") == "0.72"

        ok_cfg = await client.post(
            "/settings/config",
            headers=headers,
            data={"config_key": "score.trend.star_log_slope", "config_value": "0.80"},
            follow_redirects=False,
        )
        assert ok_cfg.status_code == 303
        assert db.get_config("score.trend.star_log_slope") == "0.80"

        reset_cfg = await client.post(
            "/settings/config/score.trend.star_log_slope/reset",
            headers=headers,
            follow_redirects=False,
        )
        assert reset_cfg.status_code == 303
        assert db.get_config("score.trend.star_log_slope") == "0.72"


@pytest.mark.asyncio
async def test_web_settings_score_config_auto_rescores_analyzed_parts(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "auto_rescore.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/demo",
            url="https://github.com/o/demo",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=10_000, forks=1_000, dependency_weight=2),
            scores=RubricScores(
                quality=4.0,
                performance=4.0,
                trend=3.77,
                compatibility=4.0,
                maintenance=4.5,
                lightness=4.0,
                future_value=4.0,
                total_score=4.04,
            ),
        )
    )
    before_part = db.get_part("o/demo")
    assert before_part is not None

    service = PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")))
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        save_resp = await client.post(
            "/settings/config",
            headers=headers,
            data={"config_key": "score.trend.star_log_slope", "config_value": "0.95"},
            follow_redirects=True,
        )
        assert save_resp.status_code == 200
        assert "점수 자동 반영" in save_resp.text
        updated = db.get_part("o/demo")
        assert updated is not None
        assert updated.scores.trend > before_part.scores.trend
        assert updated.updated_at == before_part.updated_at

        reset_resp = await client.post(
            "/settings/config/score.trend.star_log_slope/reset",
            headers=headers,
            follow_redirects=True,
        )
        assert reset_resp.status_code == 200
        assert "점수 자동 반영" in reset_resp.text
        restored = db.get_part("o/demo")
        assert restored is not None
        assert restored.scores.trend == pytest.approx(3.77, abs=0.01)


def _skipped_part(drop_reason: str, prob: float) -> PartRecord:
    return PartRecord(
        repo_id="o/skipped",
        url="https://github.com/o/skipped",
        status="SKIPPED",
        drop_stage="STAGE_3_DECISION",
        drop_reason=drop_reason,
        is_valuable_prob=prob,
        static_metrics=StaticMetrics(stars=100),
    )


def test_explain_drop_reason_uses_actual_threshold_from_drop_reason() -> None:
    info = explain_drop_reason(_skipped_part("is_valuable_prob(0.25) < 0.60", 0.25))
    assert info is not None
    assert info["summary"] == "AI 실무 가치 미달 (25% < 60%)"
    assert "통과 기준 60%" in info["bullets"][0]

    fallback = explain_drop_reason(_skipped_part("", 0.25))
    assert fallback is not None
    assert fallback["summary"] == "AI 실무 가치 미달 (25% < 70%)"


def test_explain_drop_reason_handles_non_en_ko_dominant() -> None:
    readme_part = PartRecord(
        repo_id="o/zh-readme",
        url="https://github.com/o/zh-readme",
        status="SKIPPED",
        drop_stage="STAGE_2_STATIC",
        drop_reason="non_en_ko_dominant(readme_ratio=0.12,foreign=84)",
        static_metrics=StaticMetrics(stars=100),
    )
    info = explain_drop_reason(readme_part)
    assert info is not None
    assert "영어·한국어" in info["summary"]
    assert "점유율" in info["summary"]
    assert "README 본문" in info["bullets"][0]
    assert "12%" in info["bullets"][0]
    assert "84자" in info["bullets"][0]

    desc_part = readme_part.model_copy(
        update={"drop_reason": "non_en_ko_dominant(desc_ratio=0.20,foreign=15)"}
    )
    desc_info = explain_drop_reason(desc_part)
    assert desc_info is not None
    assert "저장소 설명(description)" in desc_info["bullets"][0]
    assert "20%" in desc_info["bullets"][0]
    assert "15자" in desc_info["bullets"][0]

    bare_part = readme_part.model_copy(update={"drop_reason": "non_en_ko_dominant"})
    bare_info = explain_drop_reason(bare_part)
    assert bare_info is not None
    assert "영어·한국어" in bare_info["summary"]
    assert len(bare_info["bullets"]) == 1


def _review_part(
    *, needs_review: bool, confidence: float, high_risk: bool = False
) -> PartRecord:
    return PartRecord(
        repo_id="o/review",
        url="https://github.com/o/review",
        status="ANALYZED",
        needs_review=needs_review,
        scores=RubricScores(confidence=confidence),
        skill_audit={"has_high_risk_security": True, "security_warnings": ["x"]}
        if high_risk
        else None,
    )


def test_explain_review_reason_distinguishes_actual_causes() -> None:
    assert explain_review_reason(_review_part(needs_review=False, confidence=0.5)) is None

    sec = explain_review_reason(_review_part(needs_review=True, confidence=0.75, high_risk=True))
    assert sec is not None
    assert "보안" in sec["short_label"]
    assert "< 60%" not in sec["short_label"]
    assert "< 65%" not in sec["short_label"]

    low = explain_review_reason(
        _review_part(needs_review=True, confidence=0.55), low_confidence_threshold=0.65
    )
    assert low is not None
    assert "AI 확신도 55% (< 65%)" in low["short_label"]

    border = explain_review_reason(_review_part(needs_review=True, confidence=0.80))
    assert border is not None
    assert "경계선" in border["short_label"]


def test_dashboard_and_detail_show_real_review_reason(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "review.db")
    db.initialize()
    db.upsert_part(_review_part(needs_review=True, confidence=0.75, high_risk=True))
    app = create_web_app(
        db=db,
        service=PartsMcpService(db=db, fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "c"))),
        bearer_token="secret123",
    )
    headers = {"Authorization": "Bearer secret123"}
    with TestClient(app) as client:
        for url in ("/", "/parts/o/review"):
            resp = client.get(url, headers=headers)
            assert resp.status_code == 200
            assert "스킬 보안 정적 진단 고위험 경고" in resp.text
            assert "&lt; 60%" not in resp.text


def test_web_manual_summary_tracking_and_sort(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "manual_sort.db")
    db.initialize()

    db.upsert_part(
        PartRecord(
            repo_id="o/auto-top",
            url="https://github.com/o/auto-top",
            status="ANALYZED",
            scores=RubricScores(total_score=4.95),
            one_line_pitch="High score auto analyzed",
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/skipped-plain",
            url="https://github.com/o/skipped-plain",
            status="SKIPPED",
            drop_stage="STAGE_3_DECISION",
            drop_reason="is_valuable_prob(0.40) < 0.70",
            is_valuable_prob=0.40,
            scores=RubricScores(total_score=2.50),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/skipped-target",
            url="https://github.com/o/skipped-target",
            status="SKIPPED",
            drop_stage="STAGE_3_DECISION",
            drop_reason="is_valuable_prob(0.45) < 0.70",
            is_valuable_prob=0.45,
            scores=RubricScores(total_score=2.80),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/rescue-target",
            url="https://github.com/o/rescue-target",
            status="PENDING",
            scores=RubricScores(total_score=3.10),
        )
    )

    class FakeAnalyzer:
        async def resummarize(self, repo_id: str) -> PartRecord:
            cur = db.get_part(repo_id)
            assert cur is not None
            updated = cur.model_copy(update={"one_line_pitch": f"Manual summary for {repo_id}"})
            db.upsert_part(updated)
            return updated

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=FakeAnalyzer(),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        r1 = client.post(
            "/parts/o/skipped-target/resummarize", headers=headers, follow_redirects=False
        )
        assert r1.status_code == 303
        r2 = client.post("/parts/o/auto-top/resummarize", headers=headers, follow_redirects=False)
        assert r2.status_code == 303
        r3 = client.post("/parts/o/rescue-target/rescue", headers=headers, follow_redirects=False)
        assert r3.status_code == 303

        # Deterministic ordering timestamps
        with db.write_tx() as conn:
            conn.execute(
                "UPDATE parts_catalog SET manual_summarized_at = ? WHERE repo_id = ?",
                ("2026-11-27 10:00:00", "o/skipped-target"),
            )
            conn.execute(
                "UPDATE parts_catalog SET manual_summarized_at = ? WHERE repo_id = ?",
                ("2026-11-27 11:00:00", "o/auto-top"),
            )
            conn.execute(
                "UPDATE parts_catalog SET manual_summarized_at = ? WHERE repo_id = ?",
                ("2026-11-27 12:00:00", "o/rescue-target"),
            )

        assert db.get_part("o/skipped-target").manual_summarized_at is not None  # type: ignore[union-attr]
        assert db.get_part("o/auto-top").manual_summarized_at is not None  # type: ignore[union-attr]
        assert db.get_part("o/rescue-target").manual_summarized_at is not None  # type: ignore[union-attr]

        dash = client.get("/?sort=manual_summary", headers=headers)
        assert dash.status_code == 200
        assert 'value="manual_summary"' in dash.text
        pos_rescue = dash.text.index("o/rescue-target")
        pos_auto = dash.text.index("o/auto-top")
        pos_skipped_target = dash.text.index("o/skipped-target")
        pos_skipped_plain = dash.text.index("o/skipped-plain")
        assert pos_rescue < pos_auto < pos_skipped_target < pos_skipped_plain

        skipped_dash = client.get("/?status=SKIPPED&sort=manual_summary", headers=headers)
        assert skipped_dash.status_code == 200
        assert "Manual summary for o/skipped-target" in skipped_dash.text
        assert "수동 요약" in skipped_dash.text


def test_settings_missed_logs_resolve_and_filter(tmp_path: Path) -> None:
    from git_my_parts.models import MissedViralLog

    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    log_id = db.log_missed_viral(
        MissedViralLog(
            repo_id="o/missed-ui",
            url="https://github.com/o/missed-ui",
            miss_category="KEYWORD_BLIND_SPOT",
            diagnostic_detail="Missing topic: ui-test",
            stars_at_discovery=2500,
        )
    )
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        r_open = client.get("/settings?tab=missed", headers=headers)
        assert r_open.status_code == 200
        assert "o/missed-ui" in r_open.text

        r_res = client.post(
            f"/settings/missed/{log_id}/resolve",
            headers=headers,
            data={"note": "fixed"},
            follow_redirects=False,
        )
        assert r_res.status_code == 303

        r_open_after = client.get("/settings?tab=missed", headers=headers)
        assert "o/missed-ui" not in r_open_after.text

        r_resolved = client.get("/settings?tab=missed&missed_status=RESOLVED", headers=headers)
        assert r_resolved.status_code == 200
        assert "o/missed-ui" in r_resolved.text
        assert "Reopen" in r_resolved.text

        r_reopen = client.post(
            f"/settings/missed/{log_id}/reopen",
            headers=headers,
            follow_redirects=False,
        )
        assert r_reopen.status_code == 303
        assert "o/missed-ui" in client.get("/settings?tab=missed", headers=headers).text


def test_explain_drop_reason_handles_blocked_keyword() -> None:
    part = PartRecord(
        repo_id="o/crypto-bot",
        url="https://github.com/o/crypto-bot",
        status="SKIPPED",
        drop_stage="STAGE_2_STATIC",
        drop_reason="blocked_keyword(crypto)",
        static_metrics=StaticMetrics(stars=100),
    )
    info = explain_drop_reason(part)
    assert info is not None
    assert "제외 키워드" in info["summary"]
    assert "crypto" in info["bullets"][0]


def test_settings_blocked_keywords_and_dashboard_org_tier_filter(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="anthropics/claude-quickstarts",
            url="https://github.com/anthropics/claude-quickstarts",
            status="ANALYZED",
            scores=RubricScores(total_score=4.5),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="random-user/community-tool",
            url="https://github.com/random-user/community-tool",
            status="ANALYZED",
            scores=RubricScores(total_score=4.2),
        )
    )

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        r_add = client.post(
            "/settings/blocked-keywords",
            headers=headers,
            data={"keyword": "gambling"},
            follow_redirects=False,
        )
        assert r_add.status_code == 303
        assert "gambling" in client.get("/settings?tab=keywords", headers=headers).text

        r_tog = client.post(
            "/settings/blocked-keywords/gambling/toggle",
            headers=headers,
            data={"is_active": "0"},
            follow_redirects=False,
        )
        assert r_tog.status_code == 303
        r_del = client.post(
            "/settings/blocked-keywords/gambling/delete",
            headers=headers,
            follow_redirects=False,
        )
        assert r_del.status_code == 303

        r_off = client.get("/?org_tier=official", headers=headers)
        assert r_off.status_code == 200
        assert "anthropics/claude-quickstarts" in r_off.text
        assert "Anthropic" in r_off.text
        assert "random-user/community-tool" not in r_off.text


def test_dashboard_official_brand_chip_bar_and_filtering(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    for rid in (
        "google-gemini/gemini-cli",
        "ChromeDevTools/chrome-devtools-mcp",
        "anthropics/claude-quickstarts",
        "random-user/tool",
    ):
        db.upsert_part(
            PartRecord(
                repo_id=rid,
                url=f"https://github.com/{rid}",
                status="ANALYZED",
                scores=RubricScores(total_score=4.4),
            )
        )

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        r_default = client.get("/", headers=headers)
        assert r_default.status_code == 200
        assert '<div class="official-brand-bar">' not in r_default.text
        assert "org_brand=Google" in r_default.text

        r_off = client.get("/?org_tier=official", headers=headers)
        assert r_off.status_code == 200
        assert '<div class="official-brand-bar">' in r_off.text
        assert "All Official (3)" in r_off.text
        assert "Google (2)" in r_off.text
        assert "Anthropic (1)" in r_off.text

        r_google = client.get("/?org_tier=official&org_brand=Google", headers=headers)
        assert r_google.status_code == 200
        assert "google-gemini/gemini-cli" in r_google.text
        assert "ChromeDevTools/chrome-devtools-mcp" in r_google.text
        assert "anthropics/claude-quickstarts" not in r_google.text
        assert "random-user/tool" not in r_google.text


def test_settings_4_tabs_subreddit_chips_and_kpi_order(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        dash = client.get("/", headers=headers)
        assert dash.status_code == 200
        # KPI order: ALL -> ANALYZED -> REVIEW -> PENDING -> SKIPPED -> EXCLUDED
        pos = [
            dash.text.index('data-card="all"'),
            dash.text.index('data-card="ANALYZED"'),
            dash.text.index('data-card="needs_review"'),
            dash.text.index('data-card="PENDING"'),
            dash.text.index('data-card="SKIPPED"'),
            dash.text.index('data-card="EXCLUDED"'),
        ]
        assert pos == sorted(pos)
        assert '<option value="added" selected>' in dash.text

        # Sources tab renders Reddit subreddit chips and supports add/delete
        src_page = client.get("/settings?tab=sources", headers=headers)
        assert src_page.status_code == 200
        assert "r/LocalLLaMA" in src_page.text

        r_add = client.post(
            "/settings/subreddits/add",
            headers=headers,
            data={"subreddit": "r/MachineLearning"},
            follow_redirects=False,
        )
        assert r_add.status_code == 303
        assert "MachineLearning" in (db.get_config("community.subreddits") or "")

        r_del = client.post(
            "/settings/subreddits/MachineLearning/delete",
            headers=headers,
            follow_redirects=False,
        )
        assert r_del.status_code == 303
        assert "MachineLearning" not in (db.get_config("community.subreddits") or "")

        # Scoring tab excludes community.subreddits from numeric table
        scoring_page = client.get("/settings?tab=scoring", headers=headers)
        assert scoring_page.status_code == 200
        assert "community.subreddits" not in scoring_page.text


def test_web_method_a_briefing_card_dashboard_preview_and_xss_escape(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="org/briefing-tool",
            url="https://github.com/org/briefing-tool",
            status="ANALYZED",
            component_type="Code_Tool",
            one_line_pitch="코드 그래프를 생성해 에이전트 컨텍스트를 제공하는 도구입니다.",
            problem_solved=(
                "[핵심 동작] AST를 파싱해 그래프를 구축합니다.\n"
                "[주요 특징]\n"
                "- 로컬 실행 및 <script>alert(1)</script> 방어\n"
                "- 다중 언어 지원\n"
                "- 초저지연 검색\n"
                "[언제 쓰나] 대규모 코드베이스 구조를 파악할 때 씁니다.\n"
                "[빠른 활용법] `uv tool install briefing-tool` 실행\n"
                "[전제조건] Python 3.11+"
            ),
            key_features=["코드그래프", "AST"],
            scores=RubricScores(
                quality=4.5,
                performance=4.5,
                trend=4.0,
                compatibility=4.5,
                maintenance=4.5,
                lightness=4.5,
                future_value=4.5,
                total_score=4.4,
                confidence=0.9,
            ),
        )
    )
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        dash = client.get("/", headers=headers)
        assert dash.status_code == 200
        assert 'class="col-summary"' in dash.text
        assert 'class="mini-ul"' in dash.text
        assert 'class="mini-cmd"' in dash.text
        assert '<code class="inline-cmd">uv tool install briefing-tool</code>' in dash.text
        assert "<script>alert(1)</script>" not in dash.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in dash.text

        detail = client.get("/parts/org/briefing-tool", headers=headers)
        assert detail.status_code == 200
        assert 'class="briefing-card"' in detail.text
        assert '<details class="edit-accordion">' in detail.text
        assert detail.text.index('class="briefing-card"') < detail.text.index(
            'class="edit-accordion"'
        )
        assert "핵심 동작" in detail.text
        assert "주요 특징" in detail.text
        assert "빠른 활용법" in detail.text
        assert "전제조건" in detail.text
        assert '<textarea name="problem_solved" rows="10">' in detail.text
        assert '<code class="inline-cmd">uv tool install briefing-tool</code>' in detail.text
        assert "<script>alert(1)</script>" not in detail.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in detail.text


def test_login_cookie_sets_secure_and_max_age_over_https_and_proxy(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")

    with TestClient(app) as client:
        http_resp = client.post("/login", data={"token": "secret123"}, follow_redirects=False)
        assert http_resp.status_code == 303
        http_cookie = http_resp.headers.get("set-cookie", "").lower()
        assert "gmp_session=secret123" in http_cookie
        assert "httponly" in http_cookie
        assert "samesite=lax" in http_cookie
        assert "max-age=2592000" in http_cookie
        assert "secure" not in http_cookie

        proxy_resp = client.post(
            "/login",
            data={"token": "secret123"},
            headers={"X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )
        assert proxy_resp.status_code == 303
        proxy_cookie = proxy_resp.headers.get("set-cookie", "").lower()
        assert "gmp_session=secret123" in proxy_cookie
        assert "secure" in proxy_cookie
        assert "httponly" in proxy_cookie
        assert "samesite=lax" in proxy_cookie
        assert "max-age=2592000" in proxy_cookie

    with TestClient(app, base_url="https://testserver") as https_client:
        https_resp = https_client.post(
            "/login", data={"token": "secret123"}, follow_redirects=False
        )
        assert https_resp.status_code == 303
        https_cookie = https_resp.headers.get("set-cookie", "").lower()
        assert "secure" in https_cookie
        assert "max-age=2592000" in https_cookie


def test_security_headers_present_on_responses(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")

    with TestClient(app) as client:
        for resp in [
            client.get("/health"),
            client.get("/login"),
            client.get("/.well-known/oauth-authorization-server"),
            client.get("/", follow_redirects=False),
            client.get("/", headers={"Authorization": "Bearer secret123"}),
        ]:
            assert resp.headers.get("x-content-type-options") == "nosniff"
            assert resp.headers.get("x-frame-options") == "DENY"
            assert resp.headers.get("referrer-policy") == "same-origin"


def test_logout_clears_session_cookie_and_redirects(tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")

    with TestClient(app) as client:
        anon_logout = client.post("/logout", follow_redirects=False)
        assert anon_logout.status_code == 303
        assert anon_logout.headers["location"] == "/login"
        anon_cookie = anon_logout.headers.get("set-cookie", "").lower()
        assert "gmp_session=" in anon_cookie
        assert "max-age=0" in anon_cookie

        client.post("/login", data={"token": "secret123"}, follow_redirects=False)
        authed_logout = client.post("/logout", follow_redirects=False)
        assert authed_logout.status_code == 303
        assert authed_logout.headers["location"] == "/login"
        authed_cookie = authed_logout.headers.get("set-cookie", "").lower()
        assert "gmp_session=" in authed_cookie
        assert "max-age=0" in authed_cookie


def test_cli_serve_fail_closed_on_non_loopback_without_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import uvicorn

    from git_my_parts import cli
    from git_my_parts.config import Settings

    calls: list[dict[str, object]] = []

    def fake_run(app: object, **kwargs: object) -> None:
        calls.append({"app": app, **kwargs})

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: Settings(mcp_bearer_token="", web_admin_token="", _env_file=None),  # type: ignore[call-arg]
    )
    monkeypatch.setattr("git_my_parts.web.app.create_web_app", lambda: object())

    rc = cli.main(["serve", "--host", "0.0.0.0", "--port", "8765"])
    assert rc == 1
    assert calls == []
    assert "token" in capsys.readouterr().err.lower()

    rc_loopback = cli.main(["serve", "--host", "127.0.0.1", "--port", "8765"])
    assert rc_loopback == 0
    assert len(calls) == 1
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["port"] == 8765
    assert calls[0]["proxy_headers"] is True
    assert calls[0]["forwarded_allow_ips"] == "127.0.0.1,::1"

    rc_override = cli.main(
        ["serve", "--host", "0.0.0.0", "--port", "8765", "--allow-insecure-no-auth"]
    )
    assert rc_override == 0
    assert len(calls) == 2
    assert calls[1]["host"] == "0.0.0.0"
    assert calls[1]["proxy_headers"] is True
    assert calls[1]["forwarded_allow_ips"] == "127.0.0.1,::1"


def test_web_resummarize_and_rescue_handle_redirect_and_errors(tmp_path: Path) -> None:
    import httpx

    from git_my_parts.collector.trending import GitHubRateLimitError

    db = _seed_db(tmp_path)
    db.upsert_part(
        PartRecord(
            repo_id="gumyr/build123d",
            url="https://github.com/gumyr/build123d",
            status="ANALYZED",
            one_line_pitch="Existing pitch",
            scores=RubricScores(total_score=3.5),
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/rescue-fail",
            url="https://github.com/o/rescue-fail",
            status="SKIPPED",
            drop_stage="STAGE_3_DECISION",
            drop_reason="low_value",
            scores=RubricScores(total_score=2.5),
        )
    )

    state: dict[str, Exception | None] = {"exc": None}

    class ConfigurableAnalyzer:
        async def resummarize(self, repo_id: str) -> PartRecord:
            if state["exc"] is not None:
                raise state["exc"]
            cur = db.get_part(repo_id)
            assert cur is not None
            return cur

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
        manual_analyzer=ConfigurableAnalyzer(),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        # GET /resummarize redirects safely to detail page
        get_resp = client.get(
            "/parts/gumyr/build123d/resummarize", headers=headers, follow_redirects=False
        )
        assert get_resp.status_code == 303
        assert get_resp.headers["location"] == "/parts/gumyr/build123d"

        # Missing part returns 404
        missing_resp = client.post(
            "/parts/no/such-repo/resummarize", headers=headers, follow_redirects=False
        )
        assert missing_resp.status_code == 404

        # 404 HTTPStatusError -> repo_unavailable
        req = httpx.Request("GET", "https://api.github.com/repos/gumyr/build123d")
        state["exc"] = httpx.HTTPStatusError(
            "Not Found", request=req, response=httpx.Response(404, request=req)
        )
        r_404 = client.post(
            "/parts/gumyr/build123d/resummarize", headers=headers, follow_redirects=False
        )
        assert r_404.status_code == 303
        assert r_404.headers["location"] == "/parts/gumyr/build123d?notice=repo_unavailable"

        # TooManyRedirects -> repo_unavailable + banner renders
        state["exc"] = httpx.TooManyRedirects("Too many redirects", request=req)
        r_loop = client.post(
            "/parts/gumyr/build123d/resummarize", headers=headers, follow_redirects=False
        )
        assert r_loop.status_code == 303
        assert r_loop.headers["location"] == "/parts/gumyr/build123d?notice=repo_unavailable"
        detail = client.get(r_loop.headers["location"], headers=headers)
        assert detail.status_code == 200
        assert "리다이렉트할 수 없습니다" in detail.text
        assert db.get_part("gumyr/build123d").one_line_pitch == "Existing pitch"  # type: ignore[union-attr]

        # TimeoutError -> timeout
        state["exc"] = TimeoutError()
        r_timeout = client.post(
            "/parts/gumyr/build123d/resummarize", headers=headers, follow_redirects=False
        )
        assert r_timeout.status_code == 303
        assert r_timeout.headers["location"] == "/parts/gumyr/build123d?notice=timeout"

        # GitHubRateLimitError -> rate_limited
        state["exc"] = GitHubRateLimitError("rate limited", retry_after_seconds=60)
        r_rate = client.post(
            "/parts/gumyr/build123d/resummarize", headers=headers, follow_redirects=False
        )
        assert r_rate.status_code == 303
        assert r_rate.headers["location"] == "/parts/gumyr/build123d?notice=rate_limited"

        # Unexpected RuntimeError -> error (no 500)
        state["exc"] = RuntimeError("boom")
        r_err = client.post(
            "/parts/gumyr/build123d/resummarize", headers=headers, follow_redirects=False
        )
        assert r_err.status_code == 303
        assert r_err.headers["location"] == "/parts/gumyr/build123d?notice=error"

        # Rescue preserves ANALYZED promotion even when resummarize fails with TooManyRedirects
        state["exc"] = httpx.TooManyRedirects("loop", request=req)
        r_rescue = client.post(
            "/parts/o/rescue-fail/rescue", headers=headers, follow_redirects=False
        )
        assert r_rescue.status_code == 303
        assert r_rescue.headers["location"] == "/parts/o/rescue-fail?notice=repo_unavailable"
        rescued = db.get_part("o/rescue-fail")
        assert rescued is not None and rescued.status == "ANALYZED"
