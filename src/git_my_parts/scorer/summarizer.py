"""Bilingual search summary generator with zero-token 429 fallback."""

import json
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import SourceTrack
from git_my_parts.scorer.decision_scorer import QuotaExhaustedError, _is_quota_error

MIN_TOTAL_SCORE_FOR_SUMMARY = 3.2


class PartSummary(BaseModel):
    """Structured bilingual search summary stored for FTS5 and embeddings."""

    model_config = ConfigDict(frozen=True)

    one_line_pitch: str
    problem_solved: str
    key_features: list[str] = Field(default_factory=list)
    is_provisional: bool = False


class SummaryBackend(Protocol):
    """Protocol for pluggable LLM summary generators."""

    async def summarize(self, repo_id: str, sandboxed_readme: str) -> PartSummary:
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
        key_features=list(topics[:6]),
        is_provisional=True,
    )


class GeminiSummaryBackend:
    """Flash-Lite summary backend generating bilingual Korean/English search metadata."""

    def __init__(self, client: Any, model_name: str = "gemini-3.5-flash-lite") -> None:
        self.client = client
        self.model_name = model_name

    async def summarize(self, repo_id: str, sandboxed_readme: str) -> PartSummary:
        """Call Gemini Flash-Lite to produce structured JSON search summary."""
        prompt = (
            "Summarize this repository in JSON with keys: "
            "one_line_pitch (Korean + key English tech terms), "
            "problem_solved (2-3 Korean sentences), "
            "key_features (4-6 Korean/English search keywords).\n"
            f"Repository: {repo_id}\n{sandboxed_readme}"
        )
        try:
            response = await self.client.aio.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
        except Exception as exc:
            if _is_quota_error(exc):
                raise QuotaExhaustedError(str(exc)) from exc
            raise
        data = json.loads(getattr(response, "text", "{}"))
        return PartSummary(
            one_line_pitch=str(data.get("one_line_pitch", "")),
            problem_solved=str(data.get("problem_solved", "")),
            key_features=[str(k) for k in data.get("key_features", [])][:6],
            is_provisional=False,
        )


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
    ) -> PartSummary:
        """Try LLM summarization and fall back to zero-token extraction on quota errors."""
        try:
            return await self.backend.summarize(repo_id, sandboxed_readme)
        except QuotaExhaustedError:
            return zero_token_fallback_summary(description, topics, diet_readme_text)
