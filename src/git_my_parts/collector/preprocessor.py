"""Zero-token repository preprocessor (Stage 2a): pure functions with no I/O."""

import json
import re
import tomllib
from collections import Counter
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.models import SourceTrack, StaticMetrics

MAX_TREE_CANDIDATES = 250
MAX_CHOICE_PATH_CHARS = 128
CODE_SLOT_RESERVE_RATIO = 0.4
NAV_TABLE_MAX_TEXT_CHARS = 300
ENTRYPOINT_STEMS: frozenset[str] = frozenset(
    {"main", "lib", "mod", "index", "server", "cli", "app"}
)
SMALL_REPO_AUTO_LIMIT = 3
MAX_EXTRA_MANIFESTS = 3
EXTRA_MANIFEST_MAX_SLASHES = 3
EXTRA_MANIFEST_SKIP_TOKENS: tuple[str, ...] = (
    "example",
    "fixture",
    "sample",
    "demo",
    "template",
)
MIN_DIET_README_CHARS = 200
MAX_DIET_README_CHARS = 9000
README_INTRO_RESERVE_CHARS = 3500
PRIORITY_README_HEADINGS: tuple[str, ...] = (
    "features",
    "what",
    "why",
    "architecture",
    "how it works",
    "quick start",
    "quickstart",
    "getting started",
    "installation",
    "install",
    "usage",
    "examples",
    "skills",
    "tools",
    "mcp",
)
AWESOME_EXTERNAL_DENSITY_THRESHOLD = 0.60
TARGET_LANG_MIN_RATIO = 0.70
FOREIGN_CHAR_MIN_DESC = 10
FOREIGN_CHAR_MIN_README = 50
DEFAULT_MIN_STARS = 2000
NICHE_MIN_STARS = 1000
NICHE_TOPICS: frozenset[str] = frozenset(
    {
        "mcp",
        "mcp-server",
        "spec-driven",
        "prd",
        "claude-code",
        "cursorrules",
        "embedded",
        "stm32",
        "firmware",
        "gamedev",
        "unity",
        "godot",
        "unreal",
    }
)

NOISE_DIRS: tuple[str, ...] = (
    "node_modules/",
    ".git/",
    "tests/",
    "test/",
    "__tests__/",
    "__pycache__/",
    "docs/images/",
    "assets/",
    "dist/",
    "build/",
    "vendor/",
    ".github/",
)

PRESERVED_PREFIXES: tuple[str, ...] = (
    ".cursor/",
    ".claude/",
    "prompts/",
    "specs/",
    "templates/",
)

NOISE_EXTENSIONS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".lock",
    ".pdf",
    ".zip",
    ".woff",
    ".woff2",
    ".map",
    ".min.js",
)

ALLOWED_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".ts",
    ".js",
    ".c",
    ".cpp",
    ".h",
    ".go",
    ".rs",
    ".sh",
    ".yaml",
    ".yml",
    ".json",
    ".txt",
    ".md",
    ".mdc",
    ".cursorrules",
)

CODE_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".ts",
    ".js",
    ".c",
    ".cpp",
    ".h",
    ".go",
    ".rs",
    ".sh",
)

PRIORITY_ROOT_DIRS: tuple[str, ...] = (
    "src/",
    "lib/",
    "pkg/",
    "prompts/",
    "specs/",
    "templates/",
    "docs/",
    ".cursor/",
    ".claude/",
)

SIGNAL_KEYWORDS: tuple[str, ...] = (
    "prompt",
    "system",
    "agent",
    "tool",
    "mcp",
    "skill",
    "core",
    "server",
    "cli",
    "main",
    "spec",
    "prd",
    "plan",
    "design",
    "arch",
    "workflow",
    "template",
    "rule",
    "claude.md",
    "agents.md",
    "gemini.md",
    ".cursorrules",
)

HEAVY_PACKAGES: frozenset[str] = frozenset(
    {
        "torch",
        "pytorch",
        "tensorflow",
        "cuda",
        "playwright",
        "selenium",
        "docker",
        "langchain",
        "ray",
        "transformers",
        "vllm",
        "onnxruntime-gpu",
    }
)

MANIFEST_FILENAMES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements.txt",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "CMakeLists.txt",
)

_GITHUB_URL_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
_BADGE_LINE_RE = re.compile(r"^\s*\[!\[.*?\]\(.*?\)\]\(.*?\)\s*$", re.MULTILINE)
_INLINE_BADGE_RE = re.compile(
    r"!\[[^\]]*\]\(https?://(?:img\.shields\.io|api\.star-history\.com|badge\.fury\.io)[^)]*\)"
)
_HTML_TAG_RE = re.compile(
    r"</?(?:div|img|picture|source|table|tr|td|th|p|br|a|span|center)[^>]*>",
    re.IGNORECASE,
)
_HTML_TABLE_RE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_NOISE_SECTION_RE = re.compile(
    r"(?im)^#{1,4}\s+(?:contributors?|star\s+history|changelog|release\s+notes|license|acknowledg(?:e)?ments?)\b.*?(?=^#{1,4}\s+|\Z)",
    re.DOTALL,
)
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_LINTER_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "tsconfig.json",
    ".eslintrc",
    ".eslintrc.json",
    ".eslintrc.js",
    "biome.json",
    ".golangci.yml",
    "rustfmt.toml",
)


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class TreeEntry(_FrozenModel):
    """Single file entry from GitHub Git Trees API."""

    path: str
    size: int = Field(default=0, ge=0)


class AwesomeCheckResult(_FrozenModel):
    """Result of external-link vs internal-TOC Awesome bookmark detection."""

    is_pure_awesome: bool
    external_link_density: float = Field(ge=0.0)
    external_repo_urls: list[str] = Field(default_factory=list)
    has_internal_parts: bool = False


class DependencyResult(_FrozenModel):
    """Static dependency manifest analysis result."""

    weight: int = Field(ge=1, le=5)
    package_count: int = Field(ge=0)
    heavy_packages: list[str] = Field(default_factory=list)
    summary: str


class StaticFlagsResult(_FrozenModel):
    """Positive short-circuit flags and raw static metrics (Stage 2a)."""

    has_mcp_support: bool = False
    has_reusable_prompts: bool = False
    has_tests: bool = False
    has_ci: bool = False
    has_license: bool = False
    has_linter: bool = False
    structured_template_count: int = Field(default=0, ge=0)
    has_usage_guide_section: bool = False


class PreprocessResult(_FrozenModel):
    """Complete Stage 2a preprocessing output for a repository candidate."""

    repo_id: str
    description: str = ""
    topics: list[str] = Field(default_factory=list)
    dropped: bool = False
    drop_reason: str = ""
    is_pure_awesome: bool = False
    external_repo_urls: list[str] = Field(default_factory=list)
    diet_readme_text: str = ""
    sandboxed_readme: str = ""
    candidate_paths: list[str] = Field(default_factory=list)
    auto_assigned_paths: bool = False
    core_code_paths: list[str] = Field(default_factory=list)
    core_prompt_paths: list[str] = Field(default_factory=list)
    core_spec_paths: list[str] = Field(default_factory=list)
    dependency: DependencyResult = Field(
        default_factory=lambda: DependencyResult(
            weight=1, package_count=0, summary="0 packages (Pure Spec/Prompt/Workflow)"
        )
    )
    has_mcp_support: bool = False
    has_reusable_prompts: bool = False
    static_metrics: StaticMetrics = Field(default_factory=StaticMetrics)


def filter_awesome_bookmark(
    readme_text: str,
    repo_id: str,
    tree_paths: Sequence[str],
) -> AwesomeCheckResult:
    """Distinguish pure external Awesome bookmark lists from modular spec/prompt repos."""
    normalized_repo = repo_id.lower().strip("/")
    lines = [line.strip() for line in readme_text.splitlines() if line.strip()]
    line_count = max(1, len(lines))

    external_urls: list[str] = []
    seen: set[str] = set()
    for match in _GITHUB_URL_RE.finditer(readme_text):
        target = match.group(1).rstrip(").,;\"'").lower()
        if target == normalized_repo or target.startswith(f"{normalized_repo}/"):
            continue
        url = f"https://github.com/{target}"
        if url not in seen:
            seen.add(url)
            external_urls.append(url)

    density = len(external_urls) / line_count
    has_internal = any(_is_internal_part_file(p) for p in tree_paths)
    is_pure = density >= AWESOME_EXTERNAL_DENSITY_THRESHOLD and not has_internal

    return AwesomeCheckResult(
        is_pure_awesome=is_pure,
        external_link_density=round(density, 4),
        external_repo_urls=external_urls,
        has_internal_parts=has_internal,
    )


def _is_internal_part_file(path: str) -> bool:
    lower = path.lower()
    if lower in {"readme.md", "license", "license.md", "contributing.md"}:
        return False
    if lower.endswith(CODE_EXTENSIONS):
        return True
    return any(
        lower.startswith(prefix)
        for prefix in ("prompts/", "specs/", "templates/", ".claude/", ".cursor/")
    )


def compress_file_tree(
    entries: Sequence[TreeEntry],
    max_candidates: int = MAX_TREE_CANDIDATES,
) -> list[TreeEntry]:
    """Filter noise files/directories and cap candidate paths to <= max_candidates."""
    filtered: list[TreeEntry] = []
    for entry in entries:
        if len(entry.path) > MAX_CHOICE_PATH_CHARS:
            continue
        lower = entry.path.lower()
        if any(lower.endswith(ext) for ext in NOISE_EXTENSIONS):
            continue
        if _is_noise_path(lower):
            continue
        if not (lower.endswith(ALLOWED_EXTENSIONS) or lower.endswith(".cursorrules")):
            continue
        filtered.append(entry)

    return _allocate_candidates(filtered, max_candidates)


def _allocate_candidates(entries: Sequence[TreeEntry], max_candidates: int) -> list[TreeEntry]:
    """Reserve slots for source code so docs cannot starve it, then interleave both lists."""
    code_entries = [e for e in entries if e.path.lower().endswith(CODE_EXTENSIONS)]
    ext_counts = Counter(_code_ext(e.path) for e in code_entries)
    dominant_ext = ext_counts.most_common(1)[0][0] if ext_counts else ""
    code = sorted(
        code_entries,
        key=lambda e: (
            _code_ext(e.path) != dominant_ext,
            e.path.count("/"),
            -_is_entrypoint(e.path),
            -e.size,
            e.path,
        ),
    )
    docs = sorted(
        (e for e in entries if not e.path.lower().endswith(CODE_EXTENSIONS)),
        key=lambda e: (-_signal_priority(e.path), -e.size, e.path),
    )
    code_quota = min(len(code), int(max_candidates * CODE_SLOT_RESERVE_RATIO))
    doc_quota = min(len(docs), max_candidates - code_quota)
    code_quota = min(len(code), max_candidates - doc_quota)
    picked_code, picked_docs = code[:code_quota], docs[:doc_quota]
    merged: list[TreeEntry] = []
    for idx in range(max(len(picked_code), len(picked_docs))):
        merged.extend(picked_code[idx : idx + 1])
        merged.extend(picked_docs[idx : idx + 1])
    return merged


def _code_ext(path: str) -> str:
    return "." + path.rsplit(".", 1)[-1].lower()


def _is_entrypoint(path: str) -> int:
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
    return int(stem in ENTRYPOINT_STEMS)


def _is_noise_path(lower_path: str) -> bool:
    if any(lower_path.startswith(prefix) for prefix in PRESERVED_PREFIXES):
        return False
    if lower_path.startswith("docs/") and not lower_path.startswith("docs/images/"):
        return False
    for noise_dir in NOISE_DIRS:
        if lower_path.startswith(noise_dir) or f"/{noise_dir}" in lower_path:
            return True
    return False


def _signal_priority(path: str) -> int:
    lower = path.lower()
    score = 0
    if "/" not in lower or any(lower.startswith(d) for d in PRIORITY_ROOT_DIRS):
        score += 2
    if any(kw in lower for kw in SIGNAL_KEYWORDS):
        score += 4
    return score


def _drop_short_table(match: re.Match[str]) -> str:
    visible = re.sub(r"\s+", " ", _ANY_TAG_RE.sub(" ", match.group(0))).strip()
    return "" if len(visible) <= NAV_TABLE_MAX_TEXT_CHARS else match.group(0)


def diet_readme(readme_text: str, max_chars: int = MAX_DIET_README_CHARS) -> str:
    """Strip badges, HTML layout tags, boilerplate sections, and duplicate CJK blocks."""
    text = _BADGE_LINE_RE.sub("", readme_text)
    text = _INLINE_BADGE_RE.sub("", text)
    text = _HTML_TABLE_RE.sub(_drop_short_table, text)
    text = _MD_IMAGE_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _NOISE_SECTION_RE.sub("", text)

    # Remove CJK (Chinese/Japanese) duplicate sections while preserving English and Korean.
    sections = re.split(r"(?m)(?=^#{1,4}\s+)", text)
    kept_sections: list[str] = []
    for sec in sections:
        if _is_cjk_duplicate_block(sec):
            continue
        kept_paragraphs = [
            para for para in sec.split("\n\n") if not _is_cjk_duplicate_block(para)
        ]
        cleaned_sec = "\n\n".join(p for p in kept_paragraphs if p.strip())
        if cleaned_sec:
            kept_sections.append(cleaned_sec)

    result = "\n\n".join(kept_sections)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    if len(result) <= max_chars:
        return result

    intro_cap = min(README_INTRO_RESERVE_CHARS, max_chars // 2)
    intro = result[:intro_cap].rstrip()
    picked_sections: list[str] = []
    remaining = max_chars - len(intro) - 2

    for sec in re.split(r"(?m)(?=^#{1,3}\s+)", result):
        sec_stripped = sec.strip()
        if not sec_stripped or sec_stripped in intro:
            continue
        first_line = sec_stripped.splitlines()[0].lower()
        if any(kw in first_line for kw in PRIORITY_README_HEADINGS):
            if remaining <= 150:
                break
            chunk = sec_stripped[:remaining].rstrip()
            picked_sections.append(chunk)
            remaining -= len(chunk) + 2

    if not picked_sections:
        return result[:max_chars].rstrip()

    combined = f"{intro}\n\n" + "\n\n".join(picked_sections)
    return combined[:max_chars].rstrip()


def _is_cjk_duplicate_block(block: str) -> bool:
    stripped = _CODE_FENCE_RE.sub("", block).strip()
    if not stripped:
        return False
    hangul_count = len(re.findall(r"[\uac00-\ud7af]", stripped))
    if hangul_count > 0:
        return False
    cjk_count = len(re.findall(r"[\u4e00-\u9fff\u3040-\u30ff]", stripped))
    return cjk_count >= 6 and (cjk_count / max(1, len(stripped))) >= 0.15


_UNCLOSED_FENCE_RE = re.compile(r"```[\s\S]*?(?:```|$)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_URL_RE = re.compile(r"\[([^\]]*)\]\([^)]+\)")
_RAW_URL_RE = re.compile(r"https?://\S+")
_EN_KO_CHAR_RE = re.compile(r"[A-Za-z\uac00-\ud7af]")
_FOREIGN_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\u0400-\u04ff\u0600-\u06ff]")


def _strip_non_prose(text: str) -> str:
    """Strip code fences (including unclosed trailing fences), inline code, URLs, and HTML."""
    cleaned = _UNCLOSED_FENCE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _MD_LINK_URL_RE.sub(r"\1", cleaned)
    cleaned = _RAW_URL_RE.sub(" ", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    return cleaned


def _evaluate_prose_language(text: str, *, min_foreign: int) -> tuple[bool, float, int]:
    prose = _strip_non_prose(text)
    en_ko = len(_EN_KO_CHAR_RE.findall(prose))
    foreign = len(_FOREIGN_CHAR_RE.findall(prose))
    total = en_ko + foreign
    if total == 0 or foreign < min_foreign:
        return True, 1.0, foreign
    ratio = en_ko / total
    return ratio >= TARGET_LANG_MIN_RATIO, ratio, foreign


def check_language_dominance(
    readme_text: str,
    *,
    description: str = "",
) -> tuple[bool, str]:
    """Ensure English/Korean prose dominance (>=70%) when non-target scripts exceed safe margins."""
    if description.strip():
        desc_ok, desc_ratio, desc_foreign = _evaluate_prose_language(
            description, min_foreign=FOREIGN_CHAR_MIN_DESC
        )
        if not desc_ok:
            return False, f"non_en_ko_dominant(desc_ratio={desc_ratio:.2f},foreign={desc_foreign})"

    readme_ok, readme_ratio, readme_foreign = _evaluate_prose_language(
        readme_text, min_foreign=FOREIGN_CHAR_MIN_README
    )
    if not readme_ok:
        return (
            False,
            f"non_en_ko_dominant(readme_ratio={readme_ratio:.2f},foreign={readme_foreign})",
        )
    return True, ""


def find_blocked_keyword(
    blocked_keywords: Sequence[str],
    *,
    repo_id: str,
    description: str = "",
    topics: Sequence[str] = (),
    readme_text: str = "",
) -> str | None:
    """Return the first active blocked keyword matched on word boundaries, or None."""
    if not blocked_keywords:
        return None
    haystack = "\n".join([repo_id, description, " ".join(topics), readme_text[:6000]])
    for raw_kw in blocked_keywords:
        kw = raw_kw.strip().lower()
        if not kw:
            continue
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(kw)}(?![A-Za-z0-9_])", re.IGNORECASE)
        if pattern.search(haystack):
            return kw
    return None


def root_manifest_is_empty(manifest_name: str | None, manifest_content: str | None) -> bool:
    """Return True when the root manifest is missing or declares no packages."""
    if not manifest_name or not manifest_content:
        return True
    return not _parse_manifest_packages(manifest_name, manifest_content)


def select_extra_manifest_paths(tree_paths: Sequence[str]) -> list[str]:
    """Pick up to MAX_EXTRA_MANIFESTS non-root manifests (workspace members) from the tree."""
    names = {n.lower() for n in MANIFEST_FILENAMES}
    picked: list[tuple[int, str]] = []
    for path in tree_paths:
        lower = path.lower()
        depth = path.count("/")
        if depth == 0 or depth > EXTRA_MANIFEST_MAX_SLASHES:
            continue
        if lower.rsplit("/", 1)[-1] not in names or _is_noise_path(lower):
            continue
        if any(token in lower for token in EXTRA_MANIFEST_SKIP_TOKENS):
            continue
        picked.append((depth, path))
    return [path for _, path in sorted(picked)[:MAX_EXTRA_MANIFESTS]]


def extract_dependency_weight(
    manifest_name: str | None,
    manifest_content: str | None,
    *,
    tree_paths: Sequence[str] = (),
    extra_manifests: Sequence[tuple[str, str]] = (),
) -> DependencyResult:
    """Parse the root manifest (plus workspace members when the root is empty) into weight 1-5."""
    has_root = bool(manifest_name and manifest_content)
    if not has_root and not extra_manifests:
        return DependencyResult(
            weight=1,
            package_count=0,
            heavy_packages=[],
            summary="0 packages (Pure Spec/Prompt/Workflow)",
        )

    root_name = manifest_name or ""
    packages = _parse_manifest_packages(root_name, manifest_content or "") if has_root else []
    used_extras = 0
    if not packages and extra_manifests:
        merged: dict[str, None] = {}
        for extra_name, extra_content in extra_manifests:
            for pkg in _parse_manifest_packages(extra_name, extra_content):
                merged[pkg] = None
        packages = list(merged)
        used_extras = len(extra_manifests)
    manifest_name = root_name or extra_manifests[0][0]
    heavy = sorted({pkg for pkg in packages if pkg.lower() in HEAVY_PACKAGES})
    count = len(packages)

    has_dynamic_py = False
    if manifest_name.lower() == "pyproject.toml" and count == 0:
        try:
            tdata = tomllib.loads(manifest_content)
            dyn = tdata.get("project", {}).get("dynamic", [])
            if isinstance(dyn, list) and "dependencies" in [str(d).lower() for d in dyn]:
                has_dynamic_py = True
        except tomllib.TOMLDecodeError:
            pass
    if not has_dynamic_py and manifest_name.lower() == "pyproject.toml" and count == 0:
        lower_tree = [p.lower() for p in tree_paths]
        if any(
            p == "setup.py" or p.startswith("requirements/") or p.endswith("/requirements.txt")
            for p in lower_tree
        ):
            has_dynamic_py = True

    if count == 0 and has_dynamic_py:
        return DependencyResult(
            weight=3,
            package_count=0,
            heavy_packages=[],
            summary=f"dynamic/external deps ({manifest_name})",
        )

    if count == 0:
        weight = 1
    elif heavy:
        weight = 5 if len(heavy) >= 2 or count > 15 else 4
    elif count <= 5:
        weight = 2
    elif count <= 15:
        weight = 3
    else:
        weight = 4

    heavy_note = f"; heavy: {', '.join(heavy)}" if heavy else ""
    workspace_note = f" + {used_extras} workspace manifests" if used_extras else ""
    summary = f"{count} packages ({manifest_name}{workspace_note}{heavy_note})"
    return DependencyResult(
        weight=weight,
        package_count=count,
        heavy_packages=heavy,
        summary=summary,
    )


def _parse_manifest_packages(manifest_name: str, content: str) -> list[str]:
    lower_name = manifest_name.lower()
    packages: list[str] = []

    if lower_name == "pyproject.toml":
        try:
            data = tomllib.loads(content)
            project_tbl = data.get("project", {})
            deps = list(project_tbl.get("dependencies", []) or [])
            opt_deps = project_tbl.get("optional-dependencies", {})
            if isinstance(opt_deps, dict):
                for group_vals in opt_deps.values():
                    if isinstance(group_vals, list):
                        deps.extend(group_vals)
            for dep in deps:
                name = re.split(r"[<>=!~;\[\s]", str(dep).strip(), maxsplit=1)[0]
                if name:
                    packages.append(name.lower())
            poetry_deps = data.get("tool", {}).get("poetry", {}).get("dependencies", {})
            if isinstance(poetry_deps, dict):
                for pkg_name in poetry_deps:
                    if str(pkg_name).lower() != "python":
                        packages.append(str(pkg_name).lower())
        except tomllib.TOMLDecodeError:
            pass
    elif lower_name == "requirements.txt":
        for line in content.splitlines():
            clean = line.split("#", 1)[0].strip()
            if not clean or clean.startswith("-"):
                continue
            name = re.split(r"[<>=!~;\[\s]", clean, maxsplit=1)[0]
            if name:
                packages.append(name.lower())
    elif lower_name == "package.json":
        try:
            data = json.loads(content)
            deps = data.get("dependencies", {})
            if isinstance(deps, dict):
                packages.extend(str(k).lower() for k in deps)
        except json.JSONDecodeError:
            pass
    elif lower_name == "cargo.toml":
        try:
            data = tomllib.loads(content)
            deps = data.get("dependencies", {})
            if isinstance(deps, dict):
                packages.extend(str(k).lower() for k in deps)
        except tomllib.TOMLDecodeError:
            pass
    elif lower_name == "go.mod":
        for match in re.finditer(r"^\s*([a-zA-Z0-9._-]+/[a-zA-Z0-9._/-]+)\s+v", content, re.M):
            packages.append(match.group(1).lower())
    elif lower_name == "cmakelists.txt":
        for match in re.finditer(r"find_package\(\s*([A-Za-z0-9_+-]+)", content, re.I):
            packages.append(match.group(1).lower())

    return sorted(set(packages))


def detect_static_flags(
    raw_tree_paths: Sequence[str],
    manifest_content: str | None = None,
    readme_text: str = "",
) -> StaticFlagsResult:
    """Detect positive short-circuit flags and raw static engineering facts."""
    lower_paths = [p.lower() for p in raw_tree_paths]
    manifest_lower = (manifest_content or "").lower()

    has_mcp = (
        "@modelcontextprotocol/sdk" in manifest_lower
        or "fastmcp" in manifest_lower
        or bool(re.search(r"""["']mcp["']|\bmcp\b""", manifest_lower))
        or '"mcpservers"' in readme_text.lower()
    )

    prompt_names = {"claude.md", "agents.md", "gemini.md", ".cursorrules"}
    has_prompts = any(
        p.rsplit("/", 1)[-1] in prompt_names
        or p.startswith(".cursor/rules/")
        or (p.startswith("prompts/") and p.endswith((".md", ".txt", ".yaml", ".yml")))
        for p in lower_paths
    )

    has_tests = any(p.startswith(("tests/", "test/")) or "/tests/" in p for p in lower_paths)
    has_ci = any(p.startswith(".github/workflows/") for p in lower_paths)
    has_license = any(
        p.rsplit("/", 1)[-1] in {"license", "license.md", "license.txt"} for p in lower_paths
    )
    has_linter = any(p.rsplit("/", 1)[-1] in _LINTER_FILES for p in lower_paths)

    template_count = sum(
        1
        for p in lower_paths
        if (
            p.startswith(("prompts/", "specs/", "templates/", ".claude/", ".cursor/"))
            or p.rsplit("/", 1)[-1] in prompt_names
        )
        and p.endswith((".md", ".mdc", ".yaml", ".yml", ".cursorrules"))
    )

    has_usage = bool(
        re.search(
            r"(?im)^#{1,4}\s+.*(?:usage|quickstart|getting\s+started|installation|examples?|사용법)",
            readme_text,
        )
    )

    return StaticFlagsResult(
        has_mcp_support=has_mcp,
        has_reusable_prompts=has_prompts,
        has_tests=has_tests,
        has_ci=has_ci,
        has_license=has_license,
        has_linter=has_linter,
        structured_template_count=template_count,
        has_usage_guide_section=has_usage,
    )


def preprocess_repository(
    repo_id: str,
    readme_text: str,
    tree_entries: Sequence[TreeEntry],
    *,
    archived: bool = False,
    is_template: bool = False,
    source_track: SourceTrack = "trend",
    min_stars: int = 0,
    manifest_name: str | None = None,
    manifest_content: str | None = None,
    extra_manifests: Sequence[tuple[str, str]] = (),
    stars: int = 0,
    forks: int = 0,
    main_language: str = "Unknown",
    pushed_days_ago: int = 0,
    created_days_ago: int = 0,
    open_issues_count: int = 0,
    has_releases: bool = False,
    description: str = "",
    topics: Sequence[str] = (),
    blocked_keywords: Sequence[str] = (),
) -> PreprocessResult:
    """Run the complete zero-token Stage 2a preprocessing pipeline."""
    _ = is_template  # Explicitly preserved: template repos are valid parts.
    base_static_metrics = StaticMetrics(
        stars=stars,
        forks=forks,
        main_language=main_language,
        pushed_days_ago=pushed_days_ago,
        created_days_ago=created_days_ago,
        open_issues_count=open_issues_count,
        has_releases=has_releases,
    )
    if archived:
        return PreprocessResult(
            repo_id=repo_id,
            dropped=True,
            drop_reason="archived",
            static_metrics=base_static_metrics,
        )
    if min_stars > 0 and source_track != "manual" and stars < min_stars:
        return PreprocessResult(
            repo_id=repo_id,
            dropped=True,
            drop_reason=f"below_min_stars({stars} < {min_stars})",
            static_metrics=base_static_metrics,
        )
    if source_track != "manual" and blocked_keywords:
        matched_kw = find_blocked_keyword(
            blocked_keywords,
            repo_id=repo_id,
            description=description,
            topics=topics,
            readme_text=readme_text,
        )
        if matched_kw is not None:
            return PreprocessResult(
                repo_id=repo_id,
                dropped=True,
                drop_reason=f"blocked_keyword({matched_kw})",
                static_metrics=base_static_metrics,
            )

    raw_paths = [e.path for e in tree_entries]
    awesome = filter_awesome_bookmark(readme_text, repo_id=repo_id, tree_paths=raw_paths)
    if awesome.is_pure_awesome and source_track != "manual":
        return PreprocessResult(
            repo_id=repo_id,
            dropped=True,
            drop_reason="pure_awesome_bookmark",
            is_pure_awesome=True,
            external_repo_urls=awesome.external_repo_urls,
            static_metrics=base_static_metrics,
        )

    cleaned_readme = diet_readme(readme_text)
    lang_target = cleaned_readme if cleaned_readme else readme_text
    lang_ok, lang_reason = check_language_dominance(lang_target, description=description)
    if not lang_ok and source_track != "manual":
        return PreprocessResult(
            repo_id=repo_id,
            dropped=True,
            drop_reason=lang_reason,
            diet_readme_text=cleaned_readme,
            static_metrics=base_static_metrics,
        )
    if len(cleaned_readme) < MIN_DIET_README_CHARS and source_track != "manual":
        return PreprocessResult(
            repo_id=repo_id,
            dropped=True,
            drop_reason=f"readme_too_short({len(cleaned_readme)} < {MIN_DIET_README_CHARS})",
            diet_readme_text=cleaned_readme,
            static_metrics=base_static_metrics,
        )

    compressed = compress_file_tree(tree_entries)
    if not compressed and source_track != "manual":
        return PreprocessResult(
            repo_id=repo_id,
            dropped=True,
            drop_reason="no_candidate_files",
            diet_readme_text=cleaned_readme,
            static_metrics=base_static_metrics,
        )

    dep = extract_dependency_weight(
        manifest_name, manifest_content, tree_paths=raw_paths, extra_manifests=extra_manifests
    )
    flags = detect_static_flags(
        raw_paths, manifest_content=manifest_content, readme_text=readme_text
    )

    candidate_paths = [e.path for e in compressed]
    auto_assigned = len(candidate_paths) <= SMALL_REPO_AUTO_LIMIT
    code_paths: list[str] = []
    prompt_paths: list[str] = []
    spec_paths: list[str] = []
    if auto_assigned:
        code_paths, prompt_paths, spec_paths = _classify_small_repo_paths(candidate_paths)

    static_metrics = StaticMetrics(
        stars=stars,
        forks=forks,
        main_language=main_language,
        dependency_weight=dep.weight,
        dependency_summary=dep.summary,
        has_tests=flags.has_tests,
        pushed_days_ago=pushed_days_ago,
        created_days_ago=created_days_ago,
        open_issues_count=open_issues_count,
        has_releases=has_releases,
        has_ci=flags.has_ci,
        has_license=flags.has_license,
        has_linter=flags.has_linter,
        structured_template_count=flags.structured_template_count,
        has_usage_guide_section=flags.has_usage_guide_section,
    )

    sandboxed = f"<untrusted_readme>\n{cleaned_readme}\n</untrusted_readme>"
    return PreprocessResult(
        repo_id=repo_id,
        description=description.strip(),
        topics=[str(t).strip() for t in topics if str(t).strip()],
        dropped=False,
        is_pure_awesome=awesome.is_pure_awesome,
        external_repo_urls=awesome.external_repo_urls,
        diet_readme_text=cleaned_readme,
        sandboxed_readme=sandboxed,
        candidate_paths=candidate_paths,
        auto_assigned_paths=auto_assigned,
        core_code_paths=code_paths,
        core_prompt_paths=prompt_paths,
        core_spec_paths=spec_paths,
        dependency=dep,
        has_mcp_support=flags.has_mcp_support,
        has_reusable_prompts=flags.has_reusable_prompts,
        static_metrics=static_metrics,
    )


def _classify_small_repo_paths(paths: Sequence[str]) -> tuple[list[str], list[str], list[str]]:
    code: list[str] = []
    prompts: list[str] = []
    specs: list[str] = []
    for path in paths:
        lower = path.lower()
        if lower.endswith(CODE_EXTENSIONS):
            code.append(path)
        elif "prompt" in lower:
            prompts.append(path)
        elif (
            lower.endswith((".mdc", ".cursorrules"))
            or any(
                k in lower
                for k in (
                    "spec",
                    "prd",
                    "plan",
                    "claude.md",
                    "agents.md",
                    "gemini.md",
                    "template",
                    "rule",
                )
            )
            or lower.startswith(("specs/", "templates/", ".claude/", ".cursor/"))
        ):
            specs.append(path)
        else:
            prompts.append(path)
    return code[:3], prompts[:2], specs[:2]
