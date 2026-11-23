"""Benchmark evaluation runner for git-my-parts modules."""

import json
import math
import tempfile
import time
from pathlib import Path
from typing import Any

from git_my_parts.collector.preprocessor import TreeEntry, preprocess_repository
from git_my_parts.extractor.slicer import slice_content
from git_my_parts.models import PartRecord, RubricScores, StaticMetrics
from git_my_parts.scorer.fact_scorer import NON_CODE_COMPONENT_TYPES, compute_fact_scores
from git_my_parts.scorer.rubric_blender import QualitativeScores, blend_rubric_scores
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.dedup_grouper import assign_dedup_group
from git_my_parts.storage.hybrid_search import (
    HybridSearchEngine,
    LinearScoreFusion,
    SearchFilters,
    vector_to_blob,
)

_DEFAULT_PREPROCESSOR_DATASET = (
    Path(__file__).resolve().parent / "datasets" / "preprocessor_golden.json"
)
_DEFAULT_SCORER_DATASET = (
    Path(__file__).resolve().parent / "datasets" / "scorer_golden.json"
)
_DEFAULT_SEARCH_DEDUP_DATASET = (
    Path(__file__).resolve().parent / "datasets" / "search_dedup_golden.json"
)
_DEFAULT_SLICER_DATASET = (
    Path(__file__).resolve().parent / "datasets" / "slicer_golden.json"
)


def evaluate_preprocessor(dataset_path: Path | None = None) -> dict[str, Any]:
    """Evaluate preprocessor compression, signal retention, Awesome accuracy, and latency."""
    path = dataset_path or _DEFAULT_PREPROCESSOR_DATASET
    cases: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))

    compression_ratios: list[float] = []
    latencies_ms: list[float] = []
    keyword_hits = 0
    keyword_total = 0

    awesome_tp = 0
    awesome_fp = 0
    awesome_fn = 0
    awesome_tn = 0

    for case in cases:
        entries = [TreeEntry(**e) for e in case["tree_entries"]]
        raw_readme = case["readme_text"]
        t0 = time.perf_counter()
        result = preprocess_repository(
            repo_id=case["repo_id"],
            readme_text=raw_readme,
            tree_entries=entries,
            archived=case.get("archived", False),
            is_template=case.get("is_template", False),
            manifest_name=case.get("manifest_name"),
            manifest_content=case.get("manifest_content"),
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        expected_awesome = bool(case["expected_is_pure_awesome"])
        if expected_awesome and result.is_pure_awesome:
            awesome_tp += 1
        elif not expected_awesome and result.is_pure_awesome:
            awesome_fp += 1
        elif expected_awesome and not result.is_pure_awesome:
            awesome_fn += 1
        else:
            awesome_tn += 1

        if not case.get("expected_dropped", False):
            raw_len = max(1, len(raw_readme))
            comp_ratio = 1.0 - (len(result.diet_readme_text) / raw_len)
            compression_ratios.append(comp_ratio)

            for kw in case.get("expected_keywords", []):
                keyword_total += 1
                if kw in result.diet_readme_text:
                    keyword_hits += 1

    avg_compression = sum(compression_ratios) / max(1, len(compression_ratios))
    retention_rate = keyword_hits / max(1, keyword_total)
    non_awesome_total = awesome_fp + awesome_tn
    fp_rate = awesome_fp / max(1, non_awesome_total)
    recall = awesome_tp / max(1, awesome_tp + awesome_fn)
    avg_latency_ms = sum(latencies_ms) / max(1, len(latencies_ms))

    passed = (
        avg_compression >= 0.60
        and retention_rate >= 0.95
        and fp_rate == 0.0
        and recall == 1.0
    )

    return {
        "module": "preprocessor",
        "sample_count": len(cases),
        "avg_compression_ratio": round(avg_compression, 4),
        "keyword_retention_rate": round(retention_rate, 4),
        "awesome_false_positive_rate": round(fp_rate, 4),
        "awesome_recall": round(recall, 4),
        "avg_latency_ms": round(avg_latency_ms, 4),
        "passed": passed,
    }


def evaluate_scorer(dataset_path: Path | None = None) -> dict[str, Any]:
    """Evaluate Stage 3b bias, Tier 1 vs Tier 2 rank correlation, and gatekeeper accuracy."""
    path = dataset_path or _DEFAULT_SCORER_DATASET
    cases: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))

    t1_totals: list[float] = []
    t2_totals: list[float] = []
    code_valuable_scores: list[float] = []
    non_code_valuable_scores: list[float] = []

    tp = fp = fn = 0
    tax_correct = 0

    for case in cases:
        metrics = StaticMetrics(**case["static_metrics"])
        ctype = case["component_type"]
        fact = compute_fact_scores(metrics, ctype)
        s1 = blend_rubric_scores(fact, QualitativeScores(**case["tier1_qual"]))
        s2 = blend_rubric_scores(fact, QualitativeScores(**case["tier2_qual"]))
        t1_totals.append(s1.total_score)
        t2_totals.append(s2.total_score)

        expected_val = bool(case["expected_valuable"])
        if expected_val:
            if ctype in NON_CODE_COMPONENT_TYPES:
                non_code_valuable_scores.append(s1.total_score)
            else:
                code_valuable_scores.append(s1.total_score)

        threshold = 0.60 if ctype == "Planning_Spec_Workflow" else 0.70
        pred_val = float(case["tier1_prob"]) >= threshold
        if pred_val and expected_val:
            tp += 1
        elif pred_val and not expected_val:
            fp += 1
        elif not pred_val and expected_val:
            fn += 1

        if case["taxonomy_l2"] == case["expected_taxonomy_l2"]:
            tax_correct += 1

    code_mean = sum(code_valuable_scores) / max(1, len(code_valuable_scores))
    non_code_mean = sum(non_code_valuable_scores) / max(1, len(non_code_valuable_scores))
    type_bias_abs = abs(code_mean - non_code_mean)
    rho = _spearman_rho(t1_totals, t2_totals)
    mae = sum(abs(a - b) for a, b in zip(t1_totals, t2_totals, strict=True)) / max(1, len(cases))
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    tax_acc = tax_correct / max(1, len(cases))

    passed = (
        type_bias_abs <= 0.50
        and rho >= 0.85
        and precision >= 0.90
        and recall >= 0.90
        and tax_acc >= 0.90
    )

    return {
        "module": "scorer",
        "sample_count": len(cases),
        "type_bias_abs": round(type_bias_abs, 4),
        "tier_spearman_rho": round(rho, 4),
        "tier_mae": round(mae, 4),
        "is_valuable_precision": round(precision, 4),
        "is_valuable_recall": round(recall, 4),
        "taxonomy_l2_accuracy": round(tax_acc, 4),
        "passed": passed,
    }


def _spearman_rho(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 1.0
    rx = _ranks(xs)
    ry = _ranks(ys)
    d_sq = sum((a - b) ** 2 for a, b in zip(rx, ry, strict=True))
    return 1.0 - (6.0 * d_sq) / (n * (n * n - 1))


def _ranks(values: list[float]) -> list[float]:
    indexed = sorted(enumerate(values), key=lambda item: item[1])
    ranks = [0.0] * len(values)
    for rank_idx, (orig_idx, _) in enumerate(indexed, start=1):
        ranks[orig_idx] = float(rank_idx)
    return ranks


def evaluate_search(dataset_path: Path | None = None) -> dict[str, Any]:
    """Evaluate 3-stage hybrid search Recall@5, MRR, nDCG@5, and P95 latency."""
    path = dataset_path or _DEFAULT_SEARCH_DEDUP_DATASET
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory() as tmpdir:
        db = CatalogDB(Path(tmpdir) / "eval_search.db")
        db.initialize()
        for item in data["corpus"]:
            _insert_eval_part(db, item)
            if "duplicate_of" in item:
                assign_dedup_group(db, item["repo_id"])

        engine = HybridSearchEngine(db=db, fusion_strategy=LinearScoreFusion())
        hits = 0
        rr_sum = 0.0
        ndcg_sum = 0.0
        latencies_ms: list[float] = []

        for q in data["queries"]:
            flt = SearchFilters(**q.get("filters", {}), limit=5)
            t0 = time.perf_counter()
            matches = engine.search(q["query"], query_vector=q["query_vec"], filters=flt)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            ids = [m.repo_id for m in matches]
            target = q["expected_top_id"]
            if target in ids:
                hits += 1
                rank = ids.index(target) + 1
                rr_sum += 1.0 / rank
                ndcg_sum += 1.0 / math.log2(rank + 1)

        n = max(1, len(data["queries"]))
        recall_at_5 = hits / n
        mrr = rr_sum / n
        ndcg_at_5 = ndcg_sum / n
        sorted_lat = sorted(latencies_ms)
        p95_idx = min(len(sorted_lat) - 1, int(0.95 * len(sorted_lat)))
        p95_ms = sorted_lat[p95_idx] if sorted_lat else 0.0

    passed = recall_at_5 >= 0.90 and mrr >= 0.80 and ndcg_at_5 >= 0.85 and p95_ms < 10.0
    return {
        "module": "search",
        "query_count": len(data["queries"]),
        "recall_at_5": round(recall_at_5, 4),
        "mrr": round(mrr, 4),
        "ndcg_at_5": round(ndcg_at_5, 4),
        "p95_latency_ms": round(p95_ms, 4),
        "passed": passed,
    }


def evaluate_dedup(dataset_path: Path | None = None) -> dict[str, Any]:
    """Evaluate 4-condition duplicate grouping precision, recall, and 2-hop safety."""
    path = dataset_path or _DEFAULT_SEARCH_DEDUP_DATASET
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory() as tmpdir:
        db = CatalogDB(Path(tmpdir) / "eval_dedup.db")
        db.initialize()
        expected_dups: dict[str, str] = {}
        for item in data["corpus"]:
            _insert_eval_part(db, item)
            if "duplicate_of" in item:
                expected_dups[item["repo_id"]] = item["duplicate_of"]

        for item in data["corpus"]:
            assign_dedup_group(db, item["repo_id"])

        tp = fp = fn = tn = 0
        for item in data["corpus"]:
            rid = item["repo_id"]
            part = db.get_part(rid)
            assert part is not None
            exp_parent = expected_dups.get(rid)
            if exp_parent is not None:
                if part.primary_repo_id == exp_parent:
                    tp += 1
                else:
                    fn += 1
            else:
                if part.primary_repo_id is not None:
                    fp += 1
                else:
                    tn += 1

        with db.connect() as conn:
            two_hop = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM parts_catalog a
                    JOIN parts_catalog b ON a.primary_repo_id = b.repo_id
                    WHERE b.primary_repo_id IS NOT NULL
                    """
                ).fetchone()[0]
            )

    fp_rate = fp / max(1, fp + tn)
    dup_recall = tp / max(1, tp + fn)
    passed = fp_rate == 0.0 and dup_recall >= 0.90 and two_hop == 0
    return {
        "module": "dedup",
        "corpus_size": len(data["corpus"]),
        "false_merge_rate": round(fp_rate, 4),
        "duplicate_recall": round(dup_recall, 4),
        "two_hop_chains": two_hop,
        "passed": passed,
    }


def _insert_eval_part(db: CatalogDB, item: dict[str, Any]) -> None:
    s = float(item["total_score"])
    db.upsert_part(
        PartRecord(
            repo_id=item["repo_id"],
            url=f"https://github.com/{item['repo_id']}",
            source_track="trend",
            priority="P1",
            status="ANALYZED",
            static_metrics=StaticMetrics(
                stars=500,
                forks=50,
                main_language=item["language"],
                dependency_weight=item["dep_weight"],
            ),
            is_valuable_prob=0.9,
            has_mcp_support=item["has_mcp"],
            has_reusable_prompts=item["has_prompts"],
            component_type=item["component_type"],
            taxonomy_l1=item["taxonomy_l1"],
            taxonomy_l2=item["taxonomy_l2"],
            scores=RubricScores(
                quality=s,
                performance=s,
                trend=s,
                compatibility=s,
                maintenance=s,
                lightness=5.0 - item["dep_weight"] + 1.0 if item["dep_weight"] <= 4 else 1.0,
                future_value=s,
                total_score=s,
                confidence=0.9,
            ),
            one_line_pitch=item["pitch"],
            problem_solved=item["pitch"],
            key_features=item["features"],
            embedding_blob=vector_to_blob(item["vec"]),
        )
    )


def evaluate_slicer(dataset_path: Path | None = None) -> dict[str, Any]:
    """Evaluate multi-language smart slicing compression, symbol retention, and doc fidelity."""
    path = dataset_path or _DEFAULT_SLICER_DATASET
    cases: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))

    code_ratios: list[float] = []
    latencies_ms: list[float] = []
    symbol_hits = 0
    symbol_total = 0
    doc_total = 0
    doc_lossless = 0

    for case in cases:
        lines = [*case["header"], *([case["repeat_line"]] * case["repeat_count"]), *case["footer"]]
        raw_text = "\n".join(lines)
        t0 = time.perf_counter()
        res = slice_content(case["file_path"], raw_text, mode="smart")
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        if case.get("is_doc", False):
            doc_total += 1
            if res.content == raw_text and not res.was_sliced:
                doc_lossless += 1
        else:
            ratio = 1.0 - (len(res.content) / max(1, len(raw_text)))
            code_ratios.append(ratio)

        for sym in case["expected_symbols"]:
            symbol_total += 1
            if sym in res.content:
                symbol_hits += 1

    avg_code_comp = sum(code_ratios) / max(1, len(code_ratios))
    sym_rate = symbol_hits / max(1, symbol_total)
    doc_rate = doc_lossless / max(1, doc_total)
    avg_ms = sum(latencies_ms) / max(1, len(latencies_ms))
    passed = avg_code_comp >= 0.50 and sym_rate == 1.0 and doc_rate == 1.0

    return {
        "module": "slicer",
        "sample_count": len(cases),
        "avg_code_compression_ratio": round(avg_code_comp, 4),
        "symbol_retention_rate": round(sym_rate, 4),
        "doc_lossless_rate": round(doc_rate, 4),
        "avg_latency_ms": round(avg_ms, 4),
        "passed": passed,
    }


def format_report_markdown(report: dict[str, Any]) -> str:
    """Format an evaluation report dictionary as a concise Markdown table."""
    status = "PASS" if report.get("passed") else "FAIL"
    lines = [
        f"## Eval Report: {report.get('module', 'unknown')} ({status})",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
    ]
    for key, value in report.items():
        if key in {"module", "passed"}:
            continue
        lines.append(f"| {key} | {value} |")
    return "\n".join(lines)
