"""Night-curve projection preserves SOC-dependent speed and rejects extrapolation."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.runtime.charge_resume_policy import adaptive_night_duration, reserve_time
from scripts.measure_fastest_charge import measure_night_curves
from scripts.backtest_charge_resume import backtest


def test_piecewise_history_wakes_near_target_instead_of_instantaneous_fastest_rate():
    # Slow low-SOC stage, fast high-SOC stage. A global fastest slope wakes too early.
    curve = [[0, 1], [7200, 50], [10800, 86]]
    duration = adaptive_night_duration([curve, curve], start_soc=1, current_soc=1, target_soc=86, elapsed_seconds=0)
    rate = (86 * .98 - 1) * 3600 / duration
    start = datetime(2099, 1, 1, 3, tzinfo=ZoneInfo("Asia/Tokyo"))
    result = reserve_time(now=start, monitor_cutoff=start.replace(hour=6, minute=45),
                          plan_version="v1", start_soc=1, target_soc=86,
                          rate_percent_per_hour=rate, startup_margin_seconds=300)
    assert result.wake_soc == pytest.approx(84.28)
    assert abs((result.wake_at - start.replace(hour=5, minute=52, second=8)).total_seconds()) <= 1


def test_matching_night_progress_weights_the_average_before_safety_margin():
    curves = [[[0, 0], [10000, 100]], [[0, 0], [12000, 100]]]
    fast = adaptive_night_duration(curves, start_soc=0, current_soc=50, target_soc=80, elapsed_seconds=5000)
    slow = adaptive_night_duration(curves, start_soc=0, current_soc=50, target_soc=80, elapsed_seconds=6000)
    assert fast < slow


@pytest.mark.parametrize("curves", [[], [[[0, 20], [1000, 70]]], [[[0, 0], [1000, 50], [2000, 40]]],
                                    [[[0, 0], [0, 100]]], [[[0, 0], [1000, float("nan")]]]])
def test_invalid_or_uncovered_history_never_guesses(curves):
    with pytest.raises(ValueError):
        adaptive_night_duration(curves, start_soc=1, current_soc=1, target_soc=86, elapsed_seconds=0)


def test_curve_extraction_joins_initial_and_resumed_worker_only_for_completed_night(tmp_path):
    rows = []
    for stamp, soc in [("03:01:00", 1), ("04:00:00", 30), ("06:00:00", 86), ("12:00:00", 100)]:
        rows.append({"jsonPayload": {"message": "03-monitor-soc", "source": "realtime", "soc_percent": soc,
                                     "device_measured_at": f"2099-01-01T{stamp}+09:00", "target_soc_percent": 86}})
    path = tmp_path / "logs.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    with pytest.raises(ValueError):
        measure_night_curves(path)
    rows.append({"jsonPayload": {"message": "03-terminal-audit", "plan_date": "2099-01-01",
                                 "target_soc_percent": 86, "stop_reason": "target_reached", "standby_outcome": "success"}})
    path.write_text(json.dumps(rows), encoding="utf-8")
    result = measure_night_curves(path)
    assert result["execution_count"] == 1
    assert result["curves"][0][-1][1] == 86


def test_actual_policy_replay_covers_integer_soc_and_slow_startup_without_self_training():
    evidence = {"curves": [[[0, 0], [5000, 50], [10000 + i * 100, 100]] for i in range(3)],
                "dates": ["2099-01-01", "2099-01-02", "2099-01-03"], "targets": [100] * 3,
                "starts_at": [f"2099-01-0{i + 1}T03:00:00+09:00" for i in range(3)]}
    for startup in (90, 180):
        result = backtest(evidence, startup_seconds=startup)
        assert result["status"] == "PASS"
        assert result["late_nights"] == 0
        assert all(row["modeled_active_seconds"] < 3000 for row in result["rows"])
