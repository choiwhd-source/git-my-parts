"""Zero-token static security, zombie-hype, semantic drift, and lifecycle health scanner."""

import hashlib
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.collector.skill_evaluator import (
    _PIPE_TO_SHELL_RE,
    _SECRET_PATTERNS,
    _has_suspicious_hidden_unicode,
    _is_placeholder_secret,
)
from git_my_parts.models import ComponentType, RepoHealth

MAX_SCAN_FILES = 5
MAX_SCAN_BYTES_PER_FILE = 100_000
PROBATION_AGE_DAYS = 30
ZOMBIE_MAX_LIFESPAN_DAYS = 30
ZOMBIE_MIN_PUSHED_DAYS = 180
STALE_REFRESH_DAYS = 90
STALE_CODE_PUSHED_DAYS = 365
LOW_ENGAGEMENT_MIN_STARS = 500
LOW_ENGAGEMENT_FORK_RATIO = 0.01
DRIFT_README_LEN_RATIO = 0.25
DRIFT_STAR_MIN_BASELINE = 50
DRIFT_STAR_MULTIPLIER = 2.0

NON_CODE_TYPES: frozenset[str] = frozenset({"Planning_Spec_Workflow", "Prompt_Skill"})
_BINARY_EXTENSIONS: tuple[str, ...] = (".exe", ".dll", ".so", ".bin", ".dylib")

_OBFUSCATION_EXEC_RE = re.compile(
    r"(?:base64\s+(?:-d|--decode)|eval\s*[\(\"\'$]|\bpython3?\s+-c\s+['\"]import\s+base64)",
    re.IGNORECASE,
)
_BASE64_PIPE_SHELL_RE = re.compile(
    r"base64\s+(?:-d|--decode)[^\n]{0,120}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b",
    re.IGNORECASE,
)
_BIDI_OVERRIDE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_EXFIL_PATTERN_RE = re.compile(
    r"(?:curl|wget)[^\n]{0,160}"
    r"(?:(?:-d|--data(?:-binary|-raw|-urlencode)?|-F|-T)\s+[^\s]*@?"
    r"(?:[^\s]*\.env\b|[^\s]*\.ssh[/\\]|[^\s]*id_rsa|[^\s]*cookies\.sqlite)"
    r"|\$\(\s*cat\s+[^\)]*(?:\.env\b|\.ssh|id_rsa))",
    re.IGNORECASE,
)


def _is_prompt_or_skill_file(filename: str) -> bool:
    lower = filename.replace("\\", "/").lower()
    base = lower.rsplit("/", 1)[-1]
    if base in {"skill.md", ".cursorrules"} or base.endswith((".mdc", ".prompt")):
        return True
    return any(tok in lower for tok in ("prompt", "skill", ".claude/", ".cursor/"))
_MCP_OR_PROMPT_PATH_MARKERS: tuple[str, ...] = (
    "skill.md",
    ".cursorrules",
    ".cursor/rules/",
    ".claude/skills/",
    ".claude-plugin/",
    ".agents/skills/",
    "mcp.json",
)

SecurityRiskLevel = Literal["NONE", "MEDIUM", "HIGH"]


class SecurityHygieneResult(BaseModel):
    """Result of zero-token static security and trust hygiene checks."""

    model_config = ConfigDict(frozen=True)

    risk_level: SecurityRiskLevel = "NONE"
    high_warnings: list[str] = Field(default_factory=list)
    medium_flags: list[str] = Field(default_factory=list)
    scanned_files: int = 0


def parse_iso_datetime(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def compute_days_ago(raw: str | None, *, now: datetime | None = None) -> int | None:
    """Return non-negative integer days elapsed since raw timestamp, or None."""
    dt = parse_iso_datetime(raw)
    if dt is None:
        return None
    ref = now or datetime.now(tz=UTC)
    return max(0, (ref - dt).days)


def compute_readme_fingerprint(dieted_readme: str) -> str:
    """Return a compact '<sha256_16>:<length>' fingerprint for drift comparison."""
    digest = hashlib.sha256(dieted_readme.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{digest}:{len(dieted_readme)}"


def has_mcp_or_prompt_signature(tree_paths: Sequence[str]) -> bool:
    """Return True if tree_paths contain MCP/Skill/Prompt marker files."""
    for path in tree_paths:
        lower = path.lower()
        if any(
            lower == m or lower.endswith(f"/{m}") or m in lower
            for m in _MCP_OR_PROMPT_PATH_MARKERS
        ):
            return True
    return False


def scan_security_hygiene(
    files: Sequence[tuple[str, str]],
    *,
    tree_paths: Sequence[str] = (),
    has_license: bool = True,
    stars: int = 0,
    forks: int = 0,
) -> SecurityHygieneResult:
    """Scan bounded repository text files and metadata for high/medium security risks."""
    high_warnings: list[str] = []
    medium_flags: list[str] = []
    scanned = 0

    for filename, raw_text in files[:MAX_SCAN_FILES]:
        text = raw_text[:MAX_SCAN_BYTES_PER_FILE]
        scanned += 1
        if _has_suspicious_hidden_unicode(text):
            if _is_prompt_or_skill_file(filename) or _BIDI_OVERRIDE_RE.search(text):
                msg = f"hidden_unicode_injection:{filename}"
                if msg not in high_warnings:
                    high_warnings.append(msg)
            elif "README_HIDDEN_UNICODE" not in medium_flags:
                medium_flags.append("README_HIDDEN_UNICODE")
        has_line_pipe_obf = any(
            _BASE64_PIPE_SHELL_RE.search(line)
            or (_PIPE_TO_SHELL_RE.search(line) and _OBFUSCATION_EXEC_RE.search(line))
            for line in text.splitlines()
        )
        if has_line_pipe_obf:
            msg = f"obfuscated_pipe_to_shell:{filename}"
            if msg not in high_warnings:
                high_warnings.append(msg)
        if _EXFIL_PATTERN_RE.search(text):
            msg = f"credential_exfiltration_pattern:{filename}"
            if msg not in high_warnings:
                high_warnings.append(msg)
        for label, pattern in _SECRET_PATTERNS:
            for match in pattern.finditer(text):
                if not _is_placeholder_secret(match.group(0)):
                    msg = f"hardcoded_secret:{label}:{filename}"
                    if msg not in high_warnings:
                        high_warnings.append(msg)
                    break

    lower_paths = [p.lower() for p in tree_paths]
    has_binary = any(p.endswith(_BINARY_EXTENSIONS) for p in lower_paths)
    if not has_license and has_binary:
        medium_flags.append("NO_LICENSE_BINARY")

    if stars >= LOW_ENGAGEMENT_MIN_STARS and (forks / max(1, stars)) < LOW_ENGAGEMENT_FORK_RATIO:
        medium_flags.append("LOW_ENGAGEMENT_RATIO")

    if high_warnings:
        risk_level: SecurityRiskLevel = "HIGH"
    elif medium_flags:
        risk_level = "MEDIUM"
    else:
        risk_level = "NONE"

    return SecurityHygieneResult(
        risk_level=risk_level,
        high_warnings=high_warnings,
        medium_flags=medium_flags,
        scanned_files=scanned,
    )


def detect_zombie_hype(
    component_type: ComponentType,
    repo_created_at: str | None,
    repo_pushed_at: str | None,
    *,
    has_releases: bool,
    use_count: int,
    now: datetime | None = None,
) -> bool:
    """Detect short-lived viral code repositories abandoned without releases or usage."""
    if component_type in NON_CODE_TYPES:
        return False
    if has_releases or use_count > 0:
        return False
    created = parse_iso_datetime(repo_created_at)
    pushed = parse_iso_datetime(repo_pushed_at)
    if created is None or pushed is None:
        return False
    ref = now or datetime.now(tz=UTC)
    lifespan_days = max(0, (pushed - created).days)
    pushed_days_ago = max(0, (ref - pushed).days)
    return lifespan_days < ZOMBIE_MAX_LIFESPAN_DAYS and pushed_days_ago > ZOMBIE_MIN_PUSHED_DAYS


def detect_semantic_drift(
    *,
    old_readme_fp: str,
    new_readme_fp: str,
    old_core_paths: Sequence[str],
    new_tree_paths: Sequence[str],
    had_mcp_or_prompt: bool,
    has_mcp_or_prompt_now: bool,
    stars_at_analysis: int,
    current_stars: int,
) -> tuple[bool, list[str]]:
    """Detect whether a repository changed enough to warrant selective AI reanalysis."""
    reasons: list[str] = []

    if old_readme_fp and new_readme_fp and old_readme_fp != new_readme_fp:
        try:
            _, old_len_s = old_readme_fp.split(":", 1)
            _, new_len_s = new_readme_fp.split(":", 1)
            old_len = max(1, int(old_len_s))
            new_len = int(new_len_s)
            if abs(new_len - old_len) / old_len >= DRIFT_README_LEN_RATIO:
                reasons.append("readme_changed_significantly")
        except ValueError:
            reasons.append("readme_fingerprint_changed")

    if old_core_paths and new_tree_paths:
        tree_set = {p.lower() for p in new_tree_paths}
        if any(p.lower() not in tree_set for p in old_core_paths):
            reasons.append("core_paths_missing")

    if not had_mcp_or_prompt and has_mcp_or_prompt_now:
        reasons.append("new_mcp_or_prompt_signature")

    if (
        stars_at_analysis >= DRIFT_STAR_MIN_BASELINE
        and current_stars >= stars_at_analysis * DRIFT_STAR_MULTIPLIER
    ):
        reasons.append("stars_doubled")

    return (bool(reasons), reasons)


def resolve_repo_health(
    *,
    is_protected: bool,
    current_health: RepoHealth = "ACTIVE",
    manual_keep: bool = False,
    security_risk_level: SecurityRiskLevel = "NONE",
    http_404: bool = False,
    is_archived: bool = False,
    user_dropped_tag: str | None = None,
    repo_age_days: int | None = None,
    pushed_days_ago: int | None = None,
    metadata_days_ago: int | None = None,
    component_type: ComponentType = "Code_Tool",
) -> tuple[RepoHealth, str, bool]:
    """Mutually exclusive 2D truth table resolving (repo_health, reason, needs_review)."""
    # Priority 1: Security HIGH always quarantines immediately (even manual KEEP).
    if security_risk_level == "HIGH":
        return ("QUARANTINED", "security_high", is_protected)

    # Priority 2: Explicit manual KEEP preserves ACTIVE unless HIGH security recurred.
    if manual_keep:
        return ("ACTIVE", "manual_keep", False)

    # Priority 3: GitHub 404 (deleted/private).
    if http_404:
        if is_protected:
            return ("STALE", "http_404", True)
        return ("SUNSET", "http_404", False)

    # Priority 4: GitHub archived flag.
    if is_archived:
        return ("ARCHIVED", "archived", is_protected)

    # Priority 5: Explicit user drop with risky/broken tag.
    if user_dropped_tag:
        tag = user_dropped_tag.strip().lower()
        if tag == "security_risk":
            return ("QUARANTINED", "user_dropped_security_risk", True)
        if tag == "broken":
            return ("SUNSET", "user_dropped_broken", False)

    # Priority 6: Newly created trend repo probation window (<30 days).
    if repo_age_days is not None and repo_age_days < PROBATION_AGE_DAYS:
        if is_protected:
            return ("ACTIVE", "", False)
        return ("PROBATION", "new_repo_probation", False)

    # Priority 7: Stale metadata or long-unpushed code repository (non-code exempt from push age).
    is_code = component_type not in NON_CODE_TYPES
    stale_by_refresh = metadata_days_ago is not None and metadata_days_ago > STALE_REFRESH_DAYS
    stale_by_push = (
        is_code and pushed_days_ago is not None and pushed_days_ago > STALE_CODE_PUSHED_DAYS
    )
    if stale_by_refresh:
        return ("STALE", "metadata_stale", False)
    if stale_by_push:
        return ("STALE", "inactive_code_repo", False)

    # Priority 8: Healthy active repository.
    if (
        current_health == "PROBATION"
        and repo_age_days is not None
        and repo_age_days >= PROBATION_AGE_DAYS
    ):
        return ("ACTIVE", "probation_graduated", False)
    return ("ACTIVE", "", False)
