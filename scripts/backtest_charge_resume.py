"""Bounded saved-night replay through the production wake policy; no network."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import statistics
from typing import Any

from app.runtime.charge_resume_policy import (
    FIRST_NIGHT_CHECK_SECONDS, MIN_HANDOFF_SECONDS, WAKE_SOC_FRACTION,
    adaptive_night_duration, validate_night_curves,
)


def crossing(curve: list[tuple[float, float]], level: float) -> float:
    for (a, x), (b, y) in zip(curve, curve[1:]):
        if x <= level <= y and y > x:
            return a + (b - a) * (level - x) / (y - x)
    raise ValueError("target outside observed curve")


def observed_soc(curve: list[tuple[float, float]], elapsed: float) -> float:
    for (a, x), (b, y) in zip(curve, curve[1:]):
        if a <= elapsed <= b:
            return x + (y - x) * (elapsed - a) / (b - a)
    return curve[-1][1]


def backtest(data: dict[str, Any], *, startup_seconds: float = 90) -> dict[str, Any]:
    curves = validate_night_curves(data["curves"])
    if not len(curves) == len(data["dates"]) == len(data["targets"]) == len(data["starts_at"]):
        raise ValueError("night provenance is incomplete")
    if not 0 < startup_seconds <= 600:
        raise ValueError("invalid startup model")
    rows: list[dict[str, Any]] = []
    for index, curve in enumerate(curves):
        peers = [c for i, c in enumerate(data["curves"]) if i != index]
        target = float(data["targets"][index])
        finish = crossing(curve, target)
        elapsed, active = 0.0, 95.0  # measured initial worker runtime, common to comparisons
        wakes: list[float] = []
        late = 0.0
        while elapsed < finish:
            current = math.floor(observed_soc(curve, elapsed))
            try:
                duration = adaptive_night_duration(peers, start_soc=curve[0][1], current_soc=current,
                    target_soc=target, elapsed_seconds=elapsed)
            except ValueError:
                duration = 0.0  # uncovered evidence retains the continuous monitor
            delay = duration - 300
            if elapsed == 0:
                delay = min(delay, FIRST_NIGHT_CHECK_SECONDS)
            if delay <= MIN_HANDOFF_SECONDS:
                active += finish - elapsed + 30  # measured stop/readback ~30s
                break
            wakes.append(elapsed + delay)
            elapsed += delay + startup_seconds
            active += startup_seconds + 5  # task reservation and worker shutdown allowance
            if elapsed >= finish:
                late = elapsed - finish
                active += 30
                break
            if len(wakes) > 50:
                raise ValueError("unbounded checkpoint count")
        origin = datetime.fromisoformat(data["starts_at"][index])
        rows.append({"date": data["dates"][index], "target_soc": target,
                     "modeled_active_seconds": active, "late_seconds": late,
                     "wake_times": [(origin + timedelta(seconds=t)).isoformat() for t in wakes],
                     "observed_target_at": (origin + timedelta(seconds=finish)).isoformat()})
    return {"status": "PASS" if all(r["late_seconds"] == 0 for r in rows) else "FAIL",
            "nights": len(rows), "late_nights": sum(r["late_seconds"] > 0 for r in rows),
            "average_modeled_active_seconds": statistics.mean(r["modeled_active_seconds"] for r in rows),
            "startup_seconds": startup_seconds, "wake_fraction": WAKE_SOC_FRACTION, "rows": rows,
            "scope": "leave-one-night-out interpolation, modeled runtime, not physical or billed savings"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--startup-seconds", type=float, default=90)
    args = parser.parse_args()
    if args.evidence.stat().st_size > 30000 or args.output.exists():
        raise ValueError("bounded evidence and a new output are required")
    result = backtest(json.loads(args.evidence.read_text(encoding="utf-8-sig")), startup_seconds=args.startup_seconds)
    result["evidence_sha256"] = hashlib.sha256(args.evidence.read_bytes()).hexdigest()
    result["policy_source_sha256"] = hashlib.sha256(Path("app/runtime/charge_resume_policy.py").read_bytes()).hexdigest()
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}))
    if result["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
