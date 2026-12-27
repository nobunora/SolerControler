from datetime import datetime

import pytest

from app.forecasting.correction_calculations import actual_hourly_totals_by_day, daily_pairs_for_ratio


@pytest.mark.parametrize("invalid", [None, float("nan"), float("inf"), "", "unavailable", -0.1])
@pytest.mark.parametrize("invalid_first", [False, True])
def test_partial_hour_with_invalid_pv_is_excluded_from_hourly_actuals(invalid, invalid_first):
    values = [invalid, 0.5] if invalid_first else [0.5, invalid]
    rows = [{"dt": datetime(2026, 10, 5, 10, minute), "pv": pv, "load": 0.2}
            for minute, pv in zip((0, 30), values)]
    history = actual_hourly_totals_by_day(rows, target_date="2026-10-06")
    assert "pv" not in history["2026-10-05"][10]
    assert history["2026-10-05"][10]["load"] == pytest.approx(0.4)


def test_measured_zero_survives_hourly_aggregation():
    history = actual_hourly_totals_by_day([
        {"dt": datetime(2026, 10, 5, 10, 0), "pv": 0.0, "load": 0.2},
        {"dt": datetime(2026, 10, 5, 10, 30), "pv": 0.0, "load": 0.2},
    ], target_date="2026-10-06")
    assert history["2026-10-05"][10]["pv"] == 0.0


def test_daily_pv_training_does_not_reintroduce_missing_hour_as_zero():
    forecast = {"2026-10-05": {10: {"pv": 1.0}, 11: {"pv": 1.0}}}
    actual = {"2026-10-05": {10: {}, 11: {"pv": 1.0}}}
    assert daily_pairs_for_ratio(forecast_history=forecast, actual_history=actual, key="pv") == []
    actual["2026-10-05"][10]["pv"] = 0.0
    assert daily_pairs_for_ratio(forecast_history=forecast, actual_history=actual, key="pv") == [
        ("2026-10-05", 2.0, 1.0)
    ]
