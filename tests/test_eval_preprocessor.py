from eval.runner import evaluate_preprocessor


def test_evaluate_preprocessor_meets_benchmark_thresholds() -> None:
    report = evaluate_preprocessor()
    assert report["sample_count"] >= 5
    assert report["avg_compression_ratio"] >= 0.60
    assert report["keyword_retention_rate"] >= 0.95
    assert report["awesome_false_positive_rate"] == 0.0
    assert report["awesome_recall"] == 1.0
    assert report["passed"] is True
