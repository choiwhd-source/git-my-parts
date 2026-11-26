from pathlib import Path

import pytest
from pydantic import ValidationError

from git_my_parts.config import Settings
from git_my_parts.models import (
    DEFAULT_SEED_KEYWORDS,
    DEFAULT_SYSTEM_CONFIG,
    RUBRIC_KEYS,
    RUBRIC_WEIGHT_PROFILES,
    TAXONOMY_L2_LABELS,
    TAXONOMY_L2_TO_L1,
    PartRecord,
    RubricScores,
    StaticMetrics,
    derive_taxonomy_l1,
)


def test_settings_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.db_path == Path("data/parts_catalog.db")
    assert defaults.cache_dir == Path(".cache/raw_files")
    assert defaults.cache_max_mb == 200
    assert defaults.busy_timeout_ms == 5000

    monkeypatch.setenv("GMP_DB_PATH", "custom/parts.db")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")
    overridden = Settings(_env_file=None)
    assert overridden.db_path == Path("custom/parts.db")
    assert overridden.github_token == "ghp_test_token"


def test_taxonomy_l2_mapping_has_21_canonical_codes() -> None:
    assert len(TAXONOMY_L2_TO_L1) == 21
    assert set(TAXONOMY_L2_TO_L1.keys()) == set(TAXONOMY_L2_LABELS.keys())
    expected_l1 = {
        "Local_LLM",
        "AI_Coding_Dev",
        "Agent_MCP_Skill",
        "UI_Game_Creative",
        "Data_RAG_Utility",
    }
    assert set(TAXONOMY_L2_TO_L1.values()) == expected_l1
    assert derive_taxonomy_l1("ai_coding_dev.planning_spec_sdd") == "AI_Coding_Dev"

    with pytest.raises(ValueError):
        derive_taxonomy_l1("invalid.unknown_code")


def test_rubric_weight_profiles_sum_to_one() -> None:
    expected_modes = {"balanced", "lightweight", "performance", "cutting_edge", "production"}
    assert set(RUBRIC_WEIGHT_PROFILES.keys()) == expected_modes
    for mode, profile in RUBRIC_WEIGHT_PROFILES.items():
        assert set(profile.keys()) == set(RUBRIC_KEYS), f"Missing rubric key in {mode}"
        assert sum(profile.values()) == pytest.approx(1.0, abs=1e-6)


def test_seed_defaults_present() -> None:
    assert "threshold.is_valuable.default" in DEFAULT_SYSTEM_CONFIG
    assert "dedup.cosine_threshold" in DEFAULT_SYSTEM_CONFIG
    assert len(DEFAULT_SEED_KEYWORDS) >= 16


def test_domain_models_are_frozen_and_validated() -> None:
    metrics = StaticMetrics(
        stars=100,
        forks=15,
        main_language="Python",
        dependency_weight=2,
        dependency_summary="3 packages",
        has_tests=True,
    )
    scores = RubricScores(
        quality=4.5,
        performance=4.0,
        trend=4.2,
        compatibility=4.8,
        maintenance=4.6,
        lightness=4.5,
        future_value=4.3,
        total_score=4.41,
        confidence=0.92,
    )
    part = PartRecord(
        repo_id="owner/sample-part",
        url="https://github.com/owner/sample-part",
        source_track="trend",
        priority="P1",
        status="ANALYZED",
        static_metrics=metrics,
        scores=scores,
    )

    with pytest.raises(ValidationError):
        part.status = "SKIPPED"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        metrics.stars = 999  # type: ignore[misc]
    with pytest.raises(ValidationError):
        scores.quality = 1.0  # type: ignore[misc]

    with pytest.raises(ValidationError):
        StaticMetrics(dependency_weight=6)
    with pytest.raises(ValidationError):
        PartRecord(
            repo_id="owner/bad",
            url="https://github.com/owner/bad",
            component_type="InvalidType",  # type: ignore[arg-type]
        )


def test_scoring_policy_and_config_validation() -> None:
    from git_my_parts.models import (
        SYSTEM_CONFIG_SPECS,
        ScoringPolicy,
        validate_config_value,
    )

    assert len(SYSTEM_CONFIG_SPECS) >= 15
    assert validate_config_value("gate.min_stars.default", " 3500 ") == "3500"
    assert validate_config_value("search.fusion_mode", "rrf") == "rrf"
    assert validate_config_value("custom.unknown_key", " anything ") == "anything"

    with pytest.raises(ValueError):
        validate_config_value("score.trend.star_log_slope", "2.5")
    with pytest.raises(ValueError):
        validate_config_value("gate.min_stars.default", "abc")
    with pytest.raises(ValueError):
        validate_config_value("search.fusion_mode", "invalid")

    policy = ScoringPolicy.from_config(
        {
            "score.trend.star_log_slope": "0.80",
            "review.low_confidence_threshold": "not-a-number",
            "score.maintenance.no_release_activity_base": "99.0",
        }
    )
    assert policy.star_log_slope == pytest.approx(0.80)
    assert policy.low_confidence_threshold == pytest.approx(0.65)
    assert policy.no_release_activity_base == pytest.approx(4.50)
