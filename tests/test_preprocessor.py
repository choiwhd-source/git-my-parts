from git_my_parts.collector.preprocessor import (
    MAX_TREE_CANDIDATES,
    TreeEntry,
    compress_file_tree,
    detect_static_flags,
    diet_readme,
    extract_dependency_weight,
    filter_awesome_bookmark,
    preprocess_repository,
    root_manifest_is_empty,
    select_extra_manifest_paths,
)


def test_filter_awesome_bookmark_distinguishes_external_vs_internal_toc() -> None:
    awesome_readme = "\n".join(
        [
            "# Awesome MCP",
            "- [A](https://github.com/org1/repo1) - tool 1",
            "- [B](https://github.com/org2/repo2) - tool 2",
            "- [C](https://github.com/org3/repo3) - tool 3",
            "- [D](https://github.com/org4/repo4) - tool 4",
            "- [E](https://github.com/org5/repo5) - tool 5",
        ]
    )
    res_awesome = filter_awesome_bookmark(
        readme_text=awesome_readme,
        repo_id="owner/awesome-mcp",
        tree_paths=["README.md", "LICENSE"],
    )
    assert res_awesome.is_pure_awesome is True
    assert len(res_awesome.external_repo_urls) == 5

    spec_toc_readme = "\n".join(
        [
            "# Spec-Driven Workflow",
            "- [PRD Template](./specs/prd.md)",
            "- [ADR Guide](./templates/adr.md)",
            "- [Claude Rules](https://github.com/owner/spec-kit/blob/main/.claude/CLAUDE.md)",
            "- [Ref](https://github.com/ext/ref1)",
        ]
    )
    res_spec = filter_awesome_bookmark(
        readme_text=spec_toc_readme,
        repo_id="owner/spec-kit",
        tree_paths=["README.md", "specs/prd.md", "templates/adr.md", ".claude/CLAUDE.md"],
    )
    assert res_spec.is_pure_awesome is False


def test_compress_file_tree_filters_noise_and_caps_at_250() -> None:
    entries = [
        TreeEntry(path="node_modules/pkg/index.js", size=5000),
        TreeEntry(path="tests/test_main.py", size=1200),
        TreeEntry(path=".github/workflows/ci.yml", size=800),
        TreeEntry(path="assets/logo.png", size=12000),
        TreeEntry(path="poetry.lock", size=50000),
        TreeEntry(path=".claude/CLAUDE.md", size=1500),
        TreeEntry(path=".cursor/rules/spec.mdc", size=1100),
        TreeEntry(path="docs/architecture.md", size=2400),
    ]
    for i in range(300):
        entries.append(TreeEntry(path=f"src/module_{i:03d}.py", size=100 + i))

    compressed = compress_file_tree(entries)
    paths = [e.path for e in compressed]

    assert len(compressed) <= MAX_TREE_CANDIDATES
    assert all("node_modules/" not in p for p in paths)
    assert all("tests/" not in p for p in paths)
    assert all(".github/" not in p for p in paths)
    assert all(not p.endswith(".png") and not p.endswith(".lock") for p in paths)
    assert ".claude/CLAUDE.md" in paths
    assert ".cursor/rules/spec.mdc" in paths
    assert "docs/architecture.md" in paths


def test_diet_readme_removes_noise_and_cjk_duplicates() -> None:
    noisy_readme = """
<div align="center">
  <img src="banner.png" width="200" />
</div>

[![Build](https://img.shields.io/badge/build-passing-green)](https://ci.example.com)

# FastMCP Parser

Fast, zero-GPU PDF to Markdown parser written in pure Python with FastMCP integration.

## Quickstart
```bash
uv add fastmcp-parser
```

## 中文说明
这是一个基于纯Python的快速PDF解析器，支持将表格转换为Markdown格式，无需GPU即可在本地高效运行。
支持多种文档格式和MCP协议集成，适合个人开发者和智能体工作流快速集成。

## 日本語
これは純粋なPythonで書かれた高速なPDFパーサーであり、GPUなしでテーブルをMarkdownに変換します。

## Contributors
Thanks to all contributors!

## Star History
[![Star History](https://api.star-history.com/svg?repos=o/r)](https://star-history.com)

## License
MIT License Copyright (c) 2026
"""
    cleaned = diet_readme(noisy_readme, max_chars=9000)
    assert "Fast, zero-GPU PDF to Markdown parser" in cleaned
    assert "uv add fastmcp-parser" in cleaned
    assert "img.shields.io" not in cleaned
    assert "<div" not in cleaned
    assert "这是一个基于" not in cleaned
    assert "これは純粋な" not in cleaned
    assert "## Contributors" not in cleaned
    assert "## Star History" not in cleaned
    assert "## License" not in cleaned


def test_extract_dependency_weight_across_ecosystems() -> None:
    pure_spec = extract_dependency_weight(manifest_name=None, manifest_content=None)
    assert pure_spec.weight == 1
    assert "Pure Spec/Prompt/Workflow" in pure_spec.summary

    light_py = extract_dependency_weight(
        manifest_name="pyproject.toml",
        manifest_content='[project]\ndependencies = ["httpx>=0.27", "pydantic>=2.0", "click"]\n',
    )
    assert light_py.weight == 2
    assert light_py.package_count == 3
    assert light_py.heavy_packages == []

    heavy_py = extract_dependency_weight(
        manifest_name="requirements.txt",
        manifest_content="torch==2.3.0\nplaywright\nlangchain\nhttpx\n",
    )
    assert heavy_py.weight >= 4
    assert "torch" in heavy_py.heavy_packages
    assert "playwright" in heavy_py.heavy_packages

    node_pkg = extract_dependency_weight(
        manifest_name="package.json",
        manifest_content='{"dependencies": {"@modelcontextprotocol/sdk": "^1.0.0", "zod": "^3.0"}}',
    )
    assert node_pkg.package_count == 2
    assert node_pkg.weight == 2


def test_extract_dependency_weight_detects_dynamic_and_poetry_pyproject() -> None:
    vllm_like = extract_dependency_weight(
        manifest_name="pyproject.toml",
        manifest_content='[project]\nname = "vllm"\ndynamic = ["dependencies"]\n',
        tree_paths=["pyproject.toml", "requirements/cuda.txt", "setup.py"],
    )
    assert vllm_like.weight >= 3
    assert "0 packages" not in vllm_like.summary

    poetry_pkg = extract_dependency_weight(
        manifest_name="pyproject.toml",
        manifest_content=(
            '[tool.poetry.dependencies]\npython = "^3.11"\n'
            'torch = "^2.3"\nhttpx = "^0.27"\n'
        ),
    )
    assert poetry_pkg.package_count == 2
    assert "torch" in poetry_pkg.heavy_packages
    assert poetry_pkg.weight >= 4


def test_detect_static_flags_and_metrics() -> None:
    raw_paths = [
        "README.md",
        "src/server.py",
        "tests/test_server.py",
        ".github/workflows/ci.yml",
        "LICENSE",
        "pyproject.toml",
        ".claude/CLAUDE.md",
        "prompts/review.md",
    ]
    res = detect_static_flags(
        raw_tree_paths=raw_paths,
        manifest_content='[project]\ndependencies = ["fastmcp>=2.0"]',
        readme_text="# Server\n## Usage\nRun `gmp-mcp`.\n```json\n{\"mcpServers\": {}}\n```",
    )
    assert res.has_mcp_support is True
    assert res.has_reusable_prompts is True
    assert res.has_tests is True
    assert res.has_ci is True
    assert res.has_license is True
    assert res.has_linter is True
    assert res.structured_template_count >= 2
    assert res.has_usage_guide_section is True


def test_preprocess_repository_rules_and_small_repo_auto_paths() -> None:
    # 1. Archived repo must be dropped
    archived = preprocess_repository(
        repo_id="o/archived",
        archived=True,
        is_template=False,
        readme_text="# Old\n" + ("word " * 80),
        tree_entries=[TreeEntry(path="main.py", size=500)],
    )
    assert archived.dropped is True
    assert archived.drop_reason == "archived"

    # 2. Template repo (non-archived) must NOT be dropped
    template_repo = preprocess_repository(
        repo_id="o/sdd-template",
        archived=False,
        is_template=True,
        readme_text="# SDD Template\n" + ("Clean spec-driven workflow template. " * 15),
        tree_entries=[
            TreeEntry(path="specs/PRD.md", size=1200),
            TreeEntry(path=".claude/CLAUDE.md", size=900),
            TreeEntry(path="prompts/architect.md", size=800),
        ],
    )
    assert template_repo.dropped is False
    assert template_repo.auto_assigned_paths is True
    assert "specs/PRD.md" in template_repo.core_spec_paths
    assert ".claude/CLAUDE.md" in template_repo.core_spec_paths
    assert "prompts/architect.md" in template_repo.core_prompt_paths
    assert template_repo.sandboxed_readme.startswith("<untrusted_readme>")
    assert template_repo.sandboxed_readme.endswith("</untrusted_readme>")

    # 3. Manual P0 repo bypasses short README and min_stars drops
    manual_p0 = preprocess_repository(
        repo_id="o/p0-short",
        archived=False,
        is_template=False,
        source_track="manual",
        min_stars=2000,
        stars=50,
        readme_text="# Tiny\nShort.",
        tree_entries=[TreeEntry(path="tool.py", size=300)],
    )
    assert manual_p0.dropped is False
    assert manual_p0.core_code_paths == ["tool.py"]

    # 4. Non-manual repo below min_stars is dropped at Stage 2a with zero tokens
    low_star = preprocess_repository(
        repo_id="o/low-star",
        archived=False,
        is_template=False,
        source_track="trend",
        min_stars=2000,
        stars=450,
        readme_text="# Small\n" + ("word " * 80),
        tree_entries=[TreeEntry(path="tool.py", size=300)],
    )
    assert low_star.dropped is True
    assert low_star.drop_reason == "below_min_stars(450 < 2000)"

    # 5. Paths > 128 chars or inside __tests__/ are excluded from candidate_paths
    long_path = "packages/sub/" + ("a" * 130) + ".py"
    jest_path = "packages/agent/src/__tests__/cassettes/sample.json"
    compressed = compress_file_tree(
        [
            TreeEntry(path=long_path, size=900),
            TreeEntry(path=jest_path, size=900),
            TreeEntry(path="src/core.py", size=400),
        ]
    )
    assert [e.path for e in compressed] == ["src/core.py"]


def test_stage2_drop_preserves_basic_static_metrics() -> None:
    dropped_short = preprocess_repository(
        repo_id="ocornut/imgui",
        readme_text="",
        tree_entries=[TreeEntry(path="imgui.cpp", size=1000)],
        source_track="trend",
        stars=65000,
        forks=11000,
        main_language="C++",
        pushed_days_ago=1,
        created_days_ago=3650,
    )
    assert dropped_short.dropped is True
    assert dropped_short.drop_reason == "readme_too_short(0 < 200)"
    assert dropped_short.static_metrics.stars == 65000
    assert dropped_short.static_metrics.forks == 11000
    assert dropped_short.static_metrics.main_language == "C++"

    dropped_stars = preprocess_repository(
        repo_id="o/low",
        readme_text="# Repo\n" + ("word " * 80),
        tree_entries=[TreeEntry(path="main.py", size=300)],
        source_track="trend",
        min_stars=2000,
        stars=450,
        forks=20,
        main_language="Python",
    )
    assert dropped_stars.dropped is True
    assert dropped_stars.static_metrics.stars == 450
    assert dropped_stars.static_metrics.forks == 20
    assert dropped_stars.static_metrics.main_language == "Python"

    dropped_awesome = preprocess_repository(
        repo_id="o/awesome-x",
        readme_text="\n".join(f"- [r{i}](https://github.com/a/b{i})" for i in range(10)),
        tree_entries=[TreeEntry(path="README.md", size=500)],
        source_track="trend",
        stars=5000,
        forks=300,
        main_language="Markdown",
    )
    assert dropped_awesome.dropped is True
    assert dropped_awesome.drop_reason == "pure_awesome_bookmark"
    assert dropped_awesome.static_metrics.stars == 5000
    assert dropped_awesome.static_metrics.forks == 300


def test_diet_readme_drops_navigation_card_table_and_markdown_images() -> None:
    readme = (
        "# Proj\n\n"
        '<table>\n<tr>\n<td><a href="docs/a.md"><img src="a.svg" alt="Start here" /></a><br/>'
        '<a href="docs/a.md">Start here</a></td>\n'
        '<td><a href="hw/README.md">Hardware</a></td>\n'
        '<td><a href="https://hf.co/m">Models</a></td>\n</tr>\n</table>\n\n'
        "![Hero banner alt](assets/hero.svg)\n\n"
        "Turns commodity WiFi signals into presence and vital sign sensing.\n"
    )
    result = diet_readme(readme)
    assert "Start here" not in result
    assert "Hardware" not in result
    assert "Hero banner alt" not in result
    assert "Turns commodity WiFi signals" in result


def test_diet_readme_keeps_data_table_with_long_text() -> None:
    cell = "Measured throughput across many configurations of the benchmark harness. "
    readme = "# P\n\n<table><tr><td>" + cell * 6 + "</td></tr></table>\n\nBody text here.\n"
    assert "Measured throughput" in diet_readme(readme)


def test_diet_readme_prioritizes_features_and_quickstart_over_middle_prose() -> None:
    intro = "# MyTool\n\n" + ("Intro overview text. " * 220)
    middle = "\n\n## Background Essay\n\n" + ("Long narrative filler. " * 350)
    features = "\n\n## Features\n\n- Fast AST parsing\n- Zero external daemon\n"
    quickstart = "\n\n## Quick Start\n\n`uv tool install mytool`\n"
    readme = intro + middle + features + quickstart

    cleaned = diet_readme(readme, max_chars=9000)
    assert len(cleaned) <= 9000
    assert "Intro overview text." in cleaned
    assert "## Features" in cleaned
    assert "Fast AST parsing" in cleaned
    assert "## Quick Start" in cleaned
    assert "uv tool install mytool" in cleaned


def test_compress_file_tree_reserves_slots_for_code_and_interleaves() -> None:
    entries = [TreeEntry(path=f"docs/research/note_{i:03d}.md", size=9000 - i) for i in range(400)]
    entries += [TreeEntry(path=f"crates/core/src/mod_{i:03d}.rs", size=50 + i) for i in range(300)]
    entries.append(TreeEntry(path="src/main.rs", size=10))

    compressed = compress_file_tree(entries)
    paths = [e.path for e in compressed]

    assert len(paths) == MAX_TREE_CANDIDATES
    assert sum(p.endswith(".rs") for p in paths) >= int(MAX_TREE_CANDIDATES * 0.4)
    assert "src/main.rs" in paths
    head = paths[:80]
    assert any(p.endswith(".rs") for p in head) and any(p.endswith(".md") for p in head)


def test_compress_file_tree_gives_unused_code_slots_back_to_docs() -> None:
    entries = [TreeEntry(path=f"docs/n_{i:03d}.md", size=100 + i) for i in range(300)]
    entries.append(TreeEntry(path="src/app.py", size=10))
    paths = [e.path for e in compress_file_tree(entries)]
    assert len(paths) == MAX_TREE_CANDIDATES
    assert "src/app.py" in paths


def test_compress_file_tree_prefers_dominant_code_language_over_shallow_scripts() -> None:
    entries = [TreeEntry(path=f"v2/crates/src/mod_{i:03d}.rs", size=100 + i) for i in range(200)]
    entries += [TreeEntry(path="install.sh", size=900), TreeEntry(path="ui/app.js", size=900)]
    paths = [e.path for e in compress_file_tree(entries)]
    assert sum(p.endswith(".rs") for p in paths) == 200


def test_select_extra_manifest_paths_skips_root_noise_and_caps() -> None:
    paths = [
        "package.json",
        "apps/web/package.json",
        "apps/api/package.json",
        "packages/ui/package.json",
        "packages/core/package.json",
        "node_modules/x/package.json",
        "examples/demo/package.json",
        "apps/web/src/deep/er/package.json",
        "README.md",
    ]
    assert select_extra_manifest_paths(paths) == [
        "apps/api/package.json",
        "apps/web/package.json",
        "packages/core/package.json",
    ]


def test_extract_dependency_weight_aggregates_workspace_manifests_when_root_empty() -> None:
    extras = [
        ("package.json", '{"dependencies": {"react": "1", "next": "1", "zod": "1"}}'),
        ("package.json", '{"dependencies": {"electron": "1", "zod": "1", "a": "1", "b": "1"}}'),
    ]
    dep = extract_dependency_weight(
        "package.json", '{"name": "root", "private": true}', extra_manifests=extras
    )
    assert dep.package_count == 6
    assert dep.weight == 3
    assert "+ 2 workspace manifests" in dep.summary

    no_root = extract_dependency_weight(None, None, extra_manifests=extras[:1])
    assert no_root.package_count == 3 and no_root.weight == 2


def test_extract_dependency_weight_ignores_extras_when_root_has_packages() -> None:
    dep = extract_dependency_weight(
        "package.json",
        '{"dependencies": {"zod": "1"}}',
        extra_manifests=[("package.json", '{"dependencies": {"react": "1", "next": "1"}}')],
    )
    assert dep.package_count == 1
    assert "workspace" not in dep.summary


def test_root_manifest_is_empty_detection() -> None:
    assert root_manifest_is_empty(None, None) is True
    assert root_manifest_is_empty("package.json", '{"name": "r"}') is True
    assert root_manifest_is_empty("package.json", '{"dependencies": {"a": "1"}}') is False


async def test_fetch_manifests_fetches_members_only_for_empty_root() -> None:
    import httpx

    from git_my_parts.collector.manifest_fetcher import fetch_manifests

    requested: list[str] = []
    bodies = {
        "/o/r/main/package.json": '{"name": "root"}',
        "/o/r/main/apps/web/package.json": '{"dependencies": {"react": "1"}}',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        body = bodies.get(request.url.path)
        return httpx.Response(200, text=body) if body else httpx.Response(404)

    paths = ["package.json", "apps/web/package.json", "apps/gone/package.json"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        got = await fetch_manifests(client, "o/r", "main", paths)
        assert got.root_name == "package.json"
        assert got.extras == [("package.json", '{"dependencies": {"react": "1"}}')]

        requested.clear()
        bodies["/o/r/main/package.json"] = '{"dependencies": {"a": "1"}}'
        got = await fetch_manifests(client, "o/r", "main", paths)
        assert got.extras == [] and requested == ["/o/r/main/package.json"]
