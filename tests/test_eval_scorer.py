from eval.runner import evaluate_scorer


def test_evaluate_scorer_meets_benchmark_thresholds() -> None:
    report = evaluate_scorer()
    assert report["sample_count"] >= 6
    assert report["type_bias_abs"] <= 0.50
    assert report["tier_spearman_rho"] >= 0.85
    assert report["is_valuable_precision"] >= 0.90
    assert report["is_valuable_recall"] >= 0.90
    assert report["taxonomy_l2_accuracy"] >= 0.90
    assert report["passed"] is True
