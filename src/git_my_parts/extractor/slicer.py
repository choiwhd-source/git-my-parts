"""Pure multi-language code and document smart slicer (no I/O)."""

import ast
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

SliceMode = Literal["smart", "full", "outline"]

SMART_LINE_THRESHOLD = 500
MAX_FULL_BYTES = 100 * 1024
FULL_PRESERVE_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".mdc",
    ".cursorrules",
    ".txt",
    ".yaml",
    ".yml",
)

_MD_HEADER_RE = re.compile(r"^\s{0,3}#{1,4}\s+.+$")
_NON_PY_SIG_RE = re.compile(
    r"^\s*(?:"
    r"import\s+|from\s+|#include\s+|#define\s+|package\s+|use\s+|"
    r"(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:class|interface|type|enum|struct|trait|impl|fn|func|function)\b|"
    r"(?:public|private|protected|static|async|virtual|inline)?\s*"
    r"[A-Za-z_][A-Za-z0-9_<>*&:,\s]*\s+[A-Za-z_][A-Za-z0-9_]*\s*\([^;]*\)\s*\{?"
    r")"
)


class SlicedContent(BaseModel):
    """Output of slice_content preserving metadata on compression."""

    model_config = ConfigDict(frozen=True)

    file_path: str
    mode: SliceMode
    content: str
    was_sliced: bool
    original_lines: int
    returned_lines: int


def slice_content(
    file_path: str,
    text: str,
    mode: SliceMode = "smart",
) -> SlicedContent:
    """Slice code or documentation according to the requested extraction mode."""
    orig_lines = text.splitlines()
    orig_count = len(orig_lines)

    if mode == "full":
        capped, truncated = _cap_bytes(text, MAX_FULL_BYTES)
        return SlicedContent(
            file_path=file_path,
            mode=mode,
            content=capped,
            was_sliced=truncated,
            original_lines=orig_count,
            returned_lines=len(capped.splitlines()),
        )

    lower = file_path.lower()
    is_doc = lower.endswith(FULL_PRESERVE_EXTENSIONS)

    if mode == "outline":
        outlined = _extract_outline(lower, text, is_doc)
        return SlicedContent(
            file_path=file_path,
            mode=mode,
            content=outlined,
            was_sliced=True,
            original_lines=orig_count,
            returned_lines=len(outlined.splitlines()),
        )

    # mode == "smart"
    if is_doc or orig_count <= SMART_LINE_THRESHOLD:
        capped, truncated = _cap_bytes(text, MAX_FULL_BYTES)
        return SlicedContent(
            file_path=file_path,
            mode=mode,
            content=capped,
            was_sliced=truncated,
            original_lines=orig_count,
            returned_lines=len(capped.splitlines()),
        )

    if lower.endswith(".py"):
        sliced = _slice_python_ast(text)
    else:
        sliced = _slice_non_python_signatures(text)

    return SlicedContent(
        file_path=file_path,
        mode=mode,
        content=sliced,
        was_sliced=True,
        original_lines=orig_count,
        returned_lines=len(sliced.splitlines()),
    )


def _cap_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return f"{truncated}\n... [truncated at 100KB]", True


def _extract_outline(lower_path: str, text: str, is_doc: bool) -> str:
    if is_doc:
        headers = [line for line in text.splitlines() if _MD_HEADER_RE.match(line)]
        return "\n".join(headers) if headers else "\n".join(text.splitlines()[:20])
    if lower_path.endswith(".py"):
        return _slice_python_ast(text, outline_only=True)
    return _slice_non_python_signatures(text)


def _slice_python_ast(text: str, *, outline_only: bool = False) -> str:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _slice_non_python_signatures(text)

    lines = text.splitlines()
    out: list[str] = []

    mod_doc = ast.get_docstring(tree)
    if mod_doc:
        out.append(f'"""{mod_doc}"""')

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and not outline_only:
            seg = ast.get_source_segment(text, node)
            if seg:
                out.append(seg)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and not outline_only:
            seg = ast.get_source_segment(text, node)
            if seg and len(seg) <= 1000:
                out.append(seg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.extend(_format_python_func(node, lines, indent=""))
        elif isinstance(node, ast.ClassDef):
            header = lines[node.lineno - 1]
            out.append(header)
            cls_doc = ast.get_docstring(node)
            if cls_doc:
                out.append(f'    """{cls_doc}"""')
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.extend(_format_python_func(item, lines, indent="    "))

    return "\n".join(out)


def _format_python_func(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    indent: str,
) -> list[str]:
    result: list[str] = []
    # Include multi-line signature up to the line ending with ':'
    sig_start = node.lineno - 1
    sig_end = sig_start
    while sig_end < len(lines) and not lines[sig_end].rstrip().endswith(":"):
        sig_end += 1
    result.extend(lines[sig_start : sig_end + 1])

    doc = ast.get_docstring(node)
    if doc:
        result.append(f'{indent}    """{doc}"""')
    result.append(f"{indent}    ...")
    return result


def _slice_non_python_signatures(text: str) -> str:
    kept = [line for line in text.splitlines() if _NON_PY_SIG_RE.match(line)]
    if not kept:
        return "\n".join(text.splitlines()[:80])
    return "\n".join(kept)
