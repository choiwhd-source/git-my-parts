"""Tests for lightweight server resource CSV metrics loader and /system routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import PartsMcpService
from git_my_parts.storage.db import CatalogDB
from git_my_parts.web.app import create_web_app
from git_my_parts.web.metrics import (
    METRICS_CSV_HEADER,
    export_resource_csv,
    load_resource_samples,
    summarize_resource_samples,
)


def test_load_and_summarize_resource_samples(tmp_path: Path) -> None:
    metrics_dir = tmp_path / "metrics"
    assert load_resource_samples(metrics_dir, days=30) == []
    empty_summary = summarize_resource_samples([], days=30)
    assert empty_summary["sample_count"] == 0
    assert empty_summary["latest"] is None

    metrics_dir.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    old_ts = (now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d1_ts = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d2_ts1 = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d2_ts2 = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    header_line = ",".join(METRICS_CSV_HEADER)
    (metrics_dir / "resource_202611.csv").write_text(
        "\n".join(
            [
                header_line,
                f"{old_ts},0.10,0.10,300.0,600.0,100.0,150.0,0,200.0,40",
                f"{d1_ts},0.25,0.20,420.0,400.0,450.0,210.0,0,290.0,42",
                "bad,corrupted,row",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (metrics_dir / "resource_202612.csv").write_text(
        "\n".join(
            [
                header_line,
                f"{d2_ts1},0.85,0.60,560.0,250.0,490.0,220.0,1,295.0,43",
                f"{d2_ts2},0.30,0.35,440.0,380.0,460.0,215.0,0,292.0,43",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    samples = load_resource_samples(metrics_dir, days=30, now_utc=now)
    assert [s.timestamp_utc for s in samples] == [d1_ts, d2_ts1, d2_ts2]

    report = summarize_resource_samples(samples, days=30)
    assert report["sample_count"] == 3
    assert report["latest"]["timestamp_utc"] == d2_ts2
    assert report["summary"]["peak_mem_used_mb"] == 560.0
    assert report["summary"]["min_mem_avail_mb"] == 250.0
    assert report["summary"]["peak_gmp_server_mb"] == 220.0
    assert report["summary"]["peak_docker_mb"] == 295.0
    assert report["summary"]["peak_load_1m"] == 0.85
    assert report["crawl_impact"]["crawl_samples"] == 1
    assert report["crawl_impact"]["idle_samples"] == 2
    assert report["crawl_impact"]["crawl_avg_mem_mb"] == 560.0
    assert report["crawl_impact"]["idle_avg_mem_mb"] == 430.0
    assert len(report["daily"]) == 2
    assert report["daily"][0]["crawl_hits"] == 1

    csv_text = export_resource_csv(samples)
    lines = [ln.strip() for ln in csv_text.strip().splitlines()]
    assert lines[0] == header_line
    assert len(lines) == 4


def test_system_routes_and_metrics_api(tmp_path: Path) -> None:
    db = CatalogDB(db_path=tmp_path / "catalog.db")
    db.initialize()
    metrics_dir = tmp_path / "metrics"
    metrics_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    header_line = ",".join(METRICS_CSV_HEADER)
    (metrics_dir / "resource_current.csv").write_text(
        f"{header_line}\n{ts},0.42,0.38,447.0,357.0,481.0,217.0,0,295.9,45\n",
        encoding="utf-8",
    )

    service = PartsMcpService(
        db=db,
        fetcher=CodeFetcher(cache=LocalLruCache(tmp_path / "cache")),
    )
    app = create_web_app(db=db, service=service, bearer_token="secret123")
    headers = {"Authorization": "Bearer secret123"}

    with TestClient(app) as client:
        assert client.get("/system", follow_redirects=False).status_code == 303
        assert client.get("/api/metrics", follow_redirects=False).status_code == 303

        page = client.get("/system?days=7", headers=headers)
        assert page.status_code == 200
        assert "217.0" in page.text
        assert "295.9" in page.text
        assert "/api/metrics/csv?days=7" in page.text

        api_json = client.get("/api/metrics?days=30", headers=headers)
        assert api_json.status_code == 200
        payload = api_json.json()
        assert payload["sample_count"] == 1
        assert payload["latest"]["gmp_server_mb"] == 217.0

        api_csv = client.get("/api/metrics/csv?days=30", headers=headers)
        assert api_csv.status_code == 200
        assert "text/csv" in api_csv.headers["content-type"]
        assert "gmp_resources_30d.csv" in api_csv.headers["content-disposition"]
        assert "217.0" in api_csv.text
