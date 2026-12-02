"""Lightweight pure-Python loader and analyzer for 30-day rolling resource CSVs."""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

METRICS_CSV_HEADER: tuple[str, ...] = (
    "timestamp_utc",
    "load_1m",
    "load_5m",
    "mem_used_mb",
    "mem_avail_mb",
    "swap_used_mb",
    "gmp_server_mb",
    "gmp_crawl_active",
    "docker_mb",
    "disk_used_pct",
)


class ResourceSample(BaseModel):
    """Single 10-minute server resource snapshot parsed from CSV."""

    model_config = ConfigDict(frozen=True)

    timestamp_utc: str
    load_1m: float
    load_5m: float
    mem_used_mb: float
    mem_avail_mb: float
    swap_used_mb: float
    gmp_server_mb: float
    gmp_crawl_active: bool
    docker_mb: float
    disk_used_pct: int


def clamp_metrics_days(days: int) -> int:
    """Clamp requested metrics window to [1..35] days."""
    return max(1, min(35, int(days)))


def _parse_iso_utc(raw: str) -> datetime | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _parse_row(row: dict[str, str | None]) -> ResourceSample | None:
    ts = str(row.get("timestamp_utc") or "").strip()
    if _parse_iso_utc(ts) is None:
        return None
    try:
        return ResourceSample(
            timestamp_utc=ts,
            load_1m=float(row["load_1m"] or 0.0),
            load_5m=float(row["load_5m"] or 0.0),
            mem_used_mb=float(row["mem_used_mb"] or 0.0),
            mem_avail_mb=float(row["mem_avail_mb"] or 0.0),
            swap_used_mb=float(row["swap_used_mb"] or 0.0),
            gmp_server_mb=float(row["gmp_server_mb"] or 0.0),
            gmp_crawl_active=str(row["gmp_crawl_active"] or "0").strip() == "1",
            docker_mb=float(row["docker_mb"] or 0.0),
            disk_used_pct=int(float(row["disk_used_pct"] or 0)),
        )
    except (KeyError, TypeError, ValueError):
        return None


def load_resource_samples(
    metrics_dir: Path,
    *,
    days: int = 30,
    now_utc: datetime | None = None,
) -> list[ResourceSample]:
    """Load and deduplicate resource snapshots within the last `days` days."""
    if not metrics_dir.exists() or not metrics_dir.is_dir():
        return []

    clamped = clamp_metrics_days(days)
    ref_now = now_utc or datetime.now(tz=UTC)
    cutoff = ref_now - timedelta(days=clamped)

    by_ts: dict[str, ResourceSample] = {}
    for csv_path in sorted(metrics_dir.glob("resource_*.csv")):
        try:
            text = csv_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            sample = _parse_row(row)
            if sample is None:
                continue
            dt = _parse_iso_utc(sample.timestamp_utc)
            if dt is None or dt < cutoff:
                continue
            by_ts[sample.timestamp_utc] = sample

    return [by_ts[k] for k in sorted(by_ts.keys())]


def _avg(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 1) if values else 0.0


def summarize_resource_samples(
    samples: Sequence[ResourceSample],
    *,
    days: int = 30,
) -> dict[str, Any]:
    """Compute summary KPIs, crawl vs idle impact, daily peaks, and recent rows."""
    clamped = clamp_metrics_days(days)
    if not samples:
        return {
            "days": clamped,
            "sample_count": 0,
            "latest": None,
            "summary": None,
            "crawl_impact": {
                "crawl_samples": 0,
                "idle_samples": 0,
                "crawl_avg_mem_mb": 0.0,
                "idle_avg_mem_mb": 0.0,
                "crawl_avg_load_1m": 0.0,
                "idle_avg_load_1m": 0.0,
            },
            "daily": [],
            "recent": [],
        }

    latest = samples[-1]
    crawl_rows = [s for s in samples if s.gmp_crawl_active]
    idle_rows = [s for s in samples if not s.gmp_crawl_active]

    daily_map: dict[str, list[ResourceSample]] = {}
    for s in samples:
        day_key = s.timestamp_utc[:10]
        daily_map.setdefault(day_key, []).append(s)

    daily: list[dict[str, Any]] = []
    for day_key in sorted(daily_map.keys(), reverse=True):
        rows = daily_map[day_key]
        daily.append(
            {
                "date": day_key,
                "samples": len(rows),
                "avg_mem_used_mb": _avg([r.mem_used_mb for r in rows]),
                "peak_mem_used_mb": round(max(r.mem_used_mb for r in rows), 1),
                "peak_swap_used_mb": round(max(r.swap_used_mb for r in rows), 1),
                "peak_gmp_server_mb": round(max(r.gmp_server_mb for r in rows), 1),
                "peak_docker_mb": round(max(r.docker_mb for r in rows), 1),
                "peak_load_1m": round(max(r.load_1m for r in rows), 2),
                "crawl_hits": sum(1 for r in rows if r.gmp_crawl_active),
            }
        )

    return {
        "days": clamped,
        "sample_count": len(samples),
        "latest": latest.model_dump(),
        "summary": {
            "avg_mem_used_mb": _avg([s.mem_used_mb for s in samples]),
            "peak_mem_used_mb": round(max(s.mem_used_mb for s in samples), 1),
            "min_mem_avail_mb": round(min(s.mem_avail_mb for s in samples), 1),
            "peak_swap_used_mb": round(max(s.swap_used_mb for s in samples), 1),
            "avg_gmp_server_mb": _avg([s.gmp_server_mb for s in samples]),
            "peak_gmp_server_mb": round(max(s.gmp_server_mb for s in samples), 1),
            "avg_docker_mb": _avg([s.docker_mb for s in samples]),
            "peak_docker_mb": round(max(s.docker_mb for s in samples), 1),
            "peak_load_1m": round(max(s.load_1m for s in samples), 2),
            "disk_used_pct": latest.disk_used_pct,
        },
        "crawl_impact": {
            "crawl_samples": len(crawl_rows),
            "idle_samples": len(idle_rows),
            "crawl_avg_mem_mb": _avg([s.mem_used_mb for s in crawl_rows]),
            "idle_avg_mem_mb": _avg([s.mem_used_mb for s in idle_rows]),
            "crawl_avg_load_1m": (
                round(sum(s.load_1m for s in crawl_rows) / len(crawl_rows), 2)
                if crawl_rows
                else 0.0
            ),
            "idle_avg_load_1m": (
                round(sum(s.load_1m for s in idle_rows) / len(idle_rows), 2)
                if idle_rows
                else 0.0
            ),
        },
        "daily": daily,
        "recent": [s.model_dump() for s in reversed(samples[-30:])],
    }


def export_resource_csv(samples: Sequence[ResourceSample]) -> str:
    """Serialize resource samples back into a single downloadable CSV string."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(METRICS_CSV_HEADER)
    for s in samples:
        writer.writerow(
            [
                s.timestamp_utc,
                f"{s.load_1m:.2f}",
                f"{s.load_5m:.2f}",
                f"{s.mem_used_mb:.1f}",
                f"{s.mem_avail_mb:.1f}",
                f"{s.swap_used_mb:.1f}",
                f"{s.gmp_server_mb:.1f}",
                "1" if s.gmp_crawl_active else "0",
                f"{s.docker_mb:.1f}",
                str(s.disk_used_pct),
            ]
        )
    return buf.getvalue()
