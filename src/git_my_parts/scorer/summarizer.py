"""Bilingual search summary generator with zero-token 429 fallback."""

import ast
import asyncio
import json
import logging
import re
import time
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import SourceTrack
from git_my_parts.scorer.decision_scorer import (
    ALL_FREE_GENERATION_MODELS,
    FLASH_LITE_MODEL_FALLBACK_CHAIN,
    FLASH_MODEL_FALLBACK_CHAIN,
    QuotaExhaustedError,
    _is_quota_error,
    parse_json_object,
)

MIN_TOTAL_SCORE_FOR_SUMMARY = 3.2
SUMMARY_PER_MODEL_TIMEOUT_SECONDS = 20.0
SUMMARY_TOTAL_TIMEOUT_SECONDS = 35.0
MIN_REMAINING_TIMEOUT_SECONDS = 1.0
SUMMARY_MAX_OUTPUT_TOKENS = 2048
SUMMARY_MODEL_FALLBACK_CHAIN: tuple[str, ...] = (
    *FLASH_LITE_MODEL_FALLBACK_CHAIN,
    *FLASH_MODEL_FALLBACK_CHAIN,
)

logger = logging.getLogger("uvicorn.error")

_SUMMARY_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "one_line_pitch": {"type": "STRING"},
        "problem_solved": {"type": "STRING"},
        "key_features": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["one_line_pitch", "problem_solved", "key_features"],
}


PROBLEM_SOLVED_MARKERS: tuple[str, ...] = ("[언제 쓰나]", "[적용 방식]", "[기대 결과]")


def normalize_problem_solved(raw: Any) -> str:
    """Normalize problem_solved from list or Python list-repr string into newline text."""
    if raw is None:
        return ""
    if isinstance(raw, list):
        return "\n".join(str(item).strip() for item in raw if str(item).strip())
    text = str(raw).strip()
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            parsed = None
        if isinstance(parsed, list):
            return "\n".join(str(item).strip() for item in parsed if str(item).strip())
    return text


class PartSummary(BaseModel):
    """Structured bilingual search summary stored for FTS5 and embeddings."""

    model_config = ConfigDict(frozen=True)

    one_line_pitch: str
    problem_solved: str
    key_features: list[str] = Field(default_factory=list)
    is_provisional: bool = False


class SummaryBackend(Protocol):
    """Protocol for pluggable LLM summary generators."""

    async def summarize(
        self,
        repo_id: str,
        sandboxed_readme: str,
        *,
        component_type: str = "",
        core_paths: Sequence[str] = (),
    ) -> PartSummary:
        """Generate a bilingual JSON summary for an analyzed repository."""
        ...


def should_summarize(
    is_valuable_prob: float,
    total_score: float,
    source_track: SourceTrack,
    threshold: float = 0.70,
) -> bool:
    """Return True if the part qualifies for search summarization (P0 manual always qualifies)."""
    if source_track == "manual":
        return True
    return is_valuable_prob >= threshold and total_score >= MIN_TOTAL_SCORE_FOR_SUMMARY


def zero_token_fallback_summary(
    description: str,
    topics: Sequence[str],
    diet_readme_text: str,
) -> PartSummary:
    """Build a provisional summary without AI calls when Flash-Lite quota is exhausted."""
    cleaned_readme = re.sub(r"<!--.*?-->", "", diet_readme_text, flags=re.DOTALL)
    first_para = ""
    for block in cleaned_readme.split("\n\n"):
        stripped_block = block.strip()
        if not stripped_block or stripped_block.startswith("#"):
            continue
        no_tags = re.sub(r"<[^>]+>", " ", stripped_block)
        no_tags = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", no_tags)
        normalized = re.sub(r"\s+", " ", no_tags).strip()
        if normalized and not normalized.startswith("#"):
            first_para = normalized[:300]
            break
    pitch = description.strip() or first_para[:120] or "GitHub open-source part"
    problem = first_para or description.strip() or "Reusable open-source repository."
    return PartSummary(
        one_line_pitch=pitch,
        problem_solved=problem,
        key_features=list(topics[:8]),
        is_provisional=True,
    )


class GeminiSummaryBackend:
    """Multi-model Flash/Flash-Lite summary backend with automatic 429/503 cascade."""

    def __init__(
        self,
        client: Any,
        model_name: str = "gemini-3.8-flash",
        *,
        fallback_models: Sequence[str] | None = ALL_FREE_GENERATION_MODELS,
        per_model_timeout_seconds: float = SUMMARY_PER_MODEL_TIMEOUT_SECONDS,
        total_timeout_seconds: float = SUMMARY_TOTAL_TIMEOUT_SECONDS,
    ) -> None:
        self.client = client
        self.model_name = model_name
        self.fallback_models = tuple(fallback_models or ())
        self.per_model_timeout_seconds = max(0.01, per_model_timeout_seconds)
        self.total_timeout_seconds = max(0.01, total_timeout_seconds)

    async def summarize(
        self,
        repo_id: str,
        sandboxed_readme: str,
        *,
        component_type: str = "",
        core_paths: Sequence[str] = (),
    ) -> PartSummary:
        """Call Gemini Flash/Flash-Lite chain to produce structured JSON search summary."""
        paths_text = ", ".join(core_paths[:6]) if core_paths else "(none)"
        prompt = (
            "Summarize this GitHub repository for a developer parts catalog in JSON with keys:\n"
            "1. one_line_pitch: One concise Korean sentence defining what this repository does, "
            "naturally integrating key English technical terms in parentheses when helpful "
            "(do NOT use '+' separators).\n"
            "2. problem_solved: A single multi-line Korean string separated by '\\n' "
            "(MUST be a single string, NOT a JSON array), avoiding vague marketing phrases:\n"
            "   [언제 쓰나] Specific dev/design situation (1 sentence)\n"
            "   [적용 방식] Install/plugin command (for Skill/MCP/CLI/library) OR "
            "which core files to extract/copy (for code/PRD/spec templates) (1 sentence)\n"
            "   [기대 결과] Concrete input -> output outcome (1 sentence)\n"
            "3. key_features: 6-8 search-intent domain keywords derived STRICTLY from this "
            "repository's actual domain and README (mix 3-4 Korean domain terms and 3-4 English "
            "tech/domain terms). NEVER invent unrelated domains or copy generic examples.\n\n"
            f"Repository: {repo_id}\n"
            f"Component Type: {component_type or 'Unknown'}\n"
            f"Core Paths: {paths_text}\n"
            f"{sandboxed_readme}"
        )
        candidates = [
            self.model_name,
            *(m for m in self.fallback_models if m != self.model_name),
        ]
        last_exc: Exception | None = None
        deadline = time.monotonic() + self.total_timeout_seconds
        for idx, candidate in enumerate(candidates):
            remaining = deadline - time.monotonic()
            min_budget = min(MIN_REMAINING_TIMEOUT_SECONDS, self.total_timeout_seconds)
            if idx > 0 and remaining <= min_budget:
                logger.warning(
                    "Summary total timeout budget exhausted for repo=%s after %.1fs",
                    repo_id,
                    self.total_timeout_seconds,
                )
                break
            call_timeout = min(self.per_model_timeout_seconds, max(0.01, remaining))
            try:
                response = await asyncio.wait_for(
                    self.client.aio.models.generate_content(
                        model=candidate,
                        contents=prompt,
                        config={
                            "response_mime_type": "application/json",
                            "response_schema": _SUMMARY_RESPONSE_SCHEMA,
                            "max_output_tokens": SUMMARY_MAX_OUTPUT_TOKENS,
                        },
                    ),
                    timeout=call_timeout,
                )
                self.model_name = candidate
                data = parse_json_object(getattr(response, "text", None))
                pitch = str(data.get("one_line_pitch", "")).strip()
                if not pitch:
                    raise ValueError("Empty one_line_pitch")
                raw_features = data.get("key_features", [])
                dedup_features: list[str] = []
                if isinstance(raw_features, list):
                    seen_kw: set[str] = set()
                    for item in raw_features:
                        kw = str(item).strip()
                        if kw and kw.lower() not in seen_kw:
                            seen_kw.add(kw.lower())
                            dedup_features.append(kw)
                problem_solved = normalize_problem_solved(data.get("problem_solved", ""))
                if not any(marker in problem_solved for marker in PROBLEM_SOLVED_MARKERS):
                    raise ValueError("problem_solved lacks required section markers")
                return PartSummary(
                    one_line_pitch=pitch,
                    problem_solved=problem_solved,
                    key_features=dedup_features[:8],
                    is_provisional=False,
                )
            except Exception as exc:
                if (
                    isinstance(
                        exc,
                        (
                            TimeoutError,
                            json.JSONDecodeError,
                            ValueError,
                            TypeError,
                            AttributeError,
                        ),
                    )
                    or _is_quota_error(exc)
                ):
                    logger.warning(
                        "Summary model=%s failed for repo=%s (%s); trying next candidate",
                        candidate,
                        repo_id,
                        type(exc).__name__,
                    )
                    last_exc = exc
                    continue
                raise
        raise QuotaExhaustedError(str(last_exc or "All summary models exhausted"))


class SummaryGenerator:
    """Generate high-recall search summary with automatic zero-token 429 fallback."""

    def __init__(self, backend: SummaryBackend) -> None:
        self.backend = backend

    async def generate(
        self,
        *,
        repo_id: str,
        sandboxed_readme: str,
        description: str,
        topics: Sequence[str],
        diet_readme_text: str,
        component_type: str = "",
        core_paths: Sequence[str] = (),
    ) -> PartSummary:
        """Try LLM summarization and fall back to zero-token extraction on quota errors."""
        try:
            return await self.backend.summarize(
                repo_id,
                sandboxed_readme,
                component_type=component_type,
                core_paths=core_paths,
            )
        except QuotaExhaustedError:
            return zero_token_fallback_summary(description, topics, diet_readme_text)
