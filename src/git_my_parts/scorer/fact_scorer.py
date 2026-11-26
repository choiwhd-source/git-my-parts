"""Stage 3b zero-token Python fact scorer (branched by component_type)."""

import math

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import ComponentType, ScoringPolicy, StaticMetrics

NON_CODE_COMPONENT_TYPES: frozenset[str] = frozenset(
    {"Planning_Spec_Workflow", "Prompt_Skill"}
)
MIN_RUBRIC_SCORE = 1.0
MAX_RUBRIC_SCORE = 5.0


class FactScores(BaseModel):
    """3.5 quantitative rubric scores computed deterministically from StaticMetrics."""

    model_config = ConfigDict(frozen=True)

    maintenance: float = Field(ge=MIN_RUBRIC_SCORE, le=MAX_RUBRIC_SCORE)
    trend: float = Field(ge=MIN_RUBRIC_SCORE, le=MAX_RUBRIC_SCORE)
    lightness: float = Field(ge=MIN_RUBRIC_SCORE, le=MAX_RUBRIC_SCORE)
    base_quality: float = Field(ge=MIN_RUBRIC_SCORE, le=MAX_RUBRIC_SCORE)


def _clamp(value: float) -> float:
    return round(max(MIN_RUBRIC_SCORE, min(MAX_RUBRIC_SCORE, value)), 2)


def compute_fact_scores(
    metrics: StaticMetrics,
    component_type: ComponentType,
    *,
    policy: ScoringPolicy | None = None,
) -> FactScores:
    """Compute 3.5 objective rubric dimensions after component_type is known."""
    p = policy or ScoringPolicy()
    is_non_code = component_type in NON_CODE_COMPONENT_TYPES

    # 1. Maintenance (70% recency + 30% release/issue activity)
    days = metrics.pushed_days_ago
    if is_non_code:
        if days <= 30:
            recency = 5.0
        elif days <= 180:
            recency = 4.3
        elif days <= 365:
            recency = 3.2
        else:
            recency = 2.0
    else:
        if days <= 14:
            recency = 5.0
        elif days <= 30:
            recency = 4.5
        elif days <= 90:
            recency = 3.5
        elif days <= 180:
            recency = 2.5
        else:
            recency = 1.0

    activity = (4.5 if metrics.has_releases else p.no_release_activity_base) + (
        0.5 if metrics.open_issues_count > 0 else 0.0
    )
    maintenance = _clamp(0.70 * recency + 0.30 * min(5.0, activity))

    # 2. Proven popularity (cumulative star scale + fork volume/ratio)
    star_score = min(5.0, max(1.0, 1.0 + math.log10(max(1, metrics.stars)) * p.star_log_slope))
    fork_vol_score = min(5.0, max(1.0, 1.0 + math.log10(max(1, metrics.forks + 1)) * 1.0))
    fork_ratio = metrics.forks / max(1, metrics.stars)
    fork_ratio_score = min(5.0, 1.0 + fork_ratio * 20.0)
    fork_score = 0.60 * fork_vol_score + 0.40 * fork_ratio_score
    trend = _clamp(p.star_weight * star_score + (1.0 - p.star_weight) * fork_score)

    # 3. Lightness (pure spec/prompt gets 5.00; manifest-backed non-code apps get soft penalty)
    if is_non_code:
        has_real_manifest = (
            metrics.dependency_weight > 1
            and not metrics.dependency_summary.startswith("0 packages")
        )
        if has_real_manifest:
            lightness = _clamp(5.0 - p.non_code_manifest_penalty * (metrics.dependency_weight - 1))
        else:
            lightness = MAX_RUBRIC_SCORE
    else:
        lightness = _clamp(6.0 - float(metrics.dependency_weight))

    # 4. Base engineering quality (50% share of final quality score)
    if is_non_code:
        raw_q = 1.0
        if metrics.structured_template_count >= 2:
            raw_q += 2.0
        elif metrics.structured_template_count == 1:
            raw_q += p.non_code_single_template_bonus
        if metrics.has_license:
            raw_q += 0.5
        if metrics.has_usage_guide_section:
            raw_q += 1.5
    else:
        raw_q = 1.0
        if metrics.has_tests:
            raw_q += 1.5
        if metrics.has_ci:
            raw_q += 1.0
        if metrics.has_license:
            raw_q += 0.5
        if metrics.has_linter:
            raw_q += 1.0
    base_quality = _clamp(raw_q)

    return FactScores(
        maintenance=maintenance,
        trend=trend,
        lightness=lightness,
        base_quality=base_quality,
    )
