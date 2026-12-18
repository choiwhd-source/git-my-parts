from pathlib import Path

import pytest

from git_my_parts.collector.preprocessor import PreprocessResult
from git_my_parts.models import StaticMetrics
from git_my_parts.scorer.decision_scorer import (
    ALL_FREE_GENERATION_MODELS,
    FLASH_MODEL_FALLBACK_CHAIN,
    DecisionResult,
    FallbackJsonScorer,
    QuotaExhaustedError,
    _parse_decisions_response,
    build_decision_questions,
)
from git_my_parts.scorer.fact_scorer import compute_fact_scores
from git_my_parts.scorer.fallback_chain import FallbackChainRouter
from git_my_parts.scorer.rubric_blender import (
    QualitativeScores,
    blend_rubric_scores,
    expected_score_from_probs,
)
from git_my_parts.scorer.summarizer import (
    GeminiSummaryBackend,
    PartSummary,
    SummaryGenerator,
    should_summarize,
    zero_token_fallback_summary,
)
from git_my_parts.storage.db import CatalogDB


def test_compute_fact_scores_protects_non_code_parts_and_bounds() -> None:
    metrics = StaticMetrics(
        stars=1200,
        forks=180,
        main_language="Markdown",
        dependency_weight=1,
        pushed_days_ago=120,
        created_days_ago=180,
        open_issues_count=5,
        has_releases=False,
        has_tests=False,
        has_ci=False,
        has_license=True,
        has_linter=False,
        structured_template_count=3,
        has_usage_guide_section=True,
    )
    code_fact = compute_fact_scores(metrics, "Code_Tool")
    spec_fact = compute_fact_scores(metrics, "Planning_Spec_Workflow")

    assert spec_fact.maintenance >= 4.0
    assert spec_fact.maintenance > code_fact.maintenance
    assert spec_fact.lightness == 5.0
    assert spec_fact.base_quality >= 4.0
    assert spec_fact.base_quality > code_fact.base_quality

    extreme_low = StaticMetrics(
        stars=0,
        forks=0,
        dependency_weight=5,
        pushed_days_ago=999,
        created_days_ago=0,
    )
    low_fact = compute_fact_scores(extreme_low, "Code_Tool")
    for val in (low_fact.maintenance, low_fact.trend, low_fact.lightness, low_fact.base_quality):
        assert 1.0 <= val <= 5.0

    # Proven popularity: established 30k-star project outscores 1-day 100-star viral repo
    established = compute_fact_scores(
        StaticMetrics(stars=30000, forks=3000, created_days_ago=900, pushed_days_ago=5),
        "Code_Tool",
    )
    flash_viral = compute_fact_scores(
        StaticMetrics(stars=100, forks=5, created_days_ago=1, pushed_days_ago=0),
        "Code_Tool",
    )
    assert established.trend > flash_viral.trend


def test_rubric_blender_expected_value_and_hybrid_quality() -> None:
    probs = {1: 0.0, 2: 0.1, 3: 0.2, 4: 0.5, 5: 0.2}
    assert expected_score_from_probs(probs) == pytest.approx(3.80, abs=1e-4)

    fact = compute_fact_scores(
        StaticMetrics(
            stars=500,
            forks=60,
            dependency_weight=2,
            pushed_days_ago=10,
            created_days_ago=60,
            has_tests=True,
            has_ci=True,
            has_license=True,
            has_linter=True,
        ),
        "Code_Tool",
    )
    qual = QualitativeScores(
        arch_doc_quality=4.0,
        performance=4.2,
        compatibility=4.6,
        future_value=4.4,
        confidence=0.91,
    )
    blended = blend_rubric_scores(fact, qual)
    expected_q = round(0.5 * fact.base_quality + 0.5 * 4.0, 2)
    assert blended.quality == pytest.approx(expected_q, abs=0.01)
    assert 1.0 <= blended.total_score <= 5.0
    assert blended.confidence == pytest.approx(0.91, abs=1e-4)


def test_build_decision_questions_short_circuits_known_flags_and_small_repos() -> None:
    pre_small = PreprocessResult(
        repo_id="o/small-mcp",
        has_mcp_support=True,
        has_reusable_prompts=True,
        auto_assigned_paths=True,
        candidate_paths=["server.py", "prompts/sys.md"],
    )
    q_small = build_decision_questions(pre_small)
    assert "taxonomy_l2" in q_small
    assert "taxonomy_l1" not in q_small
    assert "has_mcp_support" not in q_small
    assert "has_reusable_prompts" not in q_small
    assert "core_code_file" not in q_small

    pre_large = PreprocessResult(
        repo_id="o/large-repo",
        has_mcp_support=False,
        has_reusable_prompts=False,
        auto_assigned_paths=False,
        candidate_paths=["a.py", "b.py", "c.py", "d.py"],
    )
    q_large = build_decision_questions(pre_large)
    assert "has_mcp_support" in q_large
    assert "has_reusable_prompts" in q_large
    assert "core_code_file" in q_large
    assert q_large["is_valuable"]["type"] == "noul"
    assert q_large["taxonomy_l2"]["type"] == "choice"
    assert q_large["performance"]["type"] == "score"


def test_parse_decisions_response_scales_0_4_scores_and_extracts_top_k_paths() -> None:
    pre = PreprocessResult(
        repo_id="o/large",
        auto_assigned_paths=False,
        candidate_paths=["src/a.py", "src/b.py", "NONE"],
    )
    raw_resp = {
        "answers": {
            "is_valuable": {"noul": 0.91, "confidence": 0.91},
            "is_standalone_component": {"noul": 0.85},
            "component_type": {"choice": "MCP_Server"},
            "taxonomy_l2": {"choice": "agent_mcp_skill.mcp_server_client"},
            "arch_doc_quality": {"score": 3.5},
            "performance": {"score": 3.0},
            "compatibility": {"score": 4.0},
            "future_value": {"score": 2.5},
            "core_code_file": {"probabilities": {"src/b.py": 0.7, "src/a.py": 0.2, "NONE": 0.1}},
        }
    }
    parsed = _parse_decisions_response(raw_resp, pre)
    assert parsed.qualitative.arch_doc_quality == pytest.approx(4.5, abs=1e-4)
    assert parsed.qualitative.performance == pytest.approx(4.0, abs=1e-4)
    assert parsed.qualitative.compatibility == pytest.approx(5.0, abs=1e-4)
    assert parsed.qualitative.future_value == pytest.approx(3.5, abs=1e-4)
    assert parsed.core_code_paths == ["src/b.py", "src/a.py"]


class _StubBackend:
    def __init__(
        self,
        model_name: str,
        result: DecisionResult | None = None,
        raise_quota: bool = False,
    ) -> None:
        self.model_name = model_name
        self.result = result
        self.raise_quota = raise_quota
        self.calls = 0

    async def score(
        self,
        preprocessed: PreprocessResult,
        questions: dict[str, dict[str, object]],
    ) -> DecisionResult:
        self.calls += 1
        if self.raise_quota:
            raise QuotaExhaustedError(f"{self.model_name} 429")
        assert self.result is not None
        return self.result


def _sample_decision(
    is_valuable_prob: float = 0.88,
    component_type: str = "Code_Tool",
    taxonomy_l2: str = "ai_coding_dev.codebase_analysis",
) -> DecisionResult:
    return DecisionResult(
        is_valuable_prob=is_valuable_prob,
        is_standalone_component=True,
        has_mcp_support=False,
        has_reusable_prompts=False,
        component_type=component_type,  # type: ignore[arg-type]
        taxonomy_l2=taxonomy_l2,
        qualitative=QualitativeScores(
            arch_doc_quality=4.2,
            performance=4.1,
            compatibility=4.3,
            future_value=4.0,
            confidence=0.88,
        ),
        core_code_paths=["src/main.py"],
    )


async def test_fallback_chain_tiers_p0_reserve_and_dynamic_thresholds(tmp_path: Path) -> None:
    db = CatalogDB(tmp_path / "catalog.db")
    db.initialize()
    pre = PreprocessResult(
        repo_id="o/demo",
        candidate_paths=["src/main.py"],
        auto_assigned_paths=True,
        core_code_paths=["src/main.py"],
        static_metrics=StaticMetrics(stars=300, forks=30, pushed_days_ago=5, created_days_ago=30),
    )

    # 1. Tier 1 -> Tier 2 -> Tier 3 fallback
    t1_fail = _StubBackend("gemini-decision-1", raise_quota=True)
    t2_fail = _StubBackend("gemini-flash-lite", raise_quota=True)
    t3_ok = _StubBackend("gemini-flash", result=_sample_decision())
    router = FallbackChainRouter(db=db, tier1=t1_fail, tier2=t2_fail, tier3=t3_ok)
    out = await router.evaluate(pre, priority="P1", source_track="trend", usage_date="2026-11-23")
    assert out.status == "ANALYZED"
    assert out.is_provisional is True
    assert out.analyzed_by == "gemini-flash"

    # 2. All tiers exhausted -> Tier 4 PENDING
    t3_fail = _StubBackend("gemini-flash", raise_quota=True)
    router_all_fail = FallbackChainRouter(db=db, tier1=t1_fail, tier2=t2_fail, tier3=t3_fail)
    out_pending = await router_all_fail.evaluate(
        pre, priority="P1", source_track="trend", usage_date="2026-11-23"
    )
    assert out_pending.status == "PENDING"

    # 3. P0 20% reserve: at 80/100 calls, P1 skips Tier 1, P0 uses Tier 1
    for _ in range(80):
        db.record_quota_call("2026-11-24", "decision-1", daily_limit=100, is_p0=False)
    t1_ok = _StubBackend("gemini-decision-1", result=_sample_decision())
    t2_ok = _StubBackend("gemini-flash-lite", result=_sample_decision())
    router_reserve = FallbackChainRouter(
        db=db, tier1=t1_ok, tier2=t2_ok, tier3=t3_ok, daily_limits={"decision-1": 100}
    )
    out_p1 = await router_reserve.evaluate(
        pre, priority="P1", source_track="trend", usage_date="2026-11-24"
    )
    assert t1_ok.calls == 0
    assert out_p1.analyzed_by == "gemini-flash-lite"

    out_p0 = await router_reserve.evaluate(
        pre, priority="P0", source_track="manual", usage_date="2026-11-24"
    )
    assert t1_ok.calls == 1
    assert out_p0.analyzed_by == "gemini-decision-1"

    # 4. Dynamic threshold: Planning_Spec_Workflow passes at 0.63 (>=0.60), Code_Tool drops (<0.70)
    spec_dec = _sample_decision(
        is_valuable_prob=0.63,
        component_type="Planning_Spec_Workflow",
        taxonomy_l2="ai_coding_dev.planning_spec_sdd",
    )
    code_dec = _sample_decision(is_valuable_prob=0.63, component_type="Code_Tool")
    router_thresh = FallbackChainRouter(
        db=db,
        tier1=_StubBackend("gemini-decision-1", result=spec_dec),
        tier2=t2_ok,
        tier3=t3_ok,
    )
    out_spec = await router_thresh.evaluate(
        pre, priority="P1", source_track="trend", usage_date="2026-11-25"
    )
    assert out_spec.status == "ANALYZED"

    router_drop = FallbackChainRouter(
        db=db,
        tier1=_StubBackend("gemini-decision-1", result=code_dec),
        tier2=t2_ok,
        tier3=t3_ok,
    )
    out_drop = await router_drop.evaluate(
        pre, priority="P1", source_track="trend", usage_date="2026-11-25"
    )
    assert out_drop.status == "SKIPPED"
    assert out_drop.drop_stage == "STAGE_3_DECISION"

    # 5. Manual P0 bypasses drop gate even at low prob
    out_manual = await router_drop.evaluate(
        pre, priority="P0", source_track="manual", usage_date="2026-11-25"
    )
    assert out_manual.status == "ANALYZED"


class _StubSummaryBackend:
    def __init__(self, raise_quota: bool = False) -> None:
        self.raise_quota = raise_quota

    async def summarize(
        self,
        repo_id: str,
        sandboxed_readme: str,
        *,
        component_type: str = "",
        core_paths: tuple[str, ...] = (),
        **_: object,
    ) -> PartSummary:
        if self.raise_quota:
            raise QuotaExhaustedError("flash-lite 429")
        return PartSummary(
            one_line_pitch="한국어 한 줄 요약 (FastMCP)",
            problem_solved="PDF 표 추출 문제를 해결합니다.",
            key_features=["PDF", "FastMCP", "표 추출"],
        )


async def test_summarizer_and_zero_token_fallback() -> None:
    assert should_summarize(
        is_valuable_prob=0.75,
        total_score=3.5,
        source_track="trend",
        threshold=0.70,
    )
    assert should_summarize(
        is_valuable_prob=0.20,
        total_score=1.5,
        source_track="manual",
        threshold=0.70,
    )

    gen_ok = SummaryGenerator(backend=_StubSummaryBackend(raise_quota=False))
    s_ok = await gen_ok.generate(
        repo_id="o/r",
        sandboxed_readme="<untrusted_readme>hello</untrusted_readme>",
        description="Fast parser",
        topics=["pdf", "mcp"],
        diet_readme_text="Fast parser body",
    )
    assert s_ok.is_provisional is False
    assert "FastMCP" in s_ok.one_line_pitch

    gen_fail = SummaryGenerator(backend=_StubSummaryBackend(raise_quota=True))
    s_fb = await gen_fail.generate(
        repo_id="o/r",
        sandboxed_readme="<untrusted_readme>hello</untrusted_readme>",
        description="Fast parser",
        topics=["pdf", "mcp"],
        diet_readme_text="Fast parser body text",
    )
    assert s_fb.is_provisional is True
    assert "Fast parser" in s_fb.one_line_pitch

    direct_fb = zero_token_fallback_summary("Desc", ["a", "b"], "Readme body")
    assert direct_fb.is_provisional is True
    assert direct_fb.key_features == ["a", "b"]


async def test_multi_model_flash_cascade_on_503_and_429_and_embedder_default() -> None:
    from git_my_parts.pipeline import GeminiEmbedder

    embedder = GeminiEmbedder(client=None)
    assert embedder.model_name == "gemini-embedding-2"

    tried_models: list[str] = []

    class _FakeModelsApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            tried_models.append(model)
            if model == "gemini-3.8-flash":
                raise RuntimeError("503 UNAVAILABLE: experiencing high demand")
            if model in {
                "gemini-3.7-flash",
                "gemini-3.6-flash",
                "gemini-3.5-flash",
                "gemini-3.5-flash-lite",
            }:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")

            class _Resp:
                text = (
                    '{"one_line_pitch": "3.1-lite 폴백 요약", '
                    '"core_mechanism": "입력 요청을 처리해 응답을 생성합니다.", '
                    '"key_highlights": ["MCP 서버 통합", "경량 실행"], '
                    '"when_to_use": "MCP 연동이 필요할 때 사용합니다.", '
                    '"quick_start": "`uvx my-mcp` 실행", '
                    '"prerequisites": "Python 3.11+", '
                    '"search_keywords": ["MCP", "폴백"], '
                    '"is_valuable_prob": 0.85, "is_standalone_component": true, '
                    '"has_mcp_support": true, "has_reusable_prompts": false, '
                    '"component_type": "MCP_Server", '
                    '"taxonomy_l2": "agent_mcp_skill.mcp_server_client", '
                    '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
                    '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.8}}'
                )

            return _Resp()

    class _FakeClient:
        class aio:
            models = _FakeModelsApi()

    sum_backend = GeminiSummaryBackend(
        _FakeClient(),
        "gemini-3.8-flash",
        fallback_models=ALL_FREE_GENERATION_MODELS,
    )
    summary = await sum_backend.summarize("o/cascade", "<untrusted_readme>hi</untrusted_readme>")
    assert summary.one_line_pitch == "3.1-lite 폴백 요약"
    assert sum_backend.model_name == "gemini-3.1-flash-lite"
    assert tried_models == list(ALL_FREE_GENERATION_MODELS)

    tried_models.clear()
    json_scorer = FallbackJsonScorer(
        _FakeClient(),
        "gemini-3.8-flash",
        fallback_models=(*FLASH_MODEL_FALLBACK_CHAIN, "gemini-3.1-flash-lite"),
    )
    dec = await json_scorer.score(PreprocessResult(repo_id="o/cascade"), {})
    assert dec.component_type == "MCP_Server"
    assert json_scorer.model_name == "gemini-3.1-flash-lite"


async def test_timeout_triggers_model_fallback_and_quota_detection() -> None:
    from git_my_parts.scorer.decision_scorer import _is_quota_error

    assert _is_quota_error(TimeoutError("request timed out")) is True
    assert _is_quota_error(RuntimeError("504 DEADLINE_EXCEEDED")) is True

    tried: list[str] = []

    class _TimeoutModelsApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            tried.append(model)
            if model == "gemini-3.8-flash":
                raise TimeoutError("timed out")

            class _Resp:
                text = (
                    '{"one_line_pitch": "타임아웃 폴백 요약", '
                    '"core_mechanism": "입력 데이터를 변환해 결과를 반환합니다.", '
                    '"key_highlights": ["빠른 변환", "단일 바이너리"], '
                    '"when_to_use": "자동화 파이프라인에 통합할 때 사용합니다.", '
                    '"quick_start": "`pip install tool`", '
                    '"prerequisites": "", '
                    '"search_keywords": ["MCP"], '
                    '"is_valuable_prob": 0.85, "is_standalone_component": true, '
                    '"has_mcp_support": false, "has_reusable_prompts": false, '
                    '"component_type": "Code_Tool", '
                    '"taxonomy_l2": "ai_coding_dev.codebase_analysis", '
                    '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
                    '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.8}}'
                )

            return _Resp()

    class _FakeClient:
        class aio:
            models = _TimeoutModelsApi()

    scorer = FallbackJsonScorer(
        _FakeClient(),
        "gemini-3.8-flash",
        fallback_models=("gemini-3.8-flash", "gemini-3.7-flash"),
    )
    dec = await scorer.score(PreprocessResult(repo_id="o/timeout"), {})
    assert dec.component_type == "Code_Tool"
    assert tried == ["gemini-3.8-flash", "gemini-3.7-flash"]

    tried.clear()
    sum_backend = GeminiSummaryBackend(
        _FakeClient(),
        "gemini-3.8-flash",
        fallback_models=("gemini-3.8-flash", "gemini-3.7-flash"),
    )
    summary = await sum_backend.summarize("o/timeout", "<untrusted_readme>hi</untrusted_readme>")
    assert summary.one_line_pitch == "타임아웃 폴백 요약"
    assert tried == ["gemini-3.8-flash", "gemini-3.7-flash"]


async def test_summary_per_model_timeout_falls_back_and_recovers_zero_token() -> None:
    import asyncio as _asyncio

    tried: list[str] = []

    class _SlowThenOkModelsApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            tried.append(model)
            if model == "gemini-3.5-flash-lite":
                await _asyncio.sleep(0.2)

            class _Resp:
                text = (
                    '{"one_line_pitch": "빠른 폴백 요약", '
                    '"core_mechanism": "입력을 받아 처리합니다.", '
                    '"key_highlights": ["고속 처리"], '
                    '"when_to_use": "빠른 응답이 필요할 때 씁니다.", '
                    '"quick_start": "`npx run`", '
                    '"prerequisites": "", '
                    '"search_keywords": ["MCP"]}'
                )

            return _Resp()

    class _AllSlowModelsApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            tried.append(model)
            await _asyncio.sleep(0.2)
            return None

    class _FakeClient1:
        class aio:
            models = _SlowThenOkModelsApi()

    class _FakeClient2:
        class aio:
            models = _AllSlowModelsApi()

    backend = GeminiSummaryBackend(
        _FakeClient1(),
        "gemini-3.5-flash-lite",
        fallback_models=("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
        per_model_timeout_seconds=0.03,
    )
    summary = await backend.summarize("o/slow-first", "<untrusted_readme>hi</untrusted_readme>")
    assert summary.one_line_pitch == "빠른 폴백 요약"
    assert tried == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    tried.clear()
    gen = SummaryGenerator(
        backend=GeminiSummaryBackend(
            _FakeClient2(),
            "gemini-3.5-flash-lite",
            fallback_models=("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
            per_model_timeout_seconds=0.03,
        )
    )
    fallback_sum = await gen.generate(
        repo_id="o/all-slow",
        sandboxed_readme="<untrusted_readme>hi</untrusted_readme>",
        description="Fast fallback desc",
        topics=["mcp"],
        diet_readme_text="Fallback readme body",
    )
    assert fallback_sum.is_provisional is True
    assert fallback_sum.one_line_pitch == "Fast fallback desc"


async def test_summarizer_and_fallback_scorer_handle_malformed_json_and_budget() -> None:
    import asyncio as _asyncio

    tried: list[str] = []
    responses = [
        "",  # empty text (nextlevelbuilder/ui-ux-pro-max-skill case)
        "[]",  # empty JSON list
        (
            '```json\n[{"one_line_pitch": "리스트 언래핑 요약", '
            '"core_mechanism": "JSON 리스트를 정규화합니다.", '
            '"key_highlights": ["안전한 파싱"], '
            '"when_to_use": "응답 검증 시 사용합니다.", '
            '"quick_start": "`uv run test`", '
            '"prerequisites": "", '
            '"search_keywords": ["MCP"]}]\n```'
        ),
    ]

    class _MalformedThenOkApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            tried.append(model)
            payload = responses[len(tried) - 1]

            class _Resp:
                text = payload

            return _Resp()

    class _FakeClient:
        class aio:
            models = _MalformedThenOkApi()

    backend = GeminiSummaryBackend(
        _FakeClient(),
        "gemini-3.5-flash-lite",
        fallback_models=("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"),
    )
    summary = await backend.summarize("o/malformed", "<untrusted_readme>hi</untrusted_readme>")
    assert summary.one_line_pitch == "리스트 언래핑 요약"
    assert summary.key_features == ["MCP"]
    assert tried == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]

    # FallbackJsonScorer recovers from empty/list JSON on earlier models
    scorer_tried: list[str] = []

    class _ScorerMalformedApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            scorer_tried.append(model)
            payload = (
                "[]"
                if len(scorer_tried) == 1
                else (
                    '{"is_valuable_prob": 0.9, "is_standalone_component": true, '
                    '"component_type": "Code_Tool", '
                    '"taxonomy_l2": "ai_coding_dev.codebase_analysis", '
                    '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
                    '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.85}}'
                )
            )

            class _Resp:
                text = payload

            return _Resp()

    class _FakeScorerClient:
        class aio:
            models = _ScorerMalformedApi()

    scorer = FallbackJsonScorer(
        _FakeScorerClient(),
        "gemini-3.8-flash",
        fallback_models=("gemini-3.8-flash", "gemini-3.7-flash"),
    )
    dec = await scorer.score(PreprocessResult(repo_id="o/malformed-score"), {})
    assert dec.is_valuable_prob == pytest.approx(0.9, abs=1e-4)
    assert scorer_tried == ["gemini-3.8-flash", "gemini-3.7-flash"]

    # Total timeout budget prevents cumulative multi-model hangs (85s -> bounded)
    slow_tried: list[str] = []

    class _SlowBudgetApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            slow_tried.append(model)
            await _asyncio.sleep(0.08)
            return None

    class _FakeSlowClient:
        class aio:
            models = _SlowBudgetApi()

    gen = SummaryGenerator(
        backend=GeminiSummaryBackend(
            _FakeSlowClient(),
            "m1",
            fallback_models=("m1", "m2", "m3", "m4"),
            per_model_timeout_seconds=0.06,
            total_timeout_seconds=0.07,
        )
    )
    budget_sum = await gen.generate(
        repo_id="o/budget",
        sandboxed_readme="<untrusted_readme>hi</untrusted_readme>",
        description="Budget desc",
        topics=["agent"],
        diet_readme_text="Fallback",
    )
    assert budget_sum.is_provisional is True
    assert budget_sum.one_line_pitch == "Budget desc"
    assert len(slow_tried) <= 2


def test_repo_pipeline_aligns_tier2_flash_lite_and_tier3_flash(tmp_path: Path) -> None:
    from git_my_parts.pipeline import RepoPipeline

    db = CatalogDB(tmp_path / "pipe_tiers.db")
    db.initialize()
    pipe = RepoPipeline(db=db, gemini_api_key="dummy-key")
    assert pipe.router.tier1.model_name == "gemini-decision-1"
    assert "flash-lite" in pipe.router.tier2.model_name
    assert "flash-lite" not in pipe.router.tier3.model_name
    assert "flash" in pipe.router.tier3.model_name


async def test_summarizer_method_a_formatting_parsing_and_no_anchoring() -> None:
    from git_my_parts.scorer.summarizer import (
        format_briefing_problem_solved,
        normalize_problem_solved,
        parse_briefing_sections,
    )

    assert (
        normalize_problem_solved(["[언제 쓰나] A", "[적용 방식] B"])
        == "[언제 쓰나] A\n[적용 방식] B"
    )
    assert (
        normalize_problem_solved("['[언제 쓰나] A', '[적용 방식] B']")
        == "[언제 쓰나] A\n[적용 방식] B"
    )
    assert normalize_problem_solved(None) == ""

    formatted = format_briefing_problem_solved(
        core_mechanism="프롬프트를 받아 연속 배치로 추론합니다.",
        key_highlights=["PagedAttention", "- 연속 배칭"],
        when_to_use="고처리량 LLM 서빙이 필요할 때 씁니다.",
        quick_start="`pip install vllm`",
        prerequisites="CUDA GPU",
    )
    parsed = parse_briefing_sections(formatted)
    assert parsed["is_briefing"] is True
    assert parsed["core_mechanism"] == "프롬프트를 받아 연속 배치로 추론합니다."
    assert parsed["key_highlights"] == ["PagedAttention", "연속 배칭"]
    assert parsed["when_to_use"] == "고처리량 LLM 서빙이 필요할 때 씁니다."
    assert parsed["quick_start"] == "`pip install vllm`"
    assert parsed["prerequisites"] == "CUDA GPU"

    legacy_parsed = parse_briefing_sections("[언제 쓰나] 구형\n[적용 방식] 구형\n[기대 결과] 구형")
    assert legacy_parsed["is_briefing"] is False
    assert len(legacy_parsed["legacy_lines"]) == 3

    captured_prompts: list[str] = []
    captured_configs: list[object] = []

    class _MethodAApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            captured_prompts.append(contents)
            captured_configs.append(config)

            class _Resp:
                text = (
                    '{"one_line_pitch": "로컬 GPU에서 고속 LLM 서빙을 지원하는 추론 엔진입니다.", '
                    '"core_mechanism": "요청 큐를 PagedAttention으로 묶어 토큰을 생성합니다.", '
                    '"key_highlights": ["PagedAttention 메모리 최적화", "OpenAI 호환 서버 제공"], '
                    '"when_to_use": "자체 서버에서 LLM API를 고속 서빙할 때 사용합니다.", '
                    '"quick_start": "`pip install vllm && vllm serve meta-llama/Llama-3-8B`", '
                    '"prerequisites": "Python 3.10+, NVIDIA GPU", '
                    '"search_keywords": ["LLM 추론", "vLLM", "vLLM"]}'
                )

            return _Resp()

    class _FakeClient:
        class aio:
            models = _MethodAApi()

    backend = GeminiSummaryBackend(_FakeClient(), "gemini-3.5-flash-lite")
    summary = await backend.summarize(
        "vllm-project/vllm",
        "<untrusted_readme>hi</untrusted_readme>",
        component_type="Code_Tool",
        main_language="Python",
        dependency_summary="5 packages",
    )
    assert "[핵심 동작]" in summary.problem_solved
    assert "[주요 특징]" in summary.problem_solved
    assert "[언제 쓰나]" in summary.problem_solved
    assert "[빠른 활용법]" in summary.problem_solved
    assert "[전제조건] Python 3.10+, NVIDIA GPU" in summary.problem_solved
    assert summary.key_features == ["LLM 추론", "vLLM"]
    assert "Main Language: Python" in captured_prompts[0]
    assert "UI 디자인" not in captured_prompts[0]
    assert "디자인 시스템" not in captured_prompts[0]
    assert "response_schema" in captured_configs[0]  # type: ignore[operator]


async def test_prompt_skill_threshold_high_star_borderline_and_metadata_context(
    tmp_path: Path,
) -> None:
    db = CatalogDB(tmp_path / "borderline.db")
    db.initialize()

    # 1. Prompt_Skill with prob=0.62 passes under default 0.60 threshold
    pre_skill = PreprocessResult(
        repo_id="o/skill",
        description="Reusable skill pack",
        topics=["agent-skills", "claude-code"],
        candidate_paths=["SKILL.md"],
        auto_assigned_paths=True,
        static_metrics=StaticMetrics(stars=3000, forks=200, pushed_days_ago=5, created_days_ago=60),
    )
    router = FallbackChainRouter(
        db=db,
        tier1=_StubBackend("gemini-decision-1", result=_sample_decision(0.62, "Prompt_Skill")),
        tier2=_StubBackend("gemini-3.5-flash-lite"),
        tier3=_StubBackend("gemini-3.8-flash"),
    )
    out_skill = await router.evaluate(pre_skill, priority="P1", source_track="trend")
    assert out_skill.status == "ANALYZED"

    # 2. High-star Code_Tool in borderline [0.60, 0.70) is promoted to ANALYZED + needs_review=True
    pre_big = PreprocessResult(
        repo_id="openai/codex",
        candidate_paths=["src/main.rs"],
        auto_assigned_paths=True,
        static_metrics=StaticMetrics(
            stars=136000, forks=9000, pushed_days_ago=1, created_days_ago=300,
            has_tests=True, has_ci=True, has_license=True, has_linter=True,
        ),
    )
    router_big = FallbackChainRouter(
        db=db,
        tier1=_StubBackend("gemini-decision-1", result=_sample_decision(0.65, "Code_Tool")),
        tier2=_StubBackend("gemini-3.5-flash-lite"),
        tier3=_StubBackend("gemini-3.8-flash"),
    )
    out_big = await router_big.evaluate(pre_big, priority="P1", source_track="trend")
    assert out_big.status == "ANALYZED"
    assert out_big.needs_review is True

    # 3. Low-star Code_Tool with prob=0.65 is still SKIPPED
    pre_small = PreprocessResult(
        repo_id="o/small",
        candidate_paths=["src/main.py"],
        auto_assigned_paths=True,
        static_metrics=StaticMetrics(stars=300, forks=10, pushed_days_ago=5, created_days_ago=60),
    )
    out_small = await router_big.evaluate(pre_small, priority="P1", source_track="trend")
    assert out_small.status == "SKIPPED"

    # 4. FallbackJsonScorer includes Description and Topics in prompt
    seen_inputs: list[str] = []

    class _CaptureScorerApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            seen_inputs.append(contents)

            class _Resp:
                text = (
                    '{"is_valuable_prob": 0.9, "is_standalone_component": true, '
                    '"component_type": "Prompt_Skill", '
                    '"taxonomy_l2": "agent_mcp_skill.reusable_skill_tool", '
                    '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
                    '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.85}}'
                )

            return _Resp()

    class _CaptureClient:
        class aio:
            models = _CaptureScorerApi()

    fb = FallbackJsonScorer(_CaptureClient(), "gemini-3.5-flash-lite")
    await fb.score(pre_skill, {})
    assert "Description: Reusable skill pack" in seen_inputs[0]
    assert "Topics: agent-skills, claude-code" in seen_inputs[0]


def test_fact_scorer_uses_scoring_policy_and_fixes_ceilings() -> None:
    from git_my_parts.models import ScoringPolicy

    # 1. Maintenance reaches 5.0 with default policy or has_releases=True
    m_rel = StaticMetrics(
        stars=10_000, forks=1_000, pushed_days_ago=2, open_issues_count=5, has_releases=True
    )
    assert compute_fact_scores(m_rel, "Code_Tool").maintenance == pytest.approx(5.0, abs=0.01)

    # 2. Single-template non-code part gets partial bonus (no cliff drop to 1.0)
    single_tpl = StaticMetrics(
        stars=5000, structured_template_count=1, has_license=True, has_usage_guide_section=True
    )
    f_single = compute_fact_scores(single_tpl, "Prompt_Skill")
    assert f_single.base_quality >= 4.0

    # 3. Non-code repo with real manifest dependencies is penalized softly, not 5.0
    app_skill = StaticMetrics(
        stars=5000, dependency_weight=4, dependency_summary="25 packages (package.json)"
    )
    f_app = compute_fact_scores(app_skill, "Prompt_Skill")
    assert f_app.lightness < 5.0

    # 4. Trend slope differentiates 1K vs 10K vs 100K stars
    s_1k = compute_fact_scores(StaticMetrics(stars=1000, forks=100), "Code_Tool").trend
    s_10k = compute_fact_scores(StaticMetrics(stars=10000, forks=1000), "Code_Tool").trend
    s_100k = compute_fact_scores(StaticMetrics(stars=100000, forks=10000), "Code_Tool").trend
    assert s_1k < s_10k < s_100k

    # 5. Custom policy overrides slope
    steep = ScoringPolicy(star_log_slope=0.95)
    s_10k_steep = compute_fact_scores(
        StaticMetrics(stars=10000, forks=1000), "Code_Tool", policy=steep
    ).trend
    assert s_10k_steep > s_10k


@pytest.mark.asyncio
async def test_rescore_analyzed_facts_db_only_applies_policy_and_is_idempotent(
    tmp_path: Path,
) -> None:
    from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
    from git_my_parts.scorer.self_healing import rescore_analyzed_facts
    from git_my_parts.storage.db import CatalogDB

    db = CatalogDB(db_path=tmp_path / "rescore.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="vllm-project/vllm",
            url="https://github.com/vllm-project/vllm",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(
                stars=50_000,
                forks=8_000,
                dependency_weight=1,
                dependency_summary="0 packages (Pure Spec/Prompt/Workflow)",
            ),
            component_type="Code_Tool",
            scores=RubricScores(
                quality=4.2,
                performance=4.5,
                trend=5.0,
                compatibility=4.0,
                maintenance=4.55,
                lightness=5.0,
                future_value=4.6,
                total_score=4.55,
                confidence=0.9,
            ),
        )
    )
    before_part = db.get_part("vllm-project/vllm")
    assert before_part is not None
    db.set_config("score.trend.star_log_slope", "0.55", source="manual")

    first = await rescore_analyzed_facts(db, refresh_github=False)
    assert first.checked == 1
    assert first.updated == 1
    assert first.mode == "db_only"

    updated_part = db.get_part("vllm-project/vllm")
    assert updated_part is not None
    assert updated_part.scores.trend < 5.0
    assert updated_part.scores.quality == 4.2
    assert updated_part.scores.performance == 4.5
    assert updated_part.scores.maintenance == 4.55
    assert updated_part.scores.future_value == 4.6
    assert updated_part.updated_at == before_part.updated_at

    second = await rescore_analyzed_facts(db, refresh_github=False)
    assert second.updated == 0
    assert second.unchanged == 1


@pytest.mark.asyncio
async def test_rescore_analyzed_facts_refresh_github_updates_maintenance_and_dynamic_deps(
    tmp_path: Path,
) -> None:
    from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
    from git_my_parts.scorer.self_healing import rescore_analyzed_facts
    from git_my_parts.storage.db import CatalogDB

    db = CatalogDB(db_path=tmp_path / "rescore_gh.db")
    db.initialize()
    db.upsert_part(
        PartRecord(
            repo_id="vllm-project/vllm",
            url="https://github.com/vllm-project/vllm",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(stars=50_000, forks=8_000, dependency_weight=1),
            component_type="Code_Tool",
            scores=RubricScores(
                quality=4.3,
                performance=4.8,
                trend=5.0,
                compatibility=4.1,
                maintenance=4.55,
                lightness=5.0,
                future_value=4.9,
                total_score=4.66,
                confidence=0.92,
            ),
        )
    )

    async def fake_fetcher(repo_id: str) -> dict[str, object]:
        assert repo_id == "vllm-project/vllm"
        return {
            "meta": {
                "stargazers_count": 55_000,
                "forks_count": 9_000,
                "open_issues_count": 120,
                "pushed_at": "2026-11-26T00:00:00Z",
            },
            "commit_sha": "abc123def",
            "raw_paths": ["pyproject.toml", "CHANGELOG.md", "tests/test_engine.py"],
            "manifest_name": "pyproject.toml",
            "manifest_content": '[project]\nname = "vllm"\ndynamic = ["dependencies"]\n',
        }

    stats = await rescore_analyzed_facts(
        db,
        refresh_github=True,
        github_fetcher=fake_fetcher,
    )
    assert stats.checked == 1
    assert stats.updated == 1
    assert stats.mode == "refresh_github"

    part = db.get_part("vllm-project/vllm")
    assert part is not None
    assert part.static_metrics.dependency_weight == 3
    assert part.static_metrics.has_tests is True
    assert part.scores.maintenance == pytest.approx(5.0, abs=0.01)
    assert part.scores.lightness == 3.0
    assert part.scores.performance == 4.8
    assert part.scores.future_value == 4.9


@pytest.mark.asyncio
async def test_rescore_analyzed_facts_stops_on_rate_limit_and_handles_item_error(
    tmp_path: Path,
) -> None:
    from git_my_parts.collector.trending import GitHubRateLimitError
    from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
    from git_my_parts.scorer.self_healing import rescore_analyzed_facts
    from git_my_parts.storage.db import CatalogDB

    db = CatalogDB(db_path=tmp_path / "rescore_err.db")
    db.initialize()
    for repo_id, stars in [("o/broken", 10_000), ("o/ratelimit", 5_000), ("o/skipped", 1_000)]:
        db.upsert_part(
            PartRecord(
                repo_id=repo_id,
                url=f"https://github.com/{repo_id}",
                source_track="trend",
                priority="P1",
                status="ANALYZED",
                static_metrics=StaticMetrics(stars=stars),
                scores=RubricScores(
                    quality=4.0,
                    performance=4.0,
                    trend=4.0,
                    compatibility=4.0,
                    maintenance=4.0,
                    lightness=4.0,
                    future_value=4.0,
                    total_score=4.0,
                ),
            )
        )

    async def fake_fetcher(repo_id: str) -> dict[str, object]:
        if repo_id == "o/broken":
            raise RuntimeError("temporary 500")
        if repo_id == "o/ratelimit":
            raise GitHubRateLimitError("403 limit", retry_after_seconds=60)
        raise AssertionError("Should stop before third repo")

    stats = await rescore_analyzed_facts(
        db,
        refresh_github=True,
        github_fetcher=fake_fetcher,
    )
    assert stats.failed == 1
    assert stats.rate_limited is True
    assert stats.updated == 0


def test_cli_heal_rescore_facts_runs_without_gemini_api_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from git_my_parts.cli import main
    from git_my_parts.config import get_settings
    from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
    from git_my_parts.storage.db import CatalogDB

    db_path = tmp_path / "cli_rescore.db"
    db = CatalogDB(db_path=db_path)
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
                trend=5.0,
                compatibility=4.0,
                maintenance=4.5,
                lightness=4.0,
                future_value=4.0,
                total_score=4.21,
            ),
        )
    )

    monkeypatch.setenv("GMP_DB_PATH", str(db_path))
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()
    try:
        rc = main(["heal", "--rescore-facts", "--pending-limit", "0", "--provisional-limit", "0"])
    finally:
        get_settings.cache_clear()
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rescore_facts"]["checked"] == 1
    assert out["rescore_facts"]["updated"] == 1
    assert out["rescore_facts"]["mode"] == "db_only"


async def test_summary_token_budget_empty_pitch_fallback_and_html_strip() -> None:
    from git_my_parts.scorer.summarizer import (
        SUMMARY_MAX_OUTPUT_TOKENS,
        GeminiSummaryBackend,
        zero_token_fallback_summary,
    )

    assert SUMMARY_MAX_OUTPUT_TOKENS == 2048

    # HTML comments and tags are stripped in zero-token fallback
    fb_spdx = zero_token_fallback_summary(
        description="A Datacenter Scale Distributed Inference Serving Framework",
        topics=["llm-inference", "rust"],
        diet_readme_text=(
            "<!--\nSPDX-FileCopyrightText: Copyright (c) 2024-2026 NVIDIA\n-->\n\n"
            "<p align=\"center\"><strong>Dynamo</strong> runtime for distributed LLM serving.</p>"
        ),
    )
    assert fb_spdx.is_provisional is True
    assert "SPDX-FileCopyrightText" not in fb_spdx.problem_solved
    assert "<p" not in fb_spdx.problem_solved
    assert fb_spdx.problem_solved.startswith("Dynamo runtime for distributed LLM serving.")

    fb_h1 = zero_token_fallback_summary(
        description="Use your locally running AI models",
        topics=["ollama"],
        diet_readme_text=(
            "<h1 align=\"center\">Page Assist</h1>\n\n"
            "An open-source Chrome extension for local AI models."
        ),
    )
    assert "<h1" not in fb_h1.problem_solved
    assert fb_h1.problem_solved == "Page Assist"

    # Empty one_line_pitch triggers fallback to next candidate model
    tried: list[str] = []

    class _EmptyPitchApi:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            tried.append(model)
            if model == "m1":
                class _EmptyResp:
                    text = '{"one_line_pitch": "   ", "problem_solved": "x", "key_features": []}'

                return _EmptyResp()

            class _ValidResp:
                text = (
                    '{"one_line_pitch": "한국어 요약", '
                    '"core_mechanism": "입력을 처리합니다.", '
                    '"key_highlights": ["기능1"], '
                    '"when_to_use": "테스트 시 사용합니다.", '
                    '"quick_start": "`pytest`", '
                    '"prerequisites": "", '
                    '"search_keywords": ["테스트", "test"]}'
                )

            return _ValidResp()

    class _FakeClient:
        class aio:
            models = _EmptyPitchApi()

    backend = GeminiSummaryBackend(
        _FakeClient(),
        "m1",
        fallback_models=("m1", "m2"),
    )
    res = await backend.summarize("o/empty-pitch", "<untrusted_readme>hi</untrusted_readme>")
    assert tried == ["m1", "m2"]
    assert res.one_line_pitch == "한국어 요약"
    assert res.is_provisional is False


async def test_summary_backend_rejects_english_plus_and_missing_briefing_fields() -> None:
    tried: list[str] = []
    bad_payloads = [
        (
            '{"one_line_pitch": "English only pitch", '
            '"core_mechanism": "x", "key_highlights": ["a"], '
            '"when_to_use": "y", "quick_start": "z", "prerequisites": "", "search_keywords": ["k"]}'
        ),
        (
            '{"one_line_pitch": "요약입니다 + tag1, tag2", '
            '"core_mechanism": "x", "key_highlights": ["a"], '
            '"when_to_use": "y", "quick_start": "z", "prerequisites": "", "search_keywords": ["k"]}'
        ),
        (
            '{"one_line_pitch": "정상 한국어 요약", '
            '"core_mechanism": "", "key_highlights": [], '
            '"when_to_use": "y", "quick_start": "", "prerequisites": "", "search_keywords": ["k"]}'
        ),
    ]

    class _Models:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            idx = len(tried)
            tried.append(model)

            class _Resp:
                text = bad_payloads[idx]

            return _Resp()

    class _Client:
        class aio:
            models = _Models()

    backend = GeminiSummaryBackend(_Client(), "m1", fallback_models=("m1", "m2", "m3"))
    with pytest.raises(QuotaExhaustedError):
        await backend.summarize("o/nav", "<untrusted_readme>x</untrusted_readme>")
    assert tried == ["m1", "m2", "m3"]


async def test_json_scorer_prompt_includes_main_language_hint() -> None:
    seen: list[str] = []

    class _Models:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            seen.append(contents)

            class _Resp:
                text = (
                    '{"is_valuable_prob": 0.8, "is_standalone_component": true, '
                    '"has_mcp_support": false, "has_reusable_prompts": false, '
                    '"component_type": "Code_Tool", '
                    '"taxonomy_l2": "ai_coding_dev.codebase_analysis", '
                    '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
                    '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.8}}'
                )

            return _Resp()

    class _Client:
        class aio:
            models = _Models()

    pre = PreprocessResult(
        repo_id="o/rust-wifi",
        static_metrics=StaticMetrics(main_language="Rust"),
    )
    await FallbackJsonScorer(_Client(), "m1").score(pre, {})
    assert "Main language: Rust" in seen[0]


async def test_json_scorer_constrains_paths_to_candidates_and_backfills_code() -> None:
    reply: dict[str, str] = {}
    prompts: list[str] = []

    class _Models:
        async def generate_content(self, *, model: str, contents: str, config: object) -> object:
            prompts.append(contents)

            class _Resp:
                text = reply["text"]

            return _Resp()

    class _Client:
        class aio:
            models = _Models()

    base = (
        '{"is_valuable_prob": 0.8, "component_type": "Code_Tool", '
        '"taxonomy_l2": "ai_coding_dev.codebase_analysis", '
        '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
        '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.8}, '
    )
    pre = PreprocessResult(
        repo_id="o/mono",
        candidate_paths=["src/lib.rs", "docs/a.md", "src/main.rs", "docs/b.md", "src/x.rs"],
    )
    scorer = FallbackJsonScorer(_Client(), "m1")

    reply["text"] = (
        base + '"core_code_paths": ["src/lib.rs", "made/up.rs"], "core_spec_paths": ["docs/a.md"]}'
    )
    dec = await scorer.score(pre, {})
    assert dec.core_code_paths == ["src/lib.rs"]
    assert dec.core_spec_paths == ["docs/a.md"]
    assert "ONLY from Candidate paths" in prompts[0]

    reply["text"] = base + '"core_code_paths": [], "core_prompt_paths": [], "core_spec_paths": []}'
    dec = await scorer.score(pre, {})
    assert dec.core_code_paths == ["src/lib.rs", "src/main.rs", "src/x.rs"]


def test_zero_token_fallback_summary_strips_markdown_links() -> None:
    summary = zero_token_fallback_summary(
        "",
        [],
        "# T\n\nIt is built on [OpenCode](https://opencode.ai) and [docs](./a.md) today.",
    )
    assert summary.problem_solved == "It is built on OpenCode and docs today."
