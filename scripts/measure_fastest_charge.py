"""Measure the fastest observed SOC increase from existing local CSVs; no network."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any

from app.kpnet.monitoring_history import iter_charge_soc_points


def measure(paths: list[Path]) -> dict[str, Any]:
    if not paths or len(paths) > 64 or sum(p.stat().st_size for p in paths) > 64 * 1024 * 1024:
        raise ValueError("CSV evidence must be present and bounded")
    points = iter_charge_soc_points(paths)
    samples: list[tuple[float, datetime, datetime]] = []
    for (before, initial, _), (after, final, charge) in zip(points, points[1:]):
        hours = (after - before).total_seconds() / 3600
        if (0 < hours <= 2 and all(math.isfinite(v) for v in (initial, final, charge))
                and 0 <= initial < final <= 100 and final - initial >= 1 and charge > 0):
            samples.append(((final - initial) / hours, before, after))
    if not samples:
        raise ValueError("no valid observed charging interval")
    rate, before, after = max(samples)
    return {"schema_version": 1, "fastest_percent_per_hour": rate,
            "minimum_minutes_per_soc_point": 60 / rate, "sample_count": len(samples),
            "fastest_interval_start": before.isoformat(), "fastest_interval_end": after.isoformat(),
            "source_sha256": [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths],
            "limitation": "fastest observed net SOC increase, not a guaranteed physical upper bound"}


def measure_log(path: Path) -> dict[str, Any]:
    """Use fresh device timestamps, grouping by exact execution to avoid day gaps."""
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("log evidence exceeds bound")
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    groups: dict[str, list[tuple[datetime, float]]] = {}
    for row in rows:
        payload = row.get("jsonPayload", {})
        if payload.get("message") != "03-monitor-soc":
            continue
        soc, timestamp = payload.get("soc_percent"), payload.get("device_measured_at")
        execution = (row.get("labels") or {}).get("run.googleapis.com/execution_name")
        if (not isinstance(execution, str) or isinstance(soc, bool)
                or not isinstance(soc, (int, float)) or not math.isfinite(soc)
                or not 0 <= soc <= 100 or not isinstance(timestamp, str)):
            continue
        at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if at.utcoffset() is not None:
            groups.setdefault(execution, []).append((at, float(soc)))
    samples = []
    for points in groups.values():
        points.sort()
        for (before, initial), (after, final) in zip(points, points[1:]):
            hours = (after - before).total_seconds() / 3600
            if 0 < hours <= 2 and final - initial >= 1:
                samples.append(((final - initial) / hours, before, after))
    if not samples:
        raise ValueError("no valid realtime charging intervals")
    rate, before, after = max(samples)
    return {"schema_version": 1, "fastest_percent_per_hour": rate,
            "minimum_minutes_per_soc_point": 60 / rate, "sample_count": len(samples),
            "fastest_interval_start": before.isoformat(), "fastest_interval_end": after.isoformat(),
            "source_sha256": [hashlib.sha256(path.read_bytes()).hexdigest()],
            "source": "fresh-realtime-SOC-log", "execution_count": len(groups),
            "limitation": "fastest observed net SOC increase, not a guaranteed physical upper bound"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", action="append", type=Path)
    source.add_argument("--monitor-log", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = measure_log(args.monitor_log) if args.monitor_log else measure(args.csv)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("fastest_percent_per_hour", "sample_count")}))


if __name__ == "__main__":
    main()
