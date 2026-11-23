"""Blend Stage 3a AI qualitative scores with Stage 3b Python fact scores."""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import RubricScores
from git_my_parts.scorer.fact_scorer import FactScores


class QualitativeScores(BaseModel):
    """3.5 qualitative rubric dimensions produced by AI scoring."""

    model_config = ConfigDict(frozen=True)

    arch_doc_quality: float = Field(ge=1.0, le=5.0)
    performance: float = Field(ge=1.0, le=5.0)
    compatibility: float = Field(ge=1.0, le=5.0)
    future_value: float = Field(ge=1.0, le=5.0)
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


def expected_score_from_probs(probs: Mapping[int, float]) -> float:
    """Compute expected 1-5 score from discrete probability distribution."""
    total_p = sum(max(0.0, float(probs.get(i, 0.0))) for i in range(1, 6))
    if total_p <= 0.0:
        return 3.0
    expected = sum(i * max(0.0, float(probs.get(i, 0.0))) for i in range(1, 6)) / total_p
    return round(max(1.0, min(5.0, expected)), 4)


def blend_rubric_scores(
    fact: FactScores,
    qualitative: QualitativeScores,
) -> RubricScores:
    """Combine Python fact scores and AI qualitative scores into 7 rubric scores."""
    quality = round(0.5 * fact.base_quality + 0.5 * qualitative.arch_doc_quality, 2)
    dims = (
        quality,
        round(qualitative.performance, 2),
        fact.trend,
        round(qualitative.compatibility, 2),
        fact.maintenance,
        fact.lightness,
        round(qualitative.future_value, 2),
    )
    total_score = round(sum(dims) / len(dims), 2)
    return RubricScores(
        quality=quality,
        performance=round(qualitative.performance, 2),
        trend=fact.trend,
        compatibility=round(qualitative.compatibility, 2),
        maintenance=fact.maintenance,
        lightness=fact.lightness,
        future_value=round(qualitative.future_value, 2),
        total_score=total_score,
        confidence=round(qualitative.confidence, 4),
    )
