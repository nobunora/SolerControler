"""Measure the fastest observed SOC increase from existing local CSVs; no network."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import datetime
from app.runtime.charge_resume_policy import night_curve_limit_seconds
from app.runtime.night_soc_time_contract import FORCED_MONITOR_CUTOFF
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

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


def measure_night_curves(path: Path | None) -> dict[str, Any]:
    """Build complete night paths; no daytime, partial stops or extrapolation."""
    if path is None or path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("bounded monitor log required")
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    groups: dict[tuple[str, float], list[tuple[datetime, float]]] = {}
    terminals: dict[tuple[str, float], int] = {}
    for row in rows:
        data = row.get("jsonPayload", {})
        if data.get("message") == "03-terminal-audit":
            if data.get("stop_reason") == "target_reached" and data.get("standby_outcome") == "success":
                key = (data["plan_date"], float(data["target_soc_percent"]))
                terminals[key] = terminals.get(key, 0) + 1
        if data.get("message") != "03-monitor-soc" or data.get("source") != "realtime":
            continue
        value, stamp, target = data.get("soc_percent"), data.get("device_measured_at"), data.get("target_soc_percent")
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                or not 0 <= value <= 100 or not isinstance(stamp, str)
                or isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target)):
            continue
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if at.utcoffset() is None:
            continue
        at = at.astimezone(ZoneInfo("Asia/Tokyo"))
        if at.time() >= FORCED_MONITOR_CUTOFF:
            continue
        groups.setdefault((at.date().isoformat(), float(target)), []).append((at, float(value)))
    curves = []
    dates = []
    targets = []
    starts_at = []
    for key, points in sorted(groups.items()):
        points = sorted(set(points))
        if terminals.get(key) != 1 or len(points) < 3 or points[-1][1] < key[1]:
            continue
        if any(t1 <= t0 or s1 < s0 for (t0, s0), (t1, s1) in zip(points, points[1:])):
            continue
        curve = [[(at - points[0][0]).total_seconds(), soc] for at, soc in points]
        if len(curve) <= 256 and curve[-1][0] <= night_curve_limit_seconds():
            curves.append(curve)
            dates.append(key[0])
            targets.append(key[1])
            starts_at.append(points[0][0].isoformat())
    if not curves or len(curves) > 31:
        raise ValueError("no bounded complete night curves")
    return {"schema_version": 1, "curves": curves, "dates": dates, "targets": targets,
            "starts_at": starts_at, "execution_count": len(curves),
            "source_sha256": [hashlib.sha256(path.read_bytes()).hexdigest()],
            "source": "completed-night-realtime-SOC-curves",
            "limitation": "shortest observed path, not a guaranteed physical lower bound"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", action="append", type=Path)
    source.add_argument("--monitor-log", type=Path)
    parser.add_argument("--night-curves", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = measure_night_curves(args.monitor_log) if args.night_curves else measure_log(args.monitor_log) if args.monitor_log else measure(args.csv)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("fastest_percent_per_hour", "sample_count", "execution_count") if k in result}))


if __name__ == "__main__":
    main()
