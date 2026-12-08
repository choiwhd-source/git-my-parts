"""Stage 3a AI qualitative scorer (Gemini Decision 1 v1beta + Flash/Flash-Lite JSON fallback)."""

import json
import logging
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from git_my_parts.collector.preprocessor import CODE_EXTENSIONS, PreprocessResult
from git_my_parts.models import TAXONOMY_L2_LABELS, TAXONOMY_L2_TO_L1, ComponentType
from git_my_parts.scorer.rubric_blender import QualitativeScores

COMPONENT_TYPE_CRITERIA: dict[ComponentType, str] = {
    "Code_Tool": "Standalone reusable code library, module, or CLI tool",
    "MCP_Server": "Model Context Protocol (MCP) server or IDE plugin",
    "Prompt_Skill": "Reusable system prompts, AI agent skills, or guardrails",
    "Planning_Spec_Workflow": (
        "Planning, PRD, ADR, architecture templates, spec-driven workflow, or AI coding rulesets"
    ),
}
TAXONOMY_L2_CHOICES: tuple[str, ...] = tuple(TAXONOMY_L2_TO_L1.keys())

FLASH_MODEL_FALLBACK_CHAIN: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
)
FLASH_LITE_MODEL_FALLBACK_CHAIN: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)
ALL_FREE_GENERATION_MODELS: tuple[str, ...] = (
    *FLASH_MODEL_FALLBACK_CHAIN,
    *FLASH_LITE_MODEL_FALLBACK_CHAIN,
)

_SCORE_CRITERIA: dict[str, list[str]] = {
    "arch_doc_quality": [
        "1: Chaotic structure with missing docs and examples",
        "2: Minimal docs and unclear module boundaries",
        "3: Acceptable structure and basic README instructions",
        "4: Clear architecture, clean modules, and good usage examples",
        "5: Exemplary modular architecture, thorough docs, and production-grade templates",
    ],
    "performance": [
        "1: Inefficient, unverified, or purely toy wrapper",
        "2: Below average practicality or heavy overhead",
        "3: Solid everyday utility with reasonable efficiency",
        "4: High practicality, fast execution, or strong real-world workflow value",
        "5: Exceptional benchmarked performance, low-resource design, or top-tier utility",
    ],
    "compatibility": [
        "1: Tightly coupled to proprietary/narrow environment",
        "2: Limited portability without significant adaptation",
        "3: Moderately portable within its primary ecosystem",
        "4: Clean standard interfaces and easy cross-project integration",
        "5: Universal portability (MCP, standard Markdown specs, zero-lock-in APIs)",
    ],
    "future_value": [
        "1: One-off demo with no extensibility",
        "2: Narrow scope unlikely to age well",
        "3: Useful current tool with moderate longevity",
        "4: Extensible plugin/template design with strong ecosystem fit",
        "5: Foundational pattern/workflow with high long-term reusability",
    ],
}


class QuotaExhaustedError(RuntimeError):
    """Raised when a model tier hits HTTP 429 or daily quota exhaustion."""


class DecisionResult(BaseModel):
    """Structured Stage 3a AI evaluation output."""

    model_config = ConfigDict(frozen=True)

    is_valuable_prob: float = Field(ge=0.0, le=1.0)
    is_standalone_component: bool = True
    has_mcp_support: bool = False
    has_reusable_prompts: bool = False
    component_type: ComponentType = "Code_Tool"
    taxonomy_l2: str = "ai_coding_dev.codebase_analysis"
    qualitative: QualitativeScores
    core_code_paths: list[str] = Field(default_factory=list)
    core_prompt_paths: list[str] = Field(default_factory=list)
    core_spec_paths: list[str] = Field(default_factory=list)


class DecisionBackend(Protocol):
    """Protocol for pluggable AI decision scoring backends."""

    model_name: str

    async def score(
        self,
        preprocessed: PreprocessResult,
        questions: dict[str, dict[str, Any]],
    ) -> DecisionResult:
        """Evaluate a preprocessed repository against structured Stage 3a questions."""
        ...


def build_decision_questions(preprocessed: PreprocessResult) -> dict[str, dict[str, Any]]:
    """Build Stage 3a Decisions API v1beta question map with short-circuiting."""
    questions: dict[str, dict[str, Any]] = {
        "is_valuable": {
            "type": "noul",
            "instructions": (
                "Is this repository genuinely valuable for real software development or "
                "spec/prompt workflows (not hype, empty wrapper, or pure link bookmark)?"
            ),
        },
        "is_standalone_component": {
            "type": "noul",
            "instructions": (
                "Can this be extracted or applied as a standalone tool, library, "
                "prompt, or planning/spec template?"
            ),
        },
    }
    if not preprocessed.has_mcp_support:
        questions["has_mcp_support"] = {
            "type": "noul",
            "instructions": "Does it officially support Model Context Protocol (MCP)?",
        }
    if not preprocessed.has_reusable_prompts:
        questions["has_reusable_prompts"] = {
            "type": "noul",
            "instructions": (
                "Does it contain reusable system prompts, AI agent rules, or spec templates?"
            ),
        }

    questions["component_type"] = {
        "type": "choice",
        "instructions": "Select the primary reusable part type.",
        "criteria": dict(COMPONENT_TYPE_CRITERIA),
    }
    questions["taxonomy_l2"] = {
        "type": "choice",
        "instructions": "Select the single best matching canonical L2 category.",
        "criteria": {code: TAXONOMY_L2_LABELS[code] for code in TAXONOMY_L2_CHOICES},
    }

    for score_key, criteria_list in _SCORE_CRITERIA.items():
        questions[score_key] = {
            "type": "score",
            "instructions": f"Rate {score_key} from 1 (lowest) to 5 (highest).",
            "criteria": list(criteria_list),
        }

    if not preprocessed.auto_assigned_paths and preprocessed.candidate_paths:
        path_options = [*preprocessed.candidate_paths[:250], "NONE"]
        path_criteria = {p: p for p in path_options}
        questions["core_code_file"] = {
            "type": "choice",
            "instructions": "Select the most core implementation code file (or NONE).",
            "criteria": path_criteria,
        }
        questions["core_prompt_file"] = {
            "type": "choice",
            "instructions": "Select the most core prompt/skill file (or NONE).",
            "criteria": path_criteria,
        }
        questions["core_spec_or_workflow_file"] = {
            "type": "choice",
            "instructions": (
                "Select the most core planning/PRD/architecture/AI-ruleset file (or NONE)."
            ),
            "criteria": path_criteria,
        }
    return questions


logger = logging.getLogger("uvicorn.error")


def parse_json_object(raw_text: str | None) -> dict[str, Any]:
    """Parse an LLM response into a JSON dict, stripping fences and unwrapping 1-item lists."""
    if raw_text is None:
        raise ValueError("Empty JSON response")
    cleaned = raw_text.strip()
    if not cleaned:
        raise ValueError("Empty JSON response")
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    data = json.loads(cleaned)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object, got {type(data).__name__}")
    return data


def _is_quota_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "429",
            "503",
            "504",
            "resource_exhausted",
            "quota",
            "unavailable",
            "high demand",
            "timeout",
            "timed out",
            "deadline_exceeded",
        )
    )


class GeminiDecisionScorer:
    """Tier 1 scorer backed by Google GenAI Decisions API (gemini-decision-1, v1beta)."""

    def __init__(self, client: Any, model_name: str = "gemini-decision-1") -> None:
        self.client = client
        self.model_name = model_name

    async def score(
        self,
        preprocessed: PreprocessResult,
        questions: dict[str, dict[str, Any]],
    ) -> DecisionResult:
        """Invoke Decisions API v1beta and parse probabilities into DecisionResult."""
        meta_lines: list[str] = [f"Repository: {preprocessed.repo_id}"]
        if preprocessed.description:
            meta_lines.append(f"Description: {preprocessed.description}")
        if preprocessed.topics:
            meta_lines.append(f"Topics: {', '.join(preprocessed.topics[:12])}")
        meta_lines.append(f"Main language: {preprocessed.static_metrics.main_language}")
        meta_lines.append(f"Dependency: {preprocessed.dependency.summary}")
        meta_lines.append(preprocessed.sandboxed_readme)
        prompt_context = "\n".join(meta_lines)
        try:
            response = await self.client.aio.decisions.create(
                model=self.model_name,
                api_version="v1beta",
                input=prompt_context,
                questions=questions,
            )
        except Exception as exc:
            if _is_quota_error(exc):
                raise QuotaExhaustedError(str(exc)) from exc
            raise
        return _parse_decisions_response(response, preprocessed)


class FallbackJsonScorer:
    """Tier 2/3 scorer using Gemini Flash / Flash-Lite Structured JSON Output with model chain."""

    def __init__(
        self,
        client: Any,
        model_name: str = "gemini-3.8-flash",
        *,
        fallback_models: Sequence[str] | None = None,
    ) -> None:
        self.client = client
        self.model_name = model_name
        self.fallback_models = tuple(fallback_models or ())

    async def score(
        self,
        preprocessed: PreprocessResult,
        questions: dict[str, dict[str, Any]],
    ) -> DecisionResult:
        """Invoke generate_content across candidate models and parse DecisionResult."""
        schema_hint = (
            '{"is_valuable_prob": 0.85, "is_standalone_component": true, '
            '"has_mcp_support": false, "has_reusable_prompts": false, '
            '"component_type": "Code_Tool", '
            '"taxonomy_l2": "ai_coding_dev.codebase_analysis", '
            '"qualitative": {"arch_doc_quality": 4.0, "performance": 4.0, '
            '"compatibility": 4.0, "future_value": 4.0, "confidence": 0.85}, '
            '"core_code_paths": [], "core_prompt_paths": [], "core_spec_paths": []}'
        )
        desc_line = f"Description: {preprocessed.description}\n" if preprocessed.description else ""
        topics_line = (
            f"Topics: {', '.join(preprocessed.topics[:12])}\n" if preprocessed.topics else ""
        )
        prompt = (
            "Evaluate this GitHub repository and return ONLY valid JSON matching:\n"
            f"{schema_hint}\n"
            f"Allowed component_type: {list(COMPONENT_TYPE_CRITERIA.keys())}\n"
            f"Allowed taxonomy_l2: {list(TAXONOMY_L2_CHOICES)}\n"
            f"Candidate paths: {preprocessed.candidate_paths[:80]}\n"
            "Fill core_code_paths (max 3), core_prompt_paths (max 2), core_spec_paths (max 2) "
            "ONLY from Candidate paths; use [] when nothing fits.\n"
            f"Repository: {preprocessed.repo_id}\n"
            f"{desc_line}{topics_line}"
            f"Main language: {preprocessed.static_metrics.main_language}\n"
            f"Dependency: {preprocessed.dependency.summary}\n"
            f"{preprocessed.sandboxed_readme}"
        )
        candidates = [
            self.model_name,
            *(m for m in self.fallback_models if m != self.model_name),
        ]
        last_exc: Exception | None = None
        for candidate in candidates:
            try:
                response = await self.client.aio.models.generate_content(
                    model=candidate,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                self.model_name = candidate
                data = parse_json_object(getattr(response, "text", None))
                return _constrain_paths(
                    DecisionResult.model_validate(data), preprocessed.candidate_paths
                )
            except Exception as exc:
                if (
                    isinstance(
                        exc,
                        (
                            json.JSONDecodeError,
                            ValueError,
                            TypeError,
                            AttributeError,
                            ValidationError,
                        ),
                    )
                    or _is_quota_error(exc)
                ):
                    logger.warning(
                        "FallbackJsonScorer model=%s failed (%s); trying next candidate",
                        candidate,
                        type(exc).__name__,
                    )
                    last_exc = exc
                    continue
                raise
        raise QuotaExhaustedError(str(last_exc or "All fallback models exhausted"))


def _constrain_paths(decision: DecisionResult, candidate_paths: Sequence[str]) -> DecisionResult:
    """Drop paths outside the candidate list and backfill code paths when none survive."""
    allowed = set(candidate_paths)
    code = [p for p in decision.core_code_paths if p in allowed][:3]
    prompts = [p for p in decision.core_prompt_paths if p in allowed][:2]
    specs = [p for p in decision.core_spec_paths if p in allowed][:2]
    if not (code or prompts or specs):
        code = [p for p in candidate_paths if p.lower().endswith(CODE_EXTENSIONS)][:3]
    return decision.model_copy(
        update={"core_code_paths": code, "core_prompt_paths": prompts, "core_spec_paths": specs}
    )


def _parse_decisions_response(
    response: Any,
    preprocessed: PreprocessResult,
) -> DecisionResult:
    raw_answers = getattr(response, "answers", None)
    if raw_answers is None and isinstance(response, dict):
        raw_answers = response.get("answers", response)
    answers: dict[str, Any] = raw_answers or {}

    def _get_field(ans: Any, field: str, default: Any = None) -> Any:
        if isinstance(ans, dict):
            return ans.get(field, default)
        return getattr(ans, field, default)

    def _noul_val(name: str, default: float = 0.5) -> float:
        ans = answers.get(name)
        if ans is None:
            return default
        val = _get_field(ans, "noul", default)
        return max(0.0, min(1.0, float(val)))

    def _score_val(name: str) -> float:
        ans = answers.get(name)
        if ans is None:
            return 3.0
        # Decisions API score answers are 0-indexed [0.0..4.0] for 5 criteria levels.
        raw_score = float(_get_field(ans, "score", 2.0))
        return round(max(1.0, min(5.0, raw_score + 1.0)), 4)

    def _top_paths(name: str, limit: int) -> list[str]:
        ans = answers.get(name)
        if ans is None:
            return []
        probs = _get_field(ans, "probabilities", None)
        if isinstance(probs, dict) and probs:
            ranked = sorted(probs.items(), key=lambda item: float(item[1]), reverse=True)
            return [k for k, _ in ranked if k and k != "NONE"][:limit]
        choice = _get_field(ans, "choice", None)
        return [str(choice)] if choice and choice != "NONE" else []

    ctype_ans = answers.get("component_type")
    ctype = str(_get_field(ctype_ans, "choice", "Code_Tool")) if ctype_ans else "Code_Tool"
    if ctype not in COMPONENT_TYPE_CRITERIA:
        ctype = "Code_Tool"

    tax_ans = answers.get("taxonomy_l2")
    taxonomy_l2 = (
        str(_get_field(tax_ans, "choice", "ai_coding_dev.codebase_analysis"))
        if tax_ans
        else "ai_coding_dev.codebase_analysis"
    )
    if taxonomy_l2 not in TAXONOMY_L2_TO_L1:
        taxonomy_l2 = "ai_coding_dev.codebase_analysis"

    val_ans = answers.get("is_valuable")
    conf = float(_get_field(val_ans, "confidence", 0.85)) if val_ans else 0.85

    return DecisionResult(
        is_valuable_prob=_noul_val("is_valuable", 0.5),
        is_standalone_component=_noul_val("is_standalone_component", 1.0) >= 0.5,
        has_mcp_support=preprocessed.has_mcp_support or (_noul_val("has_mcp_support", 0.0) >= 0.5),
        has_reusable_prompts=(
            preprocessed.has_reusable_prompts or (_noul_val("has_reusable_prompts", 0.0) >= 0.5)
        ),
        component_type=ctype,  # type: ignore[arg-type]
        taxonomy_l2=taxonomy_l2,
        qualitative=QualitativeScores(
            arch_doc_quality=_score_val("arch_doc_quality"),
            performance=_score_val("performance"),
            compatibility=_score_val("compatibility"),
            future_value=_score_val("future_value"),
            confidence=max(0.0, min(1.0, conf)),
        ),
        core_code_paths=(
            preprocessed.core_code_paths
            if preprocessed.auto_assigned_paths
            else _top_paths("core_code_file", 3)
        ),
        core_prompt_paths=(
            preprocessed.core_prompt_paths
            if preprocessed.auto_assigned_paths
            else _top_paths("core_prompt_file", 2)
        ),
        core_spec_paths=(
            preprocessed.core_spec_paths
            if preprocessed.auto_assigned_paths
            else _top_paths("core_spec_or_workflow_file", 2)
        ),
    )
