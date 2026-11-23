from eval.runner import evaluate_slicer


def test_evaluate_slicer_meets_benchmark_thresholds() -> None:
    report = evaluate_slicer()
    assert report["sample_count"] >= 4
    assert report["avg_code_compression_ratio"] >= 0.50
    assert report["symbol_retention_rate"] == 1.0
    assert report["doc_lossless_rate"] == 1.0
    assert report["passed"] is True
