"""4-tier free quota fallback router with P0 20% reserve and Stage 3b blending."""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from git_my_parts.collector.preprocessor import PreprocessResult
from git_my_parts.models import (
    ComponentType,
    DropStage,
    ModelTier,
    PartStatus,
    Priority,
    RubricScores,
    ScoringPolicy,
    SourceTrack,
    derive_taxonomy_l1,
)
from git_my_parts.scorer.decision_scorer import (
    DecisionBackend,
    DecisionResult,
    QuotaExhaustedError,
    build_decision_questions,
)
from git_my_parts.scorer.fact_scorer import compute_fact_scores
from git_my_parts.scorer.rubric_blender import blend_rubric_scores
from git_my_parts.storage.db import CatalogDB

DEFAULT_DAILY_LIMITS: dict[ModelTier, int] = {
    "decision-1": 1000,
    "flash-lite": 1500,
    "flash": 500,
    "embedding": 1500,
}
P0_RESERVE_RATIO = 0.20
LOW_CONFIDENCE_THRESHOLD = 0.65
HIGH_STAR_BORDERLINE_MIN_STARS = 10_000
HIGH_STAR_BORDERLINE_MIN_SCORE = 3.8
HIGH_STAR_BORDERLINE_MARGIN = 0.10


class FallbackOutcome(BaseModel):
    """Combined Stage 3a + Stage 3b evaluation result ready for DB persistence."""

    model_config = ConfigDict(frozen=True)

    status: PartStatus
    is_provisional: bool = False
    needs_review: bool = False
    analyzed_by: str = ""
    drop_stage: DropStage | None = None
    drop_reason: str = ""
    component_type: ComponentType = "Code_Tool"
    taxonomy_l1: str = ""
    taxonomy_l2: str = ""
    is_valuable_prob: float = 0.0
    is_standalone_component: bool = False
    has_mcp_support: bool = False
    has_reusable_prompts: bool = False
    core_code_paths: list[str] = []
    core_prompt_paths: list[str] = []
    core_spec_paths: list[str] = []
    scores: RubricScores | None = None


class FallbackChainRouter:
    """Route scoring across Tier 1 -> Tier 2 -> Tier 3 -> Tier 4 (PENDING)."""

    def __init__(
        self,
        db: CatalogDB,
        tier1: DecisionBackend,
        tier2: DecisionBackend,
        tier3: DecisionBackend,
        daily_limits: dict[ModelTier, int] | None = None,
    ) -> None:
        self.db = db
        self.tier1 = tier1
        self.tier2 = tier2
        self.tier3 = tier3
        self.daily_limits = {**DEFAULT_DAILY_LIMITS, **(daily_limits or {})}

    def _can_use_tier(self, usage_date: str, tier: ModelTier, priority: Priority) -> bool:
        limit = self.daily_limits[tier]
        usage = self.db.get_quota_usage(usage_date, tier)
        used = (usage.p0_calls + usage.batch_calls) if usage else 0
        if priority == "P0":
            return used < limit
        batch_cap = int(limit * (1.0 - P0_RESERVE_RATIO))
        return used < batch_cap

    async def evaluate(
        self,
        preprocessed: PreprocessResult,
        *,
        priority: Priority = "P1",
        source_track: SourceTrack = "trend",
        usage_date: str | None = None,
    ) -> FallbackOutcome:
        """Run Stage 3a with fallback tiers, then Stage 3b Python fact blending."""
        date_str = usage_date or datetime.now(tz=UTC).strftime("%Y-%m-%d")
        questions = build_decision_questions(preprocessed)
        is_p0 = priority == "P0"

        tiers: tuple[tuple[ModelTier, DecisionBackend, bool], ...] = (
            ("decision-1", self.tier1, False),
            ("flash-lite", self.tier2, True),
            ("flash", self.tier3, True),
        )

        decision: DecisionResult | None = None
        used_model = ""
        is_provisional = False

        for tier_key, backend, provisional in tiers:
            if not self._can_use_tier(date_str, tier_key, priority):
                continue
            try:
                decision = await backend.score(preprocessed, questions)
                self.db.record_quota_call(
                    date_str,
                    tier_key,
                    daily_limit=self.daily_limits[tier_key],
                    is_p0=is_p0,
                )
                used_model = backend.model_name
                is_provisional = provisional
                break
            except QuotaExhaustedError:
                continue

        if decision is None:
            return FallbackOutcome(status="PENDING")

        # Stage 3b: compute type-specific Python fact scores and blend with AI scores.
        config_map = self.db.list_all_config()
        policy = ScoringPolicy.from_config(config_map)
        fact = compute_fact_scores(
            preprocessed.static_metrics, decision.component_type, policy=policy
        )
        blended = blend_rubric_scores(fact, decision.qualitative)
        taxonomy_l1 = derive_taxonomy_l1(decision.taxonomy_l2)

        default_thresh = float(config_map.get("threshold.is_valuable.default", "0.70") or 0.70)
        type_thresh_raw = config_map.get(f"threshold.is_valuable.{decision.component_type}")
        threshold = float(type_thresh_raw) if type_thresh_raw is not None else default_thresh

        status: PartStatus = "ANALYZED"
        drop_stage: DropStage | None = None
        drop_reason = ""
        borderline_promoted = False
        if source_track != "manual" and decision.is_valuable_prob < threshold:
            is_high_star_borderline = (
                decision.is_valuable_prob >= (threshold - policy.borderline_margin)
                and preprocessed.static_metrics.stars >= policy.borderline_min_stars
                and blended.total_score >= policy.borderline_min_score
            )
            if is_high_star_borderline:
                borderline_promoted = True
            else:
                status = "SKIPPED"
                drop_stage = "STAGE_3_DECISION"
                drop_reason = (
                    f"is_valuable_prob({decision.is_valuable_prob:.2f}) < {threshold:.2f}"
                )

        return FallbackOutcome(
            status=status,
            is_provisional=is_provisional,
            needs_review=(blended.confidence < policy.low_confidence_threshold)
            or borderline_promoted,
            analyzed_by=used_model,
            drop_stage=drop_stage,
            drop_reason=drop_reason,
            component_type=decision.component_type,
            taxonomy_l1=taxonomy_l1,
            taxonomy_l2=decision.taxonomy_l2,
            is_valuable_prob=decision.is_valuable_prob,
            is_standalone_component=decision.is_standalone_component,
            has_mcp_support=preprocessed.has_mcp_support or decision.has_mcp_support,
            has_reusable_prompts=(
                preprocessed.has_reusable_prompts or decision.has_reusable_prompts
            ),
            core_code_paths=(
                preprocessed.core_code_paths
                if preprocessed.auto_assigned_paths
                else decision.core_code_paths
            ),
            core_prompt_paths=(
                preprocessed.core_prompt_paths
                if preprocessed.auto_assigned_paths
                else decision.core_prompt_paths
            ),
            core_spec_paths=(
                preprocessed.core_spec_paths
                if preprocessed.auto_assigned_paths
                else decision.core_spec_paths
            ),
            scores=blended,
        )
