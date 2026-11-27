"""Zero-token static skill evaluator (SkillEvaluator Tier 1: Harness & Security Hygiene)."""

import re
import unicodedata
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

MAX_DESCRIPTION_CHARS = 1024
MAX_SECURITY_SCAN_CHARS = 32_768

_ZWJ = "\u200d"
_ALWAYS_SUSPICIOUS_UNICODE_RE = re.compile(r"[\u200b\u200c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_VARIATION_SELECTOR_16 = 0xFE0F
_SKIN_TONE_RANGE = (0x1F3FB, 0x1F3FF)
_EMOJI_SYMBOL_RANGES = ((0x2600, 0x27BF), (0x1F000, 0x1FAFF))
_EXTRA_EMOJI_JOIN_CODEPOINTS = frozenset({0x23CF, 0x23E9, 0x23EA, 0x23F0, 0x23F3, 0x2B50, 0x2B55})
_PIPE_TO_SHELL_RE = re.compile(
    r"(?:curl|wget)\s+[^|\n]{1,200}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b",
    re.IGNORECASE,
)
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("GitHub classic PAT", re.compile(r"\bghp_[A-Za-z0-9]{30,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)
_PLACEHOLDER_WORDS = ("example", "dummy", "your", "test", "placeholder", "sample", "fake")


class SkillAuditReport(BaseModel):
    """Zero-token static harness compatibility and security hygiene report."""

    model_config = ConfigDict(frozen=True)

    is_skill_repo: bool = False
    skill_md_path: str = ""
    compatible_harnesses: list[str] = Field(default_factory=list)
    harness_warnings: list[str] = Field(default_factory=list)
    security_warnings: list[str] = Field(default_factory=list)
    has_high_risk_security: bool = False
    quality_score: int = Field(default=100, ge=0, le=100)


def pick_primary_skill_md_path(tree_paths: Sequence[str]) -> str | None:
    """Select the most representative SKILL.md path from a repository file tree."""
    skill_files = [p for p in tree_paths if p.rsplit("/", 1)[-1].lower() == "skill.md"]
    if not skill_files:
        return None
    for p in skill_files:
        if p.lower() == "skill.md":
            return p
    for prefix in ("skills/", ".agents/skills/", ".claude/skills/"):
        matched = [p for p in skill_files if p.lower().startswith(prefix)]
        if matched:
            return min(matched, key=lambda x: (x.count("/"), len(x)))
    return min(skill_files, key=lambda x: (x.count("/"), len(x)))


def _parse_yaml_frontmatter(text: str) -> dict[str, str] | None:
    """Parse leading YAML frontmatter block using stdlib only."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None

    result: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        if current_key is not None:
            result[current_key] = " ".join(part for part in buf if part).strip()

    for raw_line in lines[1:end_idx]:
        if raw_line.startswith((" ", "\t")) and current_key is not None:
            buf.append(raw_line.strip())
            continue
        if ":" not in raw_line:
            continue
        _flush()
        key_part, val_part = raw_line.split(":", 1)
        current_key = key_part.strip().lower()
        val_clean = val_part.strip()
        if val_clean in {"|", ">", "|-", ">-"}:
            buf = []
        else:
            if len(val_clean) >= 2 and val_clean[0] == val_clean[-1] and val_clean[0] in {"'", '"'}:
                val_clean = val_clean[1:-1]
            buf = [val_clean]
    _flush()
    return result


def _is_emoji_join_neighbor(ch: str) -> bool:
    """Return True if ch can legitimately sit next to a ZWJ inside an emoji sequence."""
    cp = ord(ch)
    if cp == _VARIATION_SELECTOR_16 or _SKIN_TONE_RANGE[0] <= cp <= _SKIN_TONE_RANGE[1]:
        return True
    if unicodedata.category(ch) != "So":
        return False
    if cp in _EXTRA_EMOJI_JOIN_CODEPOINTS:
        return True
    return any(lo <= cp <= hi for lo, hi in _EMOJI_SYMBOL_RANGES)


def _has_suspicious_hidden_unicode(text: str) -> bool:
    """Detect hidden/BiDi control chars, allowing ZWJ only inside emoji sequences."""
    if _ALWAYS_SUSPICIOUS_UNICODE_RE.search(text):
        return True
    idx = text.find(_ZWJ)
    while idx != -1:
        if idx == 0 or idx == len(text) - 1:
            return True
        if not (_is_emoji_join_neighbor(text[idx - 1]) and _is_emoji_join_neighbor(text[idx + 1])):
            return True
        idx = text.find(_ZWJ, idx + 1)
    return False


def _is_placeholder_secret(token: str) -> bool:
    lower = token.lower()
    if any(word in lower for word in _PLACEHOLDER_WORDS):
        return True
    body = token.split("_", 1)[-1].split("-", 1)[-1]
    return len(set(body)) <= 2


def evaluate_skill_static(
    tree_paths: Sequence[str],
    readme_text: str,
    skill_md_text: str = "",
) -> SkillAuditReport:
    """Run zero-token Tier 1 harness compatibility and prompt security hygiene checks."""
    lower_paths = [p.lower() for p in tree_paths]
    has_root_skill = any(p == "skill.md" for p in lower_paths)
    has_skills_dir = any(p.startswith("skills/") and p.endswith("/skill.md") for p in lower_paths)
    has_agents_dir = any(
        p.startswith(".agents/skills/") and p.endswith("/skill.md") for p in lower_paths
    )
    has_claude_dir = any(
        p.startswith((".claude/skills/", ".claude-plugin/")) for p in lower_paths
    )
    has_cursor_rules = any(
        p == ".cursorrules" or p.startswith(".cursor/rules/") for p in lower_paths
    )
    has_any_skill_md = any(p.rsplit("/", 1)[-1] == "skill.md" for p in lower_paths)

    is_skill_repo = (
        has_any_skill_md or has_claude_dir or has_cursor_rules or bool(skill_md_text.strip())
    )
    skill_md_path = pick_primary_skill_md_path(tree_paths) or ""

    harnesses: list[str] = []
    harness_warnings: list[str] = []

    if has_root_skill or has_skills_dir:
        for h in ("claude-code", "codex", "opencode", "antigravity"):
            if h not in harnesses:
                harnesses.append(h)
    if has_agents_dir:
        for h in ("codex", "opencode", "antigravity"):
            if h not in harnesses:
                harnesses.append(h)
        if not (has_root_skill or has_skills_dir or has_claude_dir):
            harness_warnings.append(
                "claude-code does not scan .agents/skills by default"
            )
    if has_claude_dir and "claude-code" not in harnesses:
        harnesses.append("claude-code")
    if has_cursor_rules and "cursor" not in harnesses:
        harnesses.append("cursor")
    if has_any_skill_md and not harnesses:
        harnesses.extend(["codex", "opencode", "antigravity"])

    fm: dict[str, str] | None = None
    if skill_md_text.strip():
        fm = _parse_yaml_frontmatter(skill_md_text)
        if fm is None:
            harness_warnings.append("SKILL.md is missing YAML frontmatter (---)")
        else:
            if not fm.get("name", "").strip():
                harness_warnings.append("SKILL.md frontmatter missing required 'name'")
            desc = fm.get("description", "").strip()
            if not desc:
                harness_warnings.append("SKILL.md frontmatter missing 'description'")
            elif len(desc) > MAX_DESCRIPTION_CHARS:
                harness_warnings.append(
                    f"SKILL.md description is {len(desc)} chars (> {MAX_DESCRIPTION_CHARS} limit)"
                )

    scan_text = f"{skill_md_text}\n{readme_text}"[:MAX_SECURITY_SCAN_CHARS]
    security_warnings: list[str] = []
    high_risk_count = 0
    caution_count = 0

    if _has_suspicious_hidden_unicode(scan_text):
        high_risk_count += 1
        security_warnings.append(
            "Hidden Unicode / BiDi control characters detected (prompt injection risk)"
        )

    for label, pattern in _SECRET_PATTERNS:
        matches = [m.group(0) for m in pattern.finditer(scan_text)]
        if any(not _is_placeholder_secret(tok) for tok in matches):
            high_risk_count += 1
            security_warnings.append(f"Potential hardcoded secret detected ({label})")

    if _PIPE_TO_SHELL_RE.search(scan_text):
        caution_count += 1
        security_warnings.append(
            "Remote pipe-to-shell install command detected (curl/wget | sh)"
        )

    if is_skill_repo:
        score = 60
        if harnesses:
            score += 15
        if fm is not None and fm.get("name", "").strip() and fm.get("description", "").strip():
            score += 15
        elif not skill_md_text.strip() and has_cursor_rules:
            score += 10
        if (fm is not None and len(fm.get("description", "")) <= MAX_DESCRIPTION_CHARS) or (
            not harness_warnings
        ):
            score += 10
    else:
        score = 100

    score -= high_risk_count * 25
    score -= caution_count * 10
    score -= len(harness_warnings) * 5
    score = max(0, min(100, score))

    return SkillAuditReport(
        is_skill_repo=is_skill_repo,
        skill_md_path=skill_md_path,
        compatible_harnesses=harnesses,
        harness_warnings=harness_warnings,
        security_warnings=security_warnings,
        has_high_risk_security=high_risk_count > 0,
        quality_score=score,
    )
