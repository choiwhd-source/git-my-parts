"""Tests for features cherry-picked from dev_knowledge_vault_plan.md."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from git_my_parts.collector.preprocessor import (
    TreeEntry,
    check_language_dominance,
    preprocess_repository,
)
from git_my_parts.models import PartRecord, RubricScores
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.hybrid_search import Fts5KeywordRetriever


def test_language_dominance_rejects_chinese_repo() -> None:
    zh_readme = (
        "# 中文开源工具\n\n"
        "这是一个专门用于自动化部署和监控的本地工具集，支持多种插件扩展与配置管理。"
        "项目提供了完整的命令行接口和详细的中文使用文档，适合国内团队快速上手使用。\n\n"
        "## 安装步骤\n\n请先安装运行环境并配置本地参数文件后启动服务。\n"
    )
    ok, reason = check_language_dominance(zh_readme, description="自动化部署监控工具")
    assert ok is False
    assert reason.startswith("non_en_ko_dominant")

    res = preprocess_repository(
        "owner/zh-tool",
        zh_readme,
        [TreeEntry(path="main.py", size=1200)],
        source_track="trend",
        description="自动化部署监控工具",
    )
    assert res.dropped is True
    assert res.drop_reason.startswith("non_en_ko_dominant")


def test_language_dominance_strips_unclosed_code_fence() -> None:
    # Even if an unclosed ``` fence at the end has many English identifiers,
    # it must be stripped so a Chinese-only repo cannot sneak through.
    zh_with_unclosed_fence = (
        "# 中文工具\n\n"
        "这是一个完整的中文项目说明文档，包含安装、配置、调试与部署说明，适合本地开发团队使用。"
        "项目提供了完整的命令行接口和详细的中文使用文档，支持多种插件扩展与配置管理。\n"
        "```python\n"
        "def very_long_english_identifier_function_name_for_testing():\n"
        "    return 'abcdefghijklmnopqrstuvwxyz_abcdefghijklmnopqrstuvwxyz'\n"
    )
    ok, _ = check_language_dominance(zh_with_unclosed_fence, description="")
    assert ok is False


def test_language_dominance_allows_english_with_cjk_links_and_korean() -> None:
    en_with_links = (
        "# Fast MCP Server\n\n"
        "[简体中文](README_zh.md) | [日本語](README_ja.md)\n\n"
        "A lightweight Python MCP server for local codebase indexing and semantic search. "
        "It supports stdio and streamable HTTP transports with zero external services.\n"
    )
    ok_en, _ = check_language_dominance(en_with_links, description="Lightweight MCP server")
    assert ok_en is True

    ko_readme = (
        "# 한국어 개발 도구\n\n"
        "이 프로젝트는 로컬 SQLite FTS5와 Python 3.11을 활용해 오픈소스 부품을 "
        "빠르게 검색하고 추출할 수 있는 MCP 서버입니다.\n"
    )
    ok_ko, _ = check_language_dominance(ko_readme, description="오픈소스 부품 검색 MCP")
    assert ok_ko is True


def test_language_dominance_bypassed_for_manual_track() -> None:
    zh_readme = "这是一个专门用于自动化部署和监控的本地工具集，支持多种插件扩展与配置管理。" * 4
    res = preprocess_repository(
        "owner/zh-manual",
        zh_readme,
        [TreeEntry(path="main.py", size=1200)],
        source_track="manual",
        description="自动化部署监控工具",
    )
    assert res.dropped is False


def test_fts5_delimiter_insensitive_fallback(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    part = PartRecord(
        repo_id="owner/bug-hunter",
        url="https://github.com/owner/bug-hunter",
        source_track="trend",
        status="ANALYZED",
        component_type="Code_Tool",
        taxonomy_l1="04_Dev_Tools",
        taxonomy_l2="debugging_testing",
        one_line_pitch="BugHunter static analyzer for Python",
        problem_solved="Finds bugs automatically",
        key_features=["bughunter", "static-analysis"],
        scores=RubricScores(
            quality=4.0,
            performance=4.0,
            trend=4.0,
            compatibility=4.0,
            maintenance=4.0,
            lightness=4.0,
            future_value=4.0,
            total_score=4.0,
            confidence=0.9,
        ),
    )
    db.upsert_part(part)

    retriever = Fts5KeywordRetriever()
    with db.connect() as conn:
        scores = retriever.score(conn, "bug hunter", ["owner/bug-hunter"], bm25_k=2.0)
    assert scores["owner/bug-hunter"] > 0.0


def test_db_backup_snapshot_and_rolling_prune(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    # Seed an old backup file (10 days ago) that should be pruned when keep_days=7.
    old_file = backup_dir / "catalog_20200101.db"
    old_file.write_bytes(b"old")
    old_ts = (datetime.now(UTC) - timedelta(days=10)).timestamp()
    import os

    os.utime(old_file, (old_ts, old_ts))

    snap = db.backup_snapshot(backup_dir=backup_dir, keep_days=7)
    assert snap.exists()
    assert snap.stat().st_size > 0
    assert not old_file.exists()


def test_blocked_keyword_word_boundary_drops_match_without_false_positive() -> None:
    readme = "A trading automation tool with clean CLI support and detailed documentation." * 5
    res_blocked = preprocess_repository(
        "owner/crypto-bot",
        readme,
        [TreeEntry(path="main.py", size=1200)],
        source_track="trend",
        description="Crypto arbitrage helper",
        blocked_keywords=["crypto", "go"],
    )
    assert res_blocked.dropped is True
    assert res_blocked.drop_reason == "blocked_keyword(crypto)"

    # Word boundary protects 'go' from matching inside 'google'
    res_safe = preprocess_repository(
        "owner/google-mcp",
        "A Google Calendar MCP server with comprehensive tooling and docs." * 5,
        [TreeEntry(path="server.py", size=1200)],
        source_track="trend",
        description="Google MCP integration",
        blocked_keywords=["crypto", "go"],
    )
    assert res_safe.dropped is False

    res_manual = preprocess_repository(
        "owner/crypto-bot",
        readme,
        [TreeEntry(path="main.py", size=1200)],
        source_track="manual",
        description="Crypto arbitrage helper",
        blocked_keywords=["crypto", "go"],
    )
    assert res_manual.dropped is False


def test_classify_org_tier_and_db_org_filter(tmp_path: Path) -> None:
    from git_my_parts.models import classify_org_tier

    assert classify_org_tier("anthropics/claude-quickstarts") == (
        "ENTERPRISE_OFFICIAL",
        "Anthropic",
    )
    assert classify_org_tier("ChromeDevTools/chrome-devtools-mcp") == (
        "ENTERPRISE_OFFICIAL",
        "Google",
    )
    assert classify_org_tier("n8n-io/n8n") == ("VERIFIED_TEAM", "n8n")
    assert classify_org_tier("random-user/my-tool") == ("COMMUNITY", "")

    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    for rid in (
        "anthropics/claude-quickstarts",
        "n8n-io/n8n",
        "random-user/my-tool",
    ):
        db.upsert_part(
            PartRecord(
                repo_id=rid,
                url=f"https://github.com/{rid}",
                status="ANALYZED",
                scores=RubricScores(total_score=4.0),
            )
        )

    assert db.count_parts(org_tier="official") == 1
    assert [p.repo_id for p in db.list_parts(org_tier="official")] == [
        "anthropics/claude-quickstarts"
    ]
    assert db.count_parts(org_tier="official_or_verified") == 2
