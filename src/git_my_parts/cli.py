"""CLI entry point for git-my-parts (gmp)."""

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence

from eval.runner import (
    evaluate_dedup,
    evaluate_preprocessor,
    evaluate_scorer,
    evaluate_search,
    evaluate_slicer,
    format_report_markdown,
)
from git_my_parts.collector.community import CommunityCollector
from git_my_parts.collector.diagnostics import parse_github_repo_id
from git_my_parts.collector.evergreen import AwesomeSeedHarvester, EvergreenCollector
from git_my_parts.collector.feeds import CuratedFeedCollector
from git_my_parts.collector.github_trending import GitHubTrendingCollector
from git_my_parts.collector.migration import migrate_vault_seed
from git_my_parts.collector.trending import TrendCollector
from git_my_parts.config import get_settings
from git_my_parts.pipeline import RepoPipeline
from git_my_parts.scorer.self_audit import SelfAuditEngine
from git_my_parts.scorer.self_healing import (
    HealRunStats,
    QueueRunStats,
    SelfHealingWorker,
    rescore_analyzed_facts,
)
from git_my_parts.storage.db import CatalogDB

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower() in _LOOPBACK_HOSTS


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(prog="gmp", description="git-my-parts CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    eval_parser = subparsers.add_parser("eval", help="Run module-level benchmark evaluations")
    eval_parser.add_argument(
        "--module",
        choices=["preprocessor", "scorer", "search", "dedup", "slicer", "all"],
        default="all",
        help="Target module to evaluate",
    )
    eval_parser.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format",
    )

    analyze_parser = subparsers.add_parser(
        "analyze",
        help="Analyze a GitHub repository URL and store it in the local catalog",
    )
    analyze_parser.add_argument("url", help="GitHub repository URL")

    crawl_parser = subparsers.add_parser(
        "crawl",
        help="Collect proven GitHub repositories into the PENDING queue",
    )
    crawl_parser.add_argument(
        "--track",
        choices=[
            "trend",
            "evergreen",
            "community",
            "feeds",
            "seeds",
            "github_trending",
            "all",
        ],
        default="all",
        help="Collection track to execute",
    )
    crawl_parser.add_argument("--limit", type=int, default=20, help="Max repos per track")

    migrate_parser = subparsers.add_parser(
        "migrate-vault",
        help="Import seed repositories from legacy github_trend_vault database",
    )
    migrate_parser.add_argument(
        "--vault-db",
        default=r"data/vault_state.db",
        help="Path to legacy vault_state.db",
    )
    migrate_parser.add_argument("--min-stars", type=int, default=1000, help="Minimum star filter")

    heal_parser = subparsers.add_parser(
        "heal",
        help="Process PENDING queue (P0->P1->P2) and upgrade provisional scores",
    )
    heal_parser.add_argument("--pending-limit", type=int, default=10, help="Max PENDING items")
    heal_parser.add_argument(
        "--provisional-limit", type=int, default=5, help="Max provisional items to upgrade"
    )
    heal_parser.add_argument(
        "--reembed-all",
        action="store_true",
        help="Re-embed all ANALYZED parts with gemini-embedding-2",
    )
    heal_parser.add_argument(
        "--repair-summaries",
        action="store_true",
        help="Zero-token repair of list-string problem_solved summaries in SQLite & FTS5",
    )
    heal_parser.add_argument(
        "--rescore-facts",
        action="store_true",
        help="Zero-LLM-token rescoring of ANALYZED fact scores using current ScoringPolicy",
    )
    heal_parser.add_argument(
        "--refresh-github",
        action="store_true",
        help="Used with --rescore-facts to refresh GitHub metadata/tree/manifest before rescoring",
    )
    heal_parser.add_argument(
        "--reanalyze-limit",
        type=int,
        default=0,
        help="Max drifted parts (needs_reanalysis=1) to re-analyze using spare quota",
    )

    hygiene_parser = subparsers.add_parser(
        "hygiene",
        help="Zero-token ETag/TTL hygiene refresh, security scan, and backfill",
    )
    hygiene_parser.add_argument(
        "--backfill",
        action="store_true",
        help="Scan all ANALYZED repos (prioritizing metadata_refreshed_at IS NULL)",
    )
    hygiene_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max repos to check (default 25; 0=all when --backfill)",
    )
    hygiene_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run checks without mutating the SQLite database",
    )

    serve_parser = subparsers.add_parser(
        "serve",
        help="Run unified Web management console + remote /mcp ASGI server",
    )
    serve_parser.add_argument("--host", default=None, help="Bind host (default from Settings)")
    serve_parser.add_argument("--port", type=int, default=None, help="Bind port (default 8765)")
    serve_parser.add_argument(
        "--allow-insecure-no-auth",
        action="store_true",
        help="Allow binding to a non-loopback host without an auth token",
    )

    audit_parser = subparsers.add_parser(
        "audit",
        help="Run zero-token 4-dimension self-audit and optional Gemini Flash advisory",
    )
    audit_parser.add_argument("--no-ai", action="store_true", help="Skip LLM advisory call")
    audit_parser.add_argument("--format", choices=["markdown", "json"], default="markdown")

    backup_parser = subparsers.add_parser(
        "backup",
        help="Create a non-blocking SQLite WAL snapshot via VACUUM INTO",
    )
    backup_parser.add_argument(
        "--dir", default=None, help="Backup directory (default: data/backups)"
    )
    backup_parser.add_argument("--keep-days", type=int, default=7, help="Rolling retention days")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run CLI command and return process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "eval":
        reports = []
        if args.module in {"preprocessor", "all"}:
            reports.append(evaluate_preprocessor())
        if args.module in {"scorer", "all"}:
            reports.append(evaluate_scorer())
        if args.module in {"search", "all"}:
            reports.append(evaluate_search())
        if args.module in {"dedup", "all"}:
            reports.append(evaluate_dedup())
        if args.module in {"slicer", "all"}:
            reports.append(evaluate_slicer())

        if args.format == "json":
            print(json.dumps(reports, indent=2, ensure_ascii=False))
        else:
            for report in reports:
                print(format_report_markdown(report))

        return 0 if all(r.get("passed", False) for r in reports) else 1

    if args.command == "analyze":
        settings = get_settings()
        if not settings.gemini_api_key:
            print("ERROR: GEMINI_API_KEY is not configured.")
            return 1
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        pipeline = RepoPipeline(
            db=db,
            gemini_api_key=settings.gemini_api_key,
            github_token=settings.github_token,
        )
        repo_id = parse_github_repo_id(args.url)
        part = asyncio.run(pipeline.analyze(repo_id, f"https://github.com/{repo_id}"))
        summary = {
            "repo_id": part.repo_id,
            "status": part.status,
            "analyzed_by": part.analyzed_by,
            "is_provisional": part.is_provisional,
            "component_type": part.component_type,
            "taxonomy_l1": part.taxonomy_l1,
            "taxonomy_l2": part.taxonomy_l2,
            "total_score": part.scores.total_score,
            "one_line_pitch": part.one_line_pitch,
            "core_code_paths": part.core_code_paths,
            "core_prompt_paths": part.core_prompt_paths,
            "core_spec_paths": part.core_spec_paths,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    if args.command == "crawl":
        settings = get_settings()
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        result: dict[str, object] = {}
        if args.track in {"trend", "all"}:
            t_col = TrendCollector(db=db, github_token=settings.github_token)
            result["trend"] = asyncio.run(t_col.collect(limit=args.limit))
        if args.track in {"evergreen", "all"}:
            e_col = EvergreenCollector(db=db, github_token=settings.github_token)
            result["evergreen"] = asyncio.run(e_col.collect(limit=args.limit))
        if args.track in {"community", "all"}:
            c_col = CommunityCollector(db=db, github_token=settings.github_token)
            c_limit = min(args.limit, 10) if args.track == "all" else args.limit
            result["community"] = asyncio.run(c_col.collect(limit=c_limit))
        if args.track in {"feeds", "all"}:
            f_col = CuratedFeedCollector(db=db, github_token=settings.github_token)
            f_limit = min(args.limit, 10) if args.track == "all" else args.limit
            result["feeds"] = asyncio.run(f_col.collect(limit=f_limit))
        if args.track in {"seeds", "all"}:
            harvester = AwesomeSeedHarvester(db=db, github_token=settings.github_token)
            s_limit = min(args.limit, 10) if args.track == "all" else args.limit
            result["seeds"] = asyncio.run(
                harvester.harvest_active_seeds(per_seed_limit=3, total_limit=s_limit)
            )
        if args.track in {"github_trending", "all"}:
            g_col = GitHubTrendingCollector(db=db)
            g_limit = min(args.limit, 10) if args.track == "all" else args.limit
            try:
                result["github_trending"] = asyncio.run(g_col.collect(limit=g_limit))
            except Exception as exc:
                print(f"WARNING: github_trending crawl failed: {exc}", file=sys.stderr)
                result["github_trending"] = []
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.command == "migrate-vault":
        settings = get_settings()
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        stats = migrate_vault_seed(args.vault_db, db, min_stars=args.min_stars)
        print(stats.model_dump_json(indent=2))
        return 0

    if args.command == "heal":
        settings = get_settings()
        needs_llm = (
            args.pending_limit > 0
            or args.provisional_limit > 0
            or args.reanalyze_limit > 0
            or args.reembed_all
        )
        if needs_llm and not settings.gemini_api_key:
            print("ERROR: GEMINI_API_KEY is not configured.")
            return 1
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        repaired = db.repair_list_string_summaries() if args.repair_summaries else 0
        rescore_stats = (
            asyncio.run(
                rescore_analyzed_facts(
                    db,
                    refresh_github=args.refresh_github,
                    github_token=settings.github_token,
                )
            )
            if args.rescore_facts
            else None
        )
        if needs_llm:
            pipeline = RepoPipeline(
                db=db,
                gemini_api_key=settings.gemini_api_key,
                github_token=settings.github_token,
            )
            worker = SelfHealingWorker(db=db, pipeline=pipeline)
            pending_stats = asyncio.run(worker.process_pending_queue(limit=args.pending_limit))
            heal_stats = asyncio.run(worker.heal_provisional_parts(limit=args.provisional_limit))
            reanalyze_stats = (
                asyncio.run(worker.heal_reanalysis_queue(limit=args.reanalyze_limit))
                if args.reanalyze_limit > 0
                else HealRunStats()
            )
            reembedded = asyncio.run(pipeline.reembed_all_analyzed()) if args.reembed_all else 0
        else:
            pending_stats = QueueRunStats()
            heal_stats = HealRunStats()
            reanalyze_stats = HealRunStats()
            reembedded = 0
        payload: dict[str, object] = {
            "repaired_summaries": repaired,
            "pending": pending_stats.model_dump(),
            "provisional_upgrade": heal_stats.model_dump(),
            "reanalysis": reanalyze_stats.model_dump(),
            "reembedded": reembedded,
        }
        if rescore_stats is not None:
            payload["rescore_facts"] = rescore_stats.model_dump()
        print(
            json.dumps(
                payload,
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if args.command == "hygiene":
        from git_my_parts.scorer.hygiene_worker import run_hygiene_pass

        settings = get_settings()
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        eff_limit = args.limit if args.limit is not None else (0 if args.backfill else 25)
        stats = asyncio.run(
            run_hygiene_pass(
                db,
                github_token=settings.github_token,
                backfill=args.backfill,
                limit=eff_limit,
                dry_run=args.dry_run,
            )
        )
        print(stats.model_dump_json(indent=2))
        return 0

    if args.command == "serve":
        import uvicorn

        from git_my_parts.web.app import create_web_app

        settings = get_settings()
        host = args.host or settings.server_host
        port = args.port or settings.server_port
        has_token = bool(settings.mcp_bearer_token or settings.web_admin_token)
        if not _is_loopback_host(host) and not has_token and not args.allow_insecure_no_auth:
            print(
                f"Refusing to bind to non-loopback host {host!r} without "
                "GMP_MCP_BEARER_TOKEN or GMP_WEB_ADMIN_TOKEN configured. "
                "Bind to 127.0.0.1 (with tailscale serve) or pass --allow-insecure-no-auth.",
                file=sys.stderr,
            )
            return 1
        app = create_web_app()
        uvicorn.run(
            app,
            host=host,
            port=port,
            proxy_headers=True,
            forwarded_allow_ips="127.0.0.1,::1",
        )
        return 0

    if args.command == "audit":
        from google import genai

        from git_my_parts.scorer.self_audit import GeminiAuditAdvisor

        settings = get_settings()
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        advisor = (
            GeminiAuditAdvisor(genai.Client(api_key=settings.gemini_api_key))
            if (not args.no_ai and settings.gemini_api_key)
            else None
        )
        report = asyncio.run(SelfAuditEngine(db=db, advisor=advisor).run(use_ai=not args.no_ai))
        if args.format == "json":
            print(report.model_dump_json(indent=2))
        else:
            print(f"## Self-Audit Report (AI={report.used_ai})")
            print(f"- Analyzed: {report.metrics.total_analyzed}")
            print(f"- Used/Adopted: {report.metrics.used_or_adopted_count}")
            print(f"- Blind Spot Keywords: {report.metrics.keyword_blind_spots}")
            print(f"- False Negatives: {report.metrics.false_negative_counts}")
            print(f"- Feedback Tags: {report.metrics.feedback_tag_counts}")
            print("\n### Recommendations")
            for rec in report.recommendations:
                print(f"- {rec}")
        return 0

    if args.command == "backup":
        from pathlib import Path

        settings = get_settings()
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()
        backup_dir = Path(args.dir) if args.dir else None
        snap = db.backup_snapshot(backup_dir=backup_dir, keep_days=max(1, args.keep_days))
        print(f"Backup snapshot created: {snap}")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
