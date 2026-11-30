"""Monthly Self-Audit engine: zero-token 4-dimension SQL aggregation + AI advisor."""

import json
from collections import Counter
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import RUBRIC_KEYS, TAXONOMY_L2_LABELS, TAXONOMY_L2_TO_L1
from git_my_parts.scorer.decision_scorer import (
    ALL_FREE_GENERATION_MODELS,
    QuotaExhaustedError,
    _is_quota_error,
)
from git_my_parts.storage.db import CatalogDB

TAXONOMY_UNDERPOPULATED_MAX = 2
TAXONOMY_OVERPOPULATED_MIN = 35
TAXONOMY_OVERPOPULATED_SHARE = 0.25
TAXONOMY_OVERPOPULATED_MIN_SAMPLE = 10


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class AuditMetrics(_FrozenModel):
    """Zero-token SQL aggregate statistics across catalog, missed logs, and reviews."""

    total_analyzed: int = 0
    used_or_adopted_count: int = 0
    keyword_blind_spots: list[dict[str, Any]] = Field(default_factory=list)
    false_negative_counts: dict[str, int] = Field(default_factory=dict)
    taxonomy_coverage: list[dict[str, Any]] = Field(default_factory=list)
    unmapped_taxonomy_count: int = 0
    usage_roi_profile: dict[str, dict[str, float]] = Field(default_factory=dict)
    feedback_tag_counts: dict[str, int] = Field(default_factory=dict)


class AuditReport(_FrozenModel):
    """Final audit report combining factual metrics and actionable recommendations."""

    metrics: AuditMetrics
    recommendations: list[str]
    used_ai: bool = False


class AuditAdvisorBackend(Protocol):
    """Protocol for optional LLM audit recommendation generator."""

    async def advise(self, metrics: AuditMetrics) -> list[str]:
        """Return concise Korean improvement recommendations from AuditMetrics."""
        ...


def collect_audit_metrics(db: CatalogDB) -> AuditMetrics:
    """Aggregate the 4 core self-audit metrics and review tags using zero AI tokens."""
    with db.connect() as conn:
        active_kws = {
            str(r["keyword"]).lower()
            for r in conn.execute("SELECT keyword FROM dynamic_keywords").fetchall()
        }

        # 1. Keyword blind spot Top 5
        topic_counts: Counter[str] = Counter()
        kw_rows = conn.execute(
            """
            SELECT repo_topics_json FROM missed_viral_logs
            WHERE miss_category = 'KEYWORD_BLIND_SPOT' AND status = 'OPEN'
            """
        ).fetchall()
        for row in kw_rows:
            for topic in json.loads(row["repo_topics_json"]):
                t_norm = str(topic).strip().lower()
                if t_norm and t_norm not in active_kws:
                    topic_counts[t_norm] += 1
        blind_spots = [
            {"keyword": kw, "count": cnt} for kw, cnt in topic_counts.most_common(5)
        ]

        # 2. False negative distribution
        fn_counts: dict[str, int] = {}
        fn_rows = conn.execute(
            """
            SELECT miss_category, COUNT(*) AS cnt
            FROM missed_viral_logs
            WHERE miss_category IN ('STAGE_2_FALSE_NEGATIVE', 'STAGE_3_FALSE_NEGATIVE')
              AND status = 'OPEN'
            GROUP BY miss_category
            """
        ).fetchall()
        for row in fn_rows:
            fn_counts[str(row["miss_category"])] = int(row["cnt"])

        # 3. Taxonomy coverage across all 21 canonical L2 codes
        tax_rows = conn.execute(
            """
            SELECT taxonomy_l2,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN total_score >= 4.0 THEN 1 ELSE 0 END) AS high_cnt
            FROM parts_catalog
            WHERE status = 'ANALYZED'
            GROUP BY taxonomy_l2
            """
        ).fetchall()
        tax_map = {
            str(r["taxonomy_l2"]): (int(r["cnt"]), int(r["high_cnt"] or 0))
            for r in tax_rows
        }
        total_for_share = sum(cnt for cnt, _ in tax_map.values())
        unmapped_taxonomy_count = sum(
            cnt for code, (cnt, _) in tax_map.items() if code not in TAXONOMY_L2_TO_L1
        )
        taxonomy_coverage = []
        for code in TAXONOMY_L2_TO_L1:
            cnt, high_cnt = tax_map.get(code, (0, 0))
            dist_status, share_pct, action_hint = _classify_taxonomy_distribution(
                cnt, total_for_share
            )
            taxonomy_coverage.append(
                {
                    "taxonomy_l2": code,
                    "taxonomy_l1": TAXONOMY_L2_TO_L1[code],
                    "label": TAXONOMY_L2_LABELS[code],
                    "analyzed_count": cnt,
                    "high_score_count": high_cnt,
                    "share_pct": share_pct,
                    "distribution_status": dist_status,
                    "action_hint": action_hint,
                }
            )

        # 4. Usage ROI profile (used or highly rated ADOPTED vs overall ANALYZED)
        analyzed_rows = conn.execute(
            """
            SELECT use_count, adoption_status, user_rating,
                   score_quality, score_performance, score_trend, score_compatibility,
                   score_maintenance, score_lightness, score_future_value
            FROM parts_catalog
            WHERE status = 'ANALYZED'
            """
        ).fetchall()

        used_rows = [
            r
            for r in analyzed_rows
            if int(r["use_count"] or 0) > 0
            or (
                r["adoption_status"] == "ADOPTED"
                and r["user_rating"] is not None
                and float(r["user_rating"]) >= 4.0
            )
        ]

        overall_avg = _avg_rubric_profile(analyzed_rows)
        used_avg = _avg_rubric_profile(used_rows)

        # 5. Review feedback tags
        tag_counts: Counter[str] = Counter()
        rev_rows = conn.execute("SELECT feedback_tags_json FROM part_reviews").fetchall()
        for row in rev_rows:
            for tag in json.loads(row["feedback_tags_json"]):
                if str(tag).strip():
                    tag_counts[str(tag).strip()] += 1

    return AuditMetrics(
        total_analyzed=len(analyzed_rows),
        used_or_adopted_count=len(used_rows),
        keyword_blind_spots=blind_spots,
        false_negative_counts=fn_counts,
        taxonomy_coverage=taxonomy_coverage,
        unmapped_taxonomy_count=unmapped_taxonomy_count,
        usage_roi_profile={"overall_avg": overall_avg, "used_avg": used_avg},
        feedback_tag_counts=dict(tag_counts),
    )


def _classify_taxonomy_distribution(cnt: int, total_analyzed: int) -> tuple[str, float, str]:
    share_pct = round((cnt / total_analyzed) * 100.0, 1) if total_analyzed > 0 else 0.0
    if cnt == 0:
        return "EMPTY", share_pct, "수집 공백 (키워드 보강)"
    if cnt >= TAXONOMY_OVERPOPULATED_MIN or (
        total_analyzed >= TAXONOMY_OVERPOPULATED_MIN_SAMPLE
        and (cnt / total_analyzed) >= TAXONOMY_OVERPOPULATED_SHARE
    ):
        return "OVERPOPULATED", share_pct, "과밀집 (세분화 검토)"
    if cnt <= TAXONOMY_UNDERPOPULATED_MAX:
        return "UNDERPOPULATED", share_pct, "과소 (통폐합·보강 검토)"
    return "BALANCED", share_pct, "적정"


def _avg_rubric_profile(rows: list[Any]) -> dict[str, float]:
    if not rows:
        return {key: 0.0 for key in RUBRIC_KEYS}
    n = len(rows)
    return {
        key: round(sum(float(r[f"score_{key}"]) for r in rows) / n, 2)
        for key in RUBRIC_KEYS
    }


def deterministic_fallback_recommendations(metrics: AuditMetrics) -> list[str]:
    """Generate actionable zero-token recommendations from AuditMetrics."""
    recs: list[str] = []
    if metrics.keyword_blind_spots:
        top_kws = ", ".join(item["keyword"] for item in metrics.keyword_blind_spots[:3])
        recs.append(f"신규 수집 키워드 후보 추가 권장: {top_kws}")

    fn_s3 = metrics.false_negative_counts.get("STAGE_3_FALSE_NEGATIVE", 0)
    if fn_s3 > 0:
        recs.append(
            f"Stage 3 과잉 차단 {fn_s3}건 발생: 유형별 threshold.is_valuable.* 완화를 검토하세요."
        )

    empty_cats = [c["label"] for c in metrics.taxonomy_coverage if c["analyzed_count"] == 0]
    if empty_cats:
        recs.append(
            f"미수집 분류 공백 {len(empty_cats)}개 (예: {', '.join(empty_cats[:3])})"
        )

    over_cats = [
        c["label"]
        for c in metrics.taxonomy_coverage
        if c.get("distribution_status") == "OVERPOPULATED"
    ]
    if over_cats:
        recs.append(
            f"소분류 과밀집 {len(over_cats)}개({', '.join(over_cats[:3])}): "
            "세부 기능 단위로 소분류 분할(Split)을 검토하세요."
        )

    under_cats = [
        c["label"]
        for c in metrics.taxonomy_coverage
        if c.get("distribution_status") == "UNDERPOPULATED"
    ]
    if under_cats and metrics.total_analyzed >= 20:
        recs.append(
            f"과소 소분류(1~2건) {len(under_cats)}개: "
            "인접 분류 통폐합(Merge) 또는 시드 키워드 보강을 검토하세요."
        )

    if metrics.unmapped_taxonomy_count > 0:
        recs.append(
            f"표준 21개 소분류 외 미분류(Unmapped) {metrics.unmapped_taxonomy_count}건 감지: "
            "분류 매핑 정비를 권장합니다."
        )

    if metrics.used_or_adopted_count > 0:
        used_avg = metrics.usage_roi_profile.get("used_avg", {})
        overall_avg = metrics.usage_roi_profile.get("overall_avg", {})
        diffs = sorted(
            ((k, used_avg.get(k, 0.0) - overall_avg.get(k, 0.0)) for k in RUBRIC_KEYS),
            key=lambda x: x[1],
            reverse=True,
        )
        top_dim, top_diff = diffs[0]
        if top_diff > 0.2:
            recs.append(
                f"실사용 부품이 '{top_dim}' 지표에서 +{top_diff:.2f}점 높음: 검색 가중치 상향 권장."
            )

    if not recs:
        recs.append("현재 수집·채점·검색 균형이 양호합니다.")
    return recs


class GeminiAuditAdvisor:
    """Gemini Flash advisor generating monthly self-audit suggestions with 6-model cascade."""

    def __init__(
        self,
        client: Any,
        model_name: str = "gemini-3.8-flash",
        *,
        fallback_models: Sequence[str] | None = ALL_FREE_GENERATION_MODELS,
    ) -> None:
        self.client = client
        self.model_name = model_name
        self.fallback_models = tuple(fallback_models or ())

    async def advise(self, metrics: AuditMetrics) -> list[str]:
        """Generate 3-5 concrete Korean improvement recommendations from AuditMetrics JSON."""
        prompt = (
            "Analyze these monthly catalog self-audit metrics and return JSON "
            '{"recommendations": ["..."]} with 3-5 concrete Korean actions.\n'
            f"{metrics.model_dump_json()}"
        )
        candidates = [
            self.model_name,
            *(m for m in self.fallback_models if m != self.model_name),
        ]
        last_exc: Exception | None = None
        for candidate in candidates:
            try:
                resp = await self.client.aio.models.generate_content(
                    model=candidate,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                self.model_name = candidate
                data = json.loads(getattr(resp, "text", "{}"))
                return [str(x) for x in data.get("recommendations", [])][:5]
            except Exception as exc:
                if _is_quota_error(exc):
                    last_exc = exc
                    continue
                raise
        raise QuotaExhaustedError(str(last_exc or "All audit models exhausted"))


class SelfAuditEngine:
    """Orchestrates zero-token SQL audit collection and optional AI advisory."""

    def __init__(self, db: CatalogDB, advisor: AuditAdvisorBackend | None = None) -> None:
        self.db = db
        self.advisor = advisor

    async def run(self, *, use_ai: bool = True) -> AuditReport:
        """Collect metrics and generate recommendations with automatic 0-token fallback."""
        metrics = collect_audit_metrics(self.db)
        if use_ai and self.advisor is not None:
            try:
                recs = await self.advisor.advise(metrics)
                if recs:
                    return AuditReport(metrics=metrics, recommendations=recs, used_ai=True)
            except QuotaExhaustedError:
                pass
        return AuditReport(
            metrics=metrics,
            recommendations=deterministic_fallback_recommendations(metrics),
            used_ai=False,
        )
