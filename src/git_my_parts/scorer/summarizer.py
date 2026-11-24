"""Bilingual search summary generator with zero-token 429 fallback."""

import asyncio
import json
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
)

MIN_TOTAL_SCORE_FOR_SUMMARY = 3.2
SUMMARY_PER_MODEL_TIMEOUT_SECONDS = 20.0
SUMMARY_MAX_OUTPUT_TOKENS = 1024
SUMMARY_MODEL_FALLBACK_CHAIN: tuple[str, ...] = (
    *FLASH_LITE_MODEL_FALLBACK_CHAIN,
    *FLASH_MODEL_FALLBACK_CHAIN,
)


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
    first_para = ""
    for block in diet_readme_text.split("\n\n"):
        stripped = block.strip()
        if stripped and not stripped.startswith("#"):
            first_para = stripped[:300]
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
    ) -> None:
        self.client = client
        self.model_name = model_name
        self.fallback_models = tuple(fallback_models or ())
        self.per_model_timeout_seconds = max(0.01, per_model_timeout_seconds)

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
            "1. one_line_pitch: One concise Korean sentence defining what it is + key English "
            "domain/tech terms.\n"
            "2. problem_solved: Concrete 3-line Korean guide (NO vague marketing phrases like "
            "'생산성을 높여줍니다', '원활하게 연동', '레퍼런스가 부족한 문제'):\n"
            "   [언제 쓰나] Specific dev/design situation (1 sentence)\n"
            "   [적용 방식] Either install/plugin command (for Skill/MCP/CLI/library) OR "
            "which core files to extract/copy (for code/PRD/spec templates) (1 sentence)\n"
            "   [기대 결과] Input -> output automation outcome (1 sentence)\n"
            "3. key_features: 6-8 search-intent domain keywords (MUST mix 3-4 Korean domain terms "
            "like 'UI 디자인', '디자인 시스템', '프론트엔드', '컴포넌트 생성' AND 3-4 English "
            "domain/tech terms like 'UI', 'design system', 'React', 'MCP'). "
            "Do NOT just list internal folder/plugin names.\n\n"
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
        for candidate in candidates:
            try:
                response = await asyncio.wait_for(
                    self.client.aio.models.generate_content(
                        model=candidate,
                        contents=prompt,
                        config={
                            "response_mime_type": "application/json",
                            "max_output_tokens": SUMMARY_MAX_OUTPUT_TOKENS,
                        },
                    ),
                    timeout=self.per_model_timeout_seconds,
                )
                self.model_name = candidate
                data = json.loads(getattr(response, "text", "{}"))
                return PartSummary(
                    one_line_pitch=str(data.get("one_line_pitch", "")),
                    problem_solved=str(data.get("problem_solved", "")),
                    key_features=[str(k) for k in data.get("key_features", [])][:8],
                    is_provisional=False,
                )
            except Exception as exc:
                if isinstance(exc, TimeoutError) or _is_quota_error(exc):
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
