import sqlite3
from datetime import date
from pathlib import Path

import httpx

from git_my_parts.collector.evergreen import (
    AwesomeSeedHarvester,
    EvergreenCollector,
    build_evergreen_queries,
    compute_seed_delta_repos,
    extract_awesome_github_repos,
)
from git_my_parts.collector.migration import migrate_vault_seed
from git_my_parts.collector.trending import TrendCollector, build_trend_queries
from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.scorer.self_healing import SelfHealingWorker
from git_my_parts.storage.db import CatalogDB


def test_build_trend_and_evergreen_queries_respect_proven_thresholds() -> None:
    ref_day = date(2026, 11, 23)
    trend_qs = build_trend_queries(
        keywords=["ai", "llm", "mcp", "prd", "claude-code", "agent", "workflow"],
        default_min_stars=2000,
        niche_min_stars=1000,
        reference_date=ref_day,
    )
    assert len(trend_qs) >= 2
    for q in trend_qs:
        assert len(q) <= 256
        assert q.count(" OR ") <= 4
        assert "pushed:>=2026-05-27" in q
        assert "archived:false" in q
    assert any("stars:>=1000" in q for q in trend_qs)
    assert any("stars:>=2000" in q for q in trend_qs)

    evergreen_qs = build_evergreen_queries(
        default_min_stars=2000,
        niche_min_stars=1000,
        reference_date=ref_day,
    )
    assert len(evergreen_qs) >= 5
    for q in evergreen_qs:
        assert "2026-05-01" not in q
        assert "pushed:>=2026-05-27" in q
    assert any("in:name,description" in q and "gamedev" in q for q in evergreen_qs)

    repos = extract_awesome_github_repos(
        "- [A](https://github.com/org1/tool-a)\n- [B](https://github.com/org2/tool-b/tree/main)"
    )
    assert repos == ["org1/tool-a", "org2/tool-b"]


async def test_trend_and_evergreen_collectors_retry_and_dedup(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "crawl.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="o/already-analyzed",
            url="https://github.com/o/already-analyzed",
            status="ANALYZED",
        )
    )

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "full_name": "o/already-analyzed",
                        "html_url": "https://github.com/o/already-analyzed",
                        "default_branch": "main",
                        "stargazers_count": 3500,
                        "forks_count": 200,
                        "language": "Python",
                    },
                    {
                        "full_name": "o/new-proven-part",
                        "html_url": "https://github.com/o/new-proven-part",
                        "default_branch": "main",
                        "stargazers_count": 4200,
                        "forks_count": 310,
                        "language": "TypeScript",
                    },
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    trend = TrendCollector(db=db, transport=transport, max_backoff_seconds=0.01)
    queued_t1 = await trend.collect(limit=10)
    assert "o/new-proven-part" in queued_t1
    assert "o/already-analyzed" not in queued_t1
    saved = db.get_part("o/new-proven-part")
    assert saved is not None
    assert saved.status == "PENDING"
    assert saved.priority == "P1"

    evergreen = EvergreenCollector(db=db, transport=transport, max_backoff_seconds=0.01)
    queued_t2 = await evergreen.collect(limit=10)
    assert isinstance(queued_t2, list)


def test_migrate_vault_seed_priorities_and_idempotency(tmp_path: Path) -> None:
    vault_db = tmp_path / "vault.db"
    conn = sqlite3.connect(vault_db)
    conn.execute(
        """
        CREATE TABLE repos (
            repo_full_name TEXT PRIMARY KEY,
            url TEXT,
            total_stars INTEGER,
            language TEXT,
            status TEXT,
            problem_solved TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO repos VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("o/archived", "https://github.com/o/archived", 5000, "Python", "ARCHIVED", "good"),
            ("o/notified", "https://github.com/o/notified", 2500, "TypeScript", "NOTIFIED", "ok"),
            ("o/low-star", "https://github.com/o/low-star", 300, "Python", "NOTIFIED", "low"),
            ("o/ignored", "https://github.com/o/ignored", 9000, "Go", "IGNORED", "skip"),
        ],
    )
    conn.commit()
    conn.close()

    catalog = CatalogDB(tmp_path / "catalog.db")
    catalog.initialize()
    catalog.upsert_part(
        PartRecord(
            repo_id="o/archived",
            url="https://github.com/o/archived",
            status="ANALYZED",
        )
    )

    stats = migrate_vault_seed(vault_db, catalog, min_stars=1000)
    assert stats.migrated == 1
    assert stats.skipped_existing == 1
    assert stats.skipped_low_stars == 1
    assert catalog.get_part("o/notified") is not None
    assert catalog.get_part("o/notified").priority == "P1"  # type: ignore[union-attr]
    assert catalog.get_part("o/low-star") is None


async def test_self_healing_worker_priority_retry_and_provisional_upgrade(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "heal.db")
    db.initialize()

    db.upsert_part(
        PartRecord(repo_id="o/p2", url="https://github.com/o/p2", priority="P2", status="PENDING")
    )
    db.upsert_part(
        PartRecord(repo_id="o/p0", url="https://github.com/o/p0", priority="P0", status="PENDING")
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/fail-item",
            url="https://github.com/o/fail-item",
            priority="P1",
            status="PENDING",
            retry_count=2,
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/prov",
            url="https://github.com/o/prov",
            status="ANALYZED",
            is_provisional=True,
            static_metrics=StaticMetrics(stars=3000, main_language="Python"),
            component_type="Code_Tool",
            taxonomy_l2="ai_coding_dev.codebase_analysis",
            scores=RubricScores(
                quality=3.5, performance=3.5, trend=3.5, compatibility=3.5,
                maintenance=3.5, lightness=3.5, future_value=3.5,
                total_score=3.5, confidence=0.8,
            ),
        )
    )

    call_order: list[str] = []

    class _StubPipeline:
        async def analyze(
            self,
            repo_id: str,
            url: str,
            *,
            source_track: str = "manual",
            priority: str = "P0",
        ) -> PartRecord:
            call_order.append(repo_id)
            if repo_id == "o/fail-item":
                raise RuntimeError("transient 502")
            updated = PartRecord(
                repo_id=repo_id,
                url=url,
                source_track=source_track,  # type: ignore[arg-type]
                priority=priority,  # type: ignore[arg-type]
                status="ANALYZED",
                is_provisional=False,
                analyzed_by="gemini-decision-1",
            )
            db.upsert_part(updated)
            return updated

    worker = SelfHealingWorker(db=db, pipeline=_StubPipeline())  # type: ignore[arg-type]
    pending_res = await worker.process_pending_queue(limit=5)
    assert call_order[:2] == ["o/p0", "o/fail-item"]
    assert pending_res.succeeded == 2
    assert pending_res.failed_permanent == 1
    assert db.get_part("o/fail-item").status == "FAILED"  # type: ignore[union-attr]

    heal_res = await worker.heal_provisional_parts(limit=5)
    assert heal_res.upgraded == 1
    assert db.get_part("o/prov").is_provisional is False  # type: ignore[union-attr]


async def test_awesome_seed_harvester_two_stage_intersection_and_snapshot_diff(
    tmp_path: Path,
) -> None:
    db = CatalogDB(tmp_path / "seeds.db")
    db.initialize()

    seeds = db.list_all_awesome_seeds()
    assert len(seeds) == 7
    active_ids = [s["repo_id"] for s in seeds if s["is_active"]]
    assert active_ids == ["hesreallyhim/awesome-claude-code", "punkpeye/awesome-mcp-servers"]

    readme_v1 = """
    # Awesome MCP
    - https://github.com/upstash/context7
    - https://github.com/tiny/five-star-repo
    """
    readme_v2 = readme_v1 + "\n- https://github.com/neworg/viral-mcp\n"
    state = {"readme": readme_v1}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "raw.githubusercontent.com/punkpeye/awesome-mcp-servers" in url:
            return httpx.Response(200, text=state["readme"])
        if "/search/repositories" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "upstash/context7",
                            "html_url": "https://github.com/upstash/context7",
                            "default_branch": "main",
                            "stargazers_count": 65000,
                            "forks_count": 3000,
                            "language": "TypeScript",
                        },
                        {
                            "full_name": "unrelated/not-in-awesome",
                            "html_url": "https://github.com/unrelated/not-in-awesome",
                            "default_branch": "main",
                            "stargazers_count": 50000,
                            "forks_count": 2000,
                            "language": "Python",
                        },
                    ]
                },
            )
        if url.endswith("/repos/neworg/viral-mcp"):
            return httpx.Response(
                200,
                json={
                    "full_name": "neworg/viral-mcp",
                    "html_url": "https://github.com/neworg/viral-mcp",
                    "default_branch": "main",
                    "stargazers_count": 2400,
                    "forks_count": 120,
                    "language": "Python",
                    "pushed_at": "2026-11-20T00:00:00Z",
                    "archived": False,
                },
            )
        return httpx.Response(404)

    harvester = AwesomeSeedHarvester(
        db=db,
        transport=httpx.MockTransport(handler),
    )

    # Stage 1: Initial harvest uses Reverse Intersection (1 search call) + saves snapshot
    q1 = await harvester.harvest_seed(
        "punkpeye/awesome-mcp-servers",
        limit=3,
        reference_date=date(2026, 11, 23),
    )
    assert q1 == ["upstash/context7"]
    assert db.get_part("upstash/context7") is not None
    assert db.get_part("unrelated/not-in-awesome") is None
    seed_info = db.get_awesome_seed("punkpeye/awesome-mcp-servers")
    assert seed_info is not None
    assert len(seed_info["snapshot_repos"]) == 2
    assert seed_info["harvested_count"] == 1

    # Stage 2: Weekly Snapshot Diff checks only the newly added link (neworg/viral-mcp)
    state["readme"] = readme_v2
    delta = compute_seed_delta_repos(
        extract_awesome_github_repos(readme_v2),
        seed_info["snapshot_repos"],
        seed_repo_id="punkpeye/awesome-mcp-servers",
    )
    assert delta == ["neworg/viral-mcp"]

    q2 = await harvester.harvest_seed(
        "punkpeye/awesome-mcp-servers",
        limit=3,
        reference_date=date(2026, 11, 23),
    )
    assert q2 == ["neworg/viral-mcp"]
    assert db.get_part("neworg/viral-mcp") is not None
    seed_after = db.get_awesome_seed("punkpeye/awesome-mcp-servers")
    assert seed_after is not None
    assert len(seed_after["snapshot_repos"]) == 3
    assert seed_after["harvested_count"] == 2


async def test_github_rate_limit_graceful_degradation_and_healing_isolation(
    tmp_path: Path,
) -> None:
    import time as _time

    import pytest

    from git_my_parts.collector.trending import (
        GitHubRateLimitError,
        search_github_repositories,
    )

    reset_far = str(int(_time.time()) + 3600)

    def reset_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset_far},
            json={"message": "API rate limit exceeded"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reset_handler)) as client:
        with pytest.raises(GitHubRateLimitError):
            await search_github_repositories(
                client, "mcp stars:>=1000", max_backoff_seconds=5.0
            )

    # TrendCollector & EvergreenCollector preserve partial results on 403 rate limit
    db = CatalogDB(tmp_path / "ratelimit.db")
    db.initialize()
    call_count = 0

    def partial_rate_limit_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "o/partial-ok",
                            "html_url": "https://github.com/o/partial-ok",
                            "default_branch": "main",
                            "stargazers_count": 3000,
                            "forks_count": 100,
                            "language": "Python",
                        }
                    ]
                },
            )
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset_far},
            json={"message": "API rate limit exceeded"},
        )

    trend = TrendCollector(
        db=db,
        transport=httpx.MockTransport(partial_rate_limit_handler),
        max_backoff_seconds=0.01,
    )
    queued_t = await trend.collect(limit=20)
    assert queued_t == ["o/partial-ok"]

    call_count = 0
    evergreen = EvergreenCollector(
        db=db,
        transport=httpx.MockTransport(partial_rate_limit_handler),
        max_backoff_seconds=0.01,
    )
    queued_e = await evergreen.collect(limit=20)
    assert queued_e == []  # o/partial-ok already in DB, second query rate-limited without crash

    # SelfHealingWorker stops early on GitHubRateLimitError without incrementing retry_count
    db.upsert_part(
        PartRecord(repo_id="o/p1", url="https://github.com/o/p1", priority="P1", status="PENDING")
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/prov1",
            url="https://github.com/o/prov1",
            status="ANALYZED",
            is_provisional=True,
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/prov2",
            url="https://github.com/o/prov2",
            status="ANALYZED",
            is_provisional=True,
        )
    )

    class _RateLimitPipeline:
        async def analyze(self, repo_id: str, url: str, **kwargs: object) -> PartRecord:
            if repo_id == "o/p1":
                raise GitHubRateLimitError("rate limited", retry_after_seconds=600.0)
            if repo_id == "o/prov1":
                raise RuntimeError("single item transient error")
            updated = PartRecord(
                repo_id=repo_id,
                url=url,
                status="ANALYZED",
                is_provisional=False,
                analyzed_by="gemini-decision-1",
            )
            db.upsert_part(updated)
            return updated

    worker = SelfHealingWorker(db=db, pipeline=_RateLimitPipeline())  # type: ignore[arg-type]
    p_stats = await worker.process_pending_queue(limit=5)
    assert p_stats.retried == 0
    assert p_stats.failed_permanent == 0
    p1_after = db.get_part("o/p1")
    assert p1_after is not None
    assert p1_after.status == "PENDING"
    assert p1_after.retry_count == 0

    h_stats = await worker.heal_provisional_parts(limit=5)
    assert h_stats.checked == 2
    assert h_stats.still_provisional == 1
    assert h_stats.upgraded == 1


async def test_evergreen_collector_round_robin_fair_allocation(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()

    def handler(request: httpx.Request) -> httpx.Response:
        assert int(request.url.params.get("per_page", "0")) >= 50
        q = request.url.params.get("q", "")
        idx = 0
        for i, needle in enumerate(
            ("mcp-server", "llm-agent", "local-llm", "embedded", "spec-driven", "unity-mcp")
        ):
            if needle in q:
                idx = i
                break
        items = [
            {
                "full_name": f"q{idx}/repo-{j}",
                "html_url": f"https://github.com/q{idx}/repo-{j}",
                "default_branch": "main",
                "stargazers_count": 3000 - j,
                "forks_count": 100,
                "language": "Python",
            }
            for j in range(5)
        ]
        if idx in (0, 1):
            items.insert(
                0,
                {
                    "full_name": "shared/mcp-agent",
                    "html_url": "https://github.com/shared/mcp-agent",
                    "default_branch": "main",
                    "stargazers_count": 4000,
                    "forks_count": 200,
                    "language": "Python",
                },
            )
        return httpx.Response(200, json={"items": items})

    evergreen = EvergreenCollector(
        db=db,
        transport=httpx.MockTransport(handler),
        max_backoff_seconds=0.01,
    )
    queued = await evergreen.collect(limit=12)
    assert len(queued) == 12
    assert queued.count("shared/mcp-agent") == 1
    prefixes = {rid.split("/", 1)[0] for rid in queued if rid != "shared/mcp-agent"}
    assert prefixes == {"q0", "q1", "q2", "q3", "q4", "q5"}


async def test_evergreen_collector_round_robin_backfills_when_some_queries_empty(
    tmp_path: Path,
) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "")
        if "mcp-server" in q:
            tag = "q0"
        elif "unity-mcp" in q:
            tag = "q5"
        else:
            return httpx.Response(200, json={"items": []})
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "full_name": f"{tag}/item-{j}",
                        "html_url": f"https://github.com/{tag}/item-{j}",
                        "default_branch": "main",
                        "stargazers_count": 2500,
                        "forks_count": 50,
                        "language": "Python",
                    }
                    for j in range(5)
                ]
            },
        )

    evergreen = EvergreenCollector(
        db=db,
        transport=httpx.MockTransport(handler),
        max_backoff_seconds=0.01,
    )
    queued = await evergreen.collect(limit=8)
    assert len(queued) == 8
    assert sum(1 for r in queued if r.startswith("q0/")) == 4
    assert sum(1 for r in queued if r.startswith("q5/")) == 4


async def test_heal_provisional_uses_resummarize_for_decision1_parts(tmp_path: Path) -> None:
    from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
    from git_my_parts.scorer.self_healing import SelfHealingWorker

    db = CatalogDB(db_path=tmp_path / "heal_resum.db")
    db.initialize()
    scores = RubricScores(
        quality=4.0, performance=4.0, trend=4.0, compatibility=4.0,
        maintenance=4.0, lightness=4.0, future_value=4.0,
        total_score=4.0, confidence=0.9,
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/dec1-sum-fail",
            url="https://github.com/o/dec1-sum-fail",
            status="ANALYZED",
            analyzed_by="gemini-decision-1",
            is_provisional=True,
            static_metrics=StaticMetrics(stars=5000, main_language="Python"),
            scores=scores,
        )
    )
    db.upsert_part(
        PartRecord(
            repo_id="o/lite-prov",
            url="https://github.com/o/lite-prov",
            status="ANALYZED",
            analyzed_by="gemini-3.5-flash-lite",
            is_provisional=True,
            static_metrics=StaticMetrics(stars=5000, main_language="Rust"),
            scores=scores,
        )
    )

    analyzed_calls: list[str] = []
    resummarized_calls: list[str] = []

    class _StubHealPipeline:
        async def analyze(
            self,
            repo_id: str,
            url: str,
            *,
            source_track: str = "manual",
            priority: str = "P0",
        ) -> PartRecord:
            analyzed_calls.append(repo_id)
            updated = PartRecord(
                repo_id=repo_id,
                url=url,
                source_track=source_track,  # type: ignore[arg-type]
                priority=priority,  # type: ignore[arg-type]
                status="ANALYZED",
                analyzed_by="gemini-decision-1",
                is_provisional=False,
                scores=scores,
            )
            db.upsert_part(updated)
            return updated

        async def resummarize(self, repo_id: str) -> PartRecord:
            resummarized_calls.append(repo_id)
            existing = db.get_part(repo_id)
            assert existing is not None
            updated = existing.model_copy(
                update={"one_line_pitch": "한국어 복구 요약", "is_provisional": False}
            )
            db.upsert_part(updated)
            return updated

    worker = SelfHealingWorker(db=db, pipeline=_StubHealPipeline())  # type: ignore[arg-type]
    stats = await worker.heal_provisional_parts(limit=10)
    assert stats.checked == 2
    assert stats.upgraded == 2
    assert resummarized_calls == ["o/dec1-sum-fail"]
    assert analyzed_calls == ["o/lite-prov"]


async def test_heal_resummarizes_non_provisional_summaries_without_markers(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "malformed.db")
    db.initialize()
    scores = RubricScores(
        quality=4.0, performance=4.0, trend=4.0, compatibility=4.0,
        maintenance=4.0, lightness=4.0, future_value=4.0,
        total_score=4.0, confidence=0.9,
    )

    def _part(repo_id: str, problem: str) -> PartRecord:
        return PartRecord(
            repo_id=repo_id,
            url=f"https://github.com/{repo_id}",
            status="ANALYZED",
            analyzed_by="gemini-decision-1",
            is_provisional=False,
            problem_solved=problem,
            static_metrics=StaticMetrics(stars=5000, main_language="Python"),
            scores=scores,
        )

    db.upsert_part(_part("o/bad", "Start here\nHardware\nModels"))
    db.upsert_part(_part("o/legacy", "[언제 쓰나] 구형\n[적용 방식] x\n[기대 결과] y"))
    db.upsert_part(
        _part(
            "o/good",
            "[핵심 동작] 정상\n[주요 특징]\n- 특징\n[언제 쓰나] 시나리오\n[빠른 활용법] `uv run`",
        )
    )
    db.upsert_part(_part("o/unsummarized", ""))

    calls: list[str] = []

    class _Stub:
        async def resummarize(self, repo_id: str) -> PartRecord:
            calls.append(repo_id)
            existing = db.get_part(repo_id)
            assert existing is not None
            updated = existing.model_copy(
                update={
                    "problem_solved": (
                        "[핵심 동작] 복구\n[주요 특징]\n- 복구\n"
                        "[언제 쓰나] 복구\n[빠른 활용법] `uv run`"
                    )
                }
            )
            db.upsert_part(updated)
            return updated

    worker = SelfHealingWorker(db=db, pipeline=_Stub())  # type: ignore[arg-type]
    stats = await worker.heal_provisional_parts(limit=10)
    assert set(calls) == {"o/bad", "o/legacy"}
    assert (stats.checked, stats.upgraded, stats.still_provisional) == (2, 2, 0)
