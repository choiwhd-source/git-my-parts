from git_my_parts.extractor.slicer import MAX_FULL_BYTES, slice_content


def test_smart_preserves_docs_and_small_code_losslessly() -> None:
    md_text = "# PRD Template\n\n" + "\n".join(f"Line {i}" for i in range(600))
    res_md = slice_content("templates/PRD.md", md_text, mode="smart")
    assert res_md.was_sliced is False
    assert res_md.content == md_text

    small_py = "def hello() -> str:\n    return 'world'\n"
    res_small = slice_content("src/small.py", small_py, mode="smart")
    assert res_small.was_sliced is False
    assert res_small.content == small_py


def test_smart_python_ast_slicing_over_500_lines() -> None:
    lines = [
        '"""Module docstring for PDF parser."""',
        "import os",
        "from pathlib import Path",
        "",
        'SYSTEM_PROMPT = "You are a strict spec reviewer."',
        "",
        "class FastParser:",
        '    """Parses PDF tables."""',
        "    def parse(self, path: Path) -> str:",
    ]
    for i in range(520):
        lines.append(f"        val_{i} = {i} * 2")
    lines.append("        return 'done'")
    lines.append("")
    lines.append("def helper_fn(x: int) -> int:")
    lines.append('    """Helper docstring."""')
    lines.append("    return x + 1")

    large_py = "\n".join(lines)
    res = slice_content("src/large_parser.py", large_py, mode="smart")
    assert res.was_sliced is True
    assert len(res.content) <= len(large_py) * 0.50
    assert "Module docstring for PDF parser." in res.content
    assert "import os" in res.content
    assert 'SYSTEM_PROMPT = "You are a strict spec reviewer."' in res.content
    assert "class FastParser:" in res.content
    assert "def parse(self, path: Path) -> str:" in res.content
    assert "def helper_fn(x: int) -> int:" in res.content


def test_smart_non_python_signature_slicing_over_500_lines() -> None:
    ts_lines = [
        "import { Server } from '@modelcontextprotocol/sdk';",
        "export class McpAgent {",
        "  async runTask(input: string): Promise<string> {",
    ]
    for i in range(520):
        ts_lines.append(f"    const step_{i} = {i};")
    ts_lines.extend(["    return 'ok';", "  }", "}"])
    ts_lines.append("export async function createServer(): Promise<void> {")
    ts_lines.append("  return;")
    ts_lines.append("}")

    large_ts = "\n".join(ts_lines)
    res_ts = slice_content("src/agent.ts", large_ts, mode="smart")
    assert res_ts.was_sliced is True
    assert len(res_ts.content) <= len(large_ts) * 0.50
    assert "export class McpAgent" in res_ts.content
    assert "export async function createServer()" in res_ts.content

    cpp_lines = ["#include <vector>", "class MotorController {"]
    for i in range(510):
        cpp_lines.append(f"  int reg_{i} = {i};")
    cpp_lines.extend(["};", "void init_dma(int channel) {", "  return;", "}"])
    large_cpp = "\n".join(cpp_lines)
    res_cpp = slice_content("firmware/motor.cpp", large_cpp, mode="smart")
    assert res_cpp.was_sliced is True
    assert "class MotorController" in res_cpp.content
    assert "void init_dma(int channel)" in res_cpp.content


def test_full_cap_and_outline_mode() -> None:
    huge = "A" * (MAX_FULL_BYTES + 500)
    res_full = slice_content("README.md", huge, mode="full")
    assert len(res_full.content.encode("utf-8")) <= MAX_FULL_BYTES + 64
    assert "[truncated at 100KB]" in res_full.content

    md = "# Title\nIntro\n## Setup\nSteps\n### Env\nVars\n"
    res_outline = slice_content("README.md", md, mode="outline")
    assert "# Title" in res_outline.content
    assert "## Setup" in res_outline.content
    assert "Intro" not in res_outline.content
