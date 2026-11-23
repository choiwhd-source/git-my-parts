from eval.runner import evaluate_dedup, evaluate_search


def test_evaluate_search_and_dedup_meet_benchmarks() -> None:
    search_report = evaluate_search()
    assert search_report["recall_at_5"] >= 0.90
    assert search_report["mrr"] >= 0.80
    assert search_report["ndcg_at_5"] >= 0.85
    assert search_report["p95_latency_ms"] < 10.0
    assert search_report["passed"] is True

    dedup_report = evaluate_dedup()
    assert dedup_report["false_merge_rate"] == 0.0
    assert dedup_report["duplicate_recall"] >= 0.90
    assert dedup_report["two_hop_chains"] == 0
    assert dedup_report["passed"] is True
