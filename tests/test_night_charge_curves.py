"""Night-curve projection preserves SOC-dependent speed and rejects extrapolation."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.runtime.charge_resume_policy import fastest_night_rate, reserve_time
from scripts.measure_fastest_charge import measure_night_curves


def test_piecewise_history_wakes_near_target_instead_of_instantaneous_fastest_rate():
    # Slow low-SOC stage, fast high-SOC stage. A global fastest slope wakes too early.
    curve = [[0, 1], [7200, 50], [10800, 86]]
    rate = fastest_night_rate([curve], start_soc=1, target_soc=86)
    start = datetime(2099, 1, 1, 3, tzinfo=ZoneInfo("Asia/Tokyo"))
    result = reserve_time(now=start, monitor_cutoff=start.replace(hour=6, minute=45),
                          plan_version="v1", start_soc=1, target_soc=86,
                          rate_percent_per_hour=rate, startup_margin_seconds=300)
    assert result.wake_soc == pytest.approx(81.7)
    assert result.wake_at == start.replace(hour=5, minute=47, second=50)


def test_shortest_complete_curve_is_used_not_average_or_daytime_jump():
    curves = [[[0, 0], [10000, 100]], [[0, 0], [12000, 100]]]
    assert fastest_night_rate(curves, start_soc=20, target_soc=80) == pytest.approx(36)


@pytest.mark.parametrize("curves", [[], [[[0, 20], [1000, 70]]], [[[0, 0], [1000, 50], [2000, 40]]],
                                    [[[0, 0], [0, 100]]], [[[0, 0], [1000, float("nan")]]]])
def test_invalid_or_uncovered_history_never_guesses(curves):
    with pytest.raises(ValueError):
        fastest_night_rate(curves, start_soc=1, target_soc=86)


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
