"""Bilingual search summary generator with Method A briefing format and 429 fallback."""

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
        "core_mechanism": {"type": "STRING"},
        "key_highlights": {"type": "ARRAY", "items": {"type": "STRING"}},
        "when_to_use": {"type": "STRING"},
        "quick_start": {"type": "STRING"},
        "prerequisites": {"type": "STRING"},
        "search_keywords": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": [
        "one_line_pitch",
        "core_mechanism",
        "key_highlights",
        "when_to_use",
        "quick_start",
        "prerequisites",
        "search_keywords",
    ],
}

PROBLEM_SOLVED_MARKERS: tuple[str, ...] = (
    "[핵심 동작]",
    "[주요 특징]",
    "[언제 쓰나]",
    "[빠른 활용법]",
)
OPTIONAL_PROBLEM_SOLVED_MARKERS: tuple[str, ...] = ("[전제조건]",)
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_ALL_SECTION_MARKER_RE = re.compile(
    r"(\[(?:핵심 동작|주요 특징|언제 쓰나|빠른 활용법|전제조건|적용 방식|기대 결과)\])"
)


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


def format_briefing_problem_solved(
    *,
    core_mechanism: str,
    key_highlights: Sequence[str],
    when_to_use: str,
    quick_start: str,
    prerequisites: str = "",
) -> str:
    """Assemble Method A 5-section briefing into canonical marker-delimited text."""
    mech = str(core_mechanism).strip()
    when = str(when_to_use).strip()
    quick = str(quick_start).strip()
    prereq = str(prerequisites).strip()

    bullet_lines: list[str] = []
    for item in key_highlights:
        cleaned = str(item).strip()
        if not cleaned:
            continue
        if cleaned.startswith("- "):
            bullet_lines.append(cleaned)
        elif cleaned.startswith("-"):
            bullet_lines.append(f"- {cleaned[1:].strip()}")
        else:
            bullet_lines.append(f"- {cleaned}")

    sections: list[str] = [
        f"[핵심 동작] {mech}",
        "[주요 특징]\n" + "\n".join(bullet_lines) if bullet_lines else "[주요 특징]",
        f"[언제 쓰나] {when}",
        f"[빠른 활용법] {quick}",
    ]
    if prereq:
        sections.append(f"[전제조건] {prereq}")
    return "\n".join(sections)


def parse_briefing_sections(problem_solved: str) -> dict[str, Any]:
    """Parse Method A briefing (or legacy 3-line summary) into structured sections."""
    normalized = normalize_problem_solved(problem_solved)
    if not normalized:
        return {
            "is_briefing": False,
            "core_mechanism": "",
            "key_highlights": [],
            "when_to_use": "",
            "quick_start": "",
            "prerequisites": "",
            "legacy_lines": [],
        }

    is_briefing = all(marker in normalized for marker in PROBLEM_SOLVED_MARKERS)
    if not is_briefing:
        lines = [line.strip() for line in normalized.splitlines() if line.strip()]
        return {
            "is_briefing": False,
            "core_mechanism": "",
            "key_highlights": [],
            "when_to_use": "",
            "quick_start": "",
            "prerequisites": "",
            "legacy_lines": lines,
        }

    prepared = _ALL_SECTION_MARKER_RE.sub(r"\n\1", normalized).strip()
    buckets: dict[str, list[str]] = {}
    current_marker = ""
    for raw_line in prepared.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched = _ALL_SECTION_MARKER_RE.match(line)
        if matched:
            current_marker = matched.group(1)
            rest = line[len(current_marker) :].strip()
            buckets.setdefault(current_marker, [])
            if rest:
                buckets[current_marker].append(rest)
        elif current_marker:
            buckets.setdefault(current_marker, []).append(line)

    highlights: list[str] = []
    for raw_item in buckets.get("[주요 특징]", []):
        cleaned = raw_item.lstrip("-•* ").strip()
        if cleaned:
            highlights.append(cleaned)

    return {
        "is_briefing": True,
        "core_mechanism": " ".join(buckets.get("[핵심 동작]", [])).strip(),
        "key_highlights": highlights,
        "when_to_use": " ".join(buckets.get("[언제 쓰나]", [])).strip(),
        "quick_start": "\n".join(buckets.get("[빠른 활용법]", [])).strip(),
        "prerequisites": " ".join(buckets.get("[전제조건]", [])).strip(),
        "legacy_lines": [],
    }


def _component_summary_guidance(component_type: str) -> str:
    if component_type == "MCP_Server":
        return (
            "Type Focus (MCP_Server): Explicitly state which AI clients (Claude, Cursor, etc.) "
            "connect to which external target/tool, and include the MCP install/config command."
        )
    if component_type == "Prompt_Skill":
        return (
            "Type Focus (Prompt_Skill): List representative skills/templates actually included, "
            "what workflow they automate, and exact install command or directory copy path."
        )
    if component_type == "Planning_Spec_Workflow":
        return (
            "Type Focus (Planning_Spec_Workflow): Explain what artifacts/workflows (PRD, ADR, "
            "tasks, sandbox workspace) are produced step-by-step and how to start using it."
        )
    return (
        "Type Focus (Code_Tool): Highlight concrete capabilities, real install/run command "
        "(npm/pip/docker/curl), and typical developer integration pattern."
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
        description: str = "",
        topics: Sequence[str] = (),
        main_language: str = "",
        dependency_summary: str = "",
        core_code_paths: Sequence[str] = (),
        core_prompt_paths: Sequence[str] = (),
        core_spec_paths: Sequence[str] = (),
        skill_md_excerpt: str = "",
    ) -> PartSummary:
        """Generate a structured Korean briefing JSON summary for an analyzed repository."""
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
        description: str = "",
        topics: Sequence[str] = (),
        main_language: str = "",
        dependency_summary: str = "",
        core_code_paths: Sequence[str] = (),
        core_prompt_paths: Sequence[str] = (),
        core_spec_paths: Sequence[str] = (),
        skill_md_excerpt: str = "",
    ) -> PartSummary:
        """Call Gemini Flash/Flash-Lite chain to produce Method A briefing JSON."""
        code_text = ", ".join(core_code_paths[:6]) or "(none)"
        prompt_text = ", ".join(core_prompt_paths[:6]) or "(none)"
        spec_text = ", ".join(core_spec_paths[:6]) or "(none)"
        fallback_paths = ", ".join(core_paths[:6]) if core_paths else "(none)"
        topics_text = ", ".join(topics[:12]) if topics else "(none)"

        context_lines = [
            f"Repository: {repo_id}",
            f"Component Type: {component_type or 'Unknown'}",
            f"Main Language: {main_language or 'Unknown'}",
            f"Dependency Summary: {dependency_summary or '(none)'}",
            f"GitHub Description: {description or '(none)'}",
            f"Topics: {topics_text}",
        ]
        if core_code_paths or core_prompt_paths or core_spec_paths:
            context_lines.extend(
                [
                    f"Core Code Paths: {code_text}",
                    f"Core Prompt Paths: {prompt_text}",
                    f"Core Spec Paths: {spec_text}",
                ]
            )
        else:
            context_lines.append(f"Core Paths: {fallback_paths}")
        if skill_md_excerpt.strip():
            context_lines.append(
                f"<skill_md_excerpt>\n{skill_md_excerpt[:2500].strip()}\n</skill_md_excerpt>"
            )
        context_lines.append(sandboxed_readme)

        prompt = (
            "Summarize this GitHub repository as a practical Korean engineering briefing in JSON. "
            "Avoid vague marketing phrases and NEVER use '+' separators.\n"
            "Keys:\n"
            "1. one_line_pitch: One clear Korean sentence defining WHAT it does and HOW it works "
            "(MUST be written in Korean with natural English technical terms if helpful; no '+').\n"
            "2. core_mechanism: 1-2 Korean sentences explaining input -> processing -> output "
            "mechanism (NOT install steps; for suites, explain the shared architecture).\n"
            "3. key_highlights: 3-4 concrete Korean bullets of features or included modules.\n"
            "4. when_to_use: 1-2 Korean sentences on practical dev/design scenarios.\n"
            "5. quick_start: Concrete install/run command(s) (npm/pip/docker/npx/curl) or exact "
            "core file/subdir paths from the README (not bare git clone; use backticks).\n"
            "6. prerequisites: Required API keys, runtime (Docker/Node/Python), or IDE "
            "(empty string if none).\n"
            "7. search_keywords: 6-8 search-intent keywords derived STRICTLY from this repo "
            "(mix 3-4 Korean and 3-4 English terms). NEVER invent unrelated domains.\n\n"
            f"{_component_summary_guidance(component_type)}\n\n"
            + "\n".join(context_lines)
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
                if " + " in pitch:
                    raise ValueError("one_line_pitch contains forbidden '+' separator")
                if not _HANGUL_RE.search(pitch):
                    raise ValueError("one_line_pitch must contain Korean")

                core_mechanism = str(data.get("core_mechanism", "")).strip()
                when_to_use = str(data.get("when_to_use", "")).strip()
                quick_start = str(data.get("quick_start", "")).strip()
                prerequisites = str(data.get("prerequisites", "")).strip()
                raw_highlights = data.get("key_highlights", [])
                highlights = [
                    str(item).strip()
                    for item in (raw_highlights if isinstance(raw_highlights, list) else [])
                    if str(item).strip()
                ]
                if not (core_mechanism and highlights and when_to_use and quick_start):
                    raise ValueError("Method A briefing lacks required fields")

                problem_solved = format_briefing_problem_solved(
                    core_mechanism=core_mechanism,
                    key_highlights=highlights,
                    when_to_use=when_to_use,
                    quick_start=quick_start,
                    prerequisites=prerequisites,
                )
                if not all(marker in problem_solved for marker in PROBLEM_SOLVED_MARKERS):
                    raise ValueError("problem_solved lacks required section markers")

                raw_features = data.get("search_keywords", [])
                dedup_features: list[str] = []
                if isinstance(raw_features, list):
                    seen_kw: set[str] = set()
                    for item in raw_features:
                        kw = str(item).strip()
                        if kw and kw.lower() not in seen_kw:
                            seen_kw.add(kw.lower())
                            dedup_features.append(kw)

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
        main_language: str = "",
        dependency_summary: str = "",
        core_code_paths: Sequence[str] = (),
        core_prompt_paths: Sequence[str] = (),
        core_spec_paths: Sequence[str] = (),
        skill_md_excerpt: str = "",
    ) -> PartSummary:
        """Try LLM summarization and fall back to zero-token extraction on quota errors."""
        try:
            return await self.backend.summarize(
                repo_id,
                sandboxed_readme,
                component_type=component_type,
                core_paths=core_paths,
                description=description,
                topics=topics,
                main_language=main_language,
                dependency_summary=dependency_summary,
                core_code_paths=core_code_paths,
                core_prompt_paths=core_prompt_paths,
                core_spec_paths=core_spec_paths,
                skill_md_excerpt=skill_md_excerpt,
            )
        except QuotaExhaustedError:
            return zero_token_fallback_summary(description, topics, diet_readme_text)
