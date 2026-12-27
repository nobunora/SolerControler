from __future__ import annotations

from datetime import datetime

import pytest

from app.forecasting.pv_array import (
    PVArrayConfig,
    PvCalibrationInput,
    PvCalibrationPolicy,
    calibrate_performance_ratio_for,
)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return

    def json(self):
        return self._payload


def _calibration_input(arrays, rows, target_date):
    return PvCalibrationInput(
        arrays=arrays, rows=rows, target_date=target_date, latitude=35.0, longitude=139.0, timezone="Asia/Tokyo",
    )


def test_typed_calibration_boundary_returns_insufficient_history_without_fetching() -> None:
    def unexpected_get(*args, **kwargs):
        raise AssertionError("archive fetch must not run without sufficient history")

    result = calibrate_performance_ratio_for(
        PvCalibrationInput(
            arrays=[PVArrayConfig("south", 0, 20, 1.0)],
            rows=[],
            target_date="2026-07-18",
            latitude=35.0,
            longitude=139.0,
            timezone="Asia/Tokyo",
        ),
        PvCalibrationPolicy(min_days=1),
        http_get=unexpected_get,
    )

    assert result["source"] == "insufficient_history"
    assert result["factor"] == 1.0
    assert result["sample_days"] == 0


def test_calibration_uses_actual_generation_history() -> None:
    arrays = [PVArrayConfig("south", 0, 20, 1.0, performance_ratio=1.0)]
    rows = [
        {"dt": datetime(2026, 5, 15, 12), "pv": 2.0},
        {"dt": datetime(2026, 5, 16, 12), "pv": 2.0},
        {"dt": datetime(2026, 5, 17, 12), "pv": 2.0},
    ]

    def fake_get(url, *, params, timeout):
        return _FakeResponse(
            {
                "hourly": {
                    "time": [
                        "2026-05-15T12:00",
                        "2026-05-16T12:00",
                        "2026-05-17T12:00",
                    ],
                    "global_tilted_irradiance": [1000.0, 1000.0, 1000.0],
                    "temperature_2m": [25.0, 25.0, 25.0],
                }
            }
        )

    calibration = calibrate_performance_ratio_for(
        _calibration_input(arrays, rows, "2026-05-18"), PvCalibrationPolicy(min_days=3), http_get=fake_get,
    )

    assert calibration["factor"] == pytest.approx(2.0)
    assert calibration["sample_days"] == 3
    assert calibration["forecast_error_distribution"]["sample_count"] == 3
    assert calibration["forecast_error_distribution"]["mean_multiplier"] == pytest.approx(1.0)
    assert calibration["forecast_error_distribution"]["variance_multiplier"] == pytest.approx(0.0)


def test_calibration_reports_weather_multiplier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arrays = [PVArrayConfig("south", 0, 20, 1.0, performance_ratio=1.0)]
    rows = [
        {"dt": datetime(2026, 5, 15, 12), "pv": 1.0},
        {"dt": datetime(2026, 5, 16, 12), "pv": 2.0},
    ]

    monkeypatch.setenv("PV_ARRAY_WEATHER_CALIBRATION_MIN_DAYS", "1")
    monkeypatch.setenv("PV_ARRAY_WEATHER_ADJUSTMENT_MIN_RATIO", "0.5")
    monkeypatch.setenv("PV_ARRAY_WEATHER_ADJUSTMENT_MAX_RATIO", "1.5")
    monkeypatch.setenv("PV_ARRAY_CALIBRATION_MIN_DAYS", "1")

    def fake_get(url, *, params, timeout):
        if "archive-api.open-meteo.com" in url:
            if "weather_code" in str(params.get("daily", "")):
                return _FakeResponse(
                    {
                        "daily": {
                            "time": ["2026-05-15", "2026-05-16"],
                            "weather_code": [0, 3],
                        }
                    }
                )
            return _FakeResponse(
                {
                    "hourly": {
                        "time": ["2026-05-15T12:00", "2026-05-16T12:00"],
                        "global_tilted_irradiance": [1000.0, 1000.0],
                        "temperature_2m": [25.0, 25.0],
                    }
                }
            )
        pytest.fail("calibration must read only the archive")

    calibration = calibrate_performance_ratio_for(
        _calibration_input(arrays, rows, "2026-05-17"), PvCalibrationPolicy.from_env(), http_get=fake_get,
    )
    # 校正倍率1.5と曇りの倍率1.3333の積が、曇りの日の実績2.0 kWhに一致する。
    assert calibration["factor"] == pytest.approx(1.5)
    assert calibration["weather_adjustments"]["cloudy"]["multiplier"] == pytest.approx(1.3333, rel=1e-4)


def test_calibration_fits_weather_regression_for_cloudy_or_rain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arrays = [PVArrayConfig("south", 0, 20, 1.0, performance_ratio=1.0)]
    rows = [
        {"dt": datetime(2026, 5, 15, 12), "pv": 1.0},
        {"dt": datetime(2026, 5, 16, 12), "pv": 1.5},
        {"dt": datetime(2026, 5, 17, 12), "pv": 2.0},
    ]

    monkeypatch.setenv("PV_ARRAY_CALIBRATION_MIN_DAYS", "1")
    monkeypatch.setenv("PV_ARRAY_WEATHER_CALIBRATION_MIN_DAYS", "1")
    monkeypatch.setenv("PV_ARRAY_WEATHER_REGRESSION_MIN_DAYS", "1")
    monkeypatch.setenv("PV_ARRAY_WEATHER_REGRESSION_BLEND", "1.0")
    monkeypatch.setenv("PV_ARRAY_WEATHER_REGRESSION_RIDGE", "0.01")

    def fake_get(url, *, params, timeout):
        if "archive-api.open-meteo.com" in url:
            if "weather_code" in str(params.get("daily", "")):
                return _FakeResponse(
                    {
                        "daily": {
                            "time": ["2026-05-15", "2026-05-16", "2026-05-17"],
                            "weather_code": [3, 3, 3],
                            "sunshine_duration": [3600.0, 7200.0, 10800.0],
                            "precipitation_sum": [0.0, 0.0, 0.0],
                        }
                    }
                )
            return _FakeResponse(
                {
                    "hourly": {
                        "time": ["2026-05-15T12:00", "2026-05-16T12:00", "2026-05-17T12:00"],
                        "global_tilted_irradiance": [1000.0, 1000.0, 1000.0],
                        "temperature_2m": [25.0, 25.0, 25.0],
                    }
                }
            )
        pytest.fail("calibration must read only the archive")

    calibration = calibrate_performance_ratio_for(
        _calibration_input(arrays, rows, "2026-05-18"), PvCalibrationPolicy.from_env(), http_get=fake_get,
    )
    regression = calibration["weather_regression"]
    assert regression["status"] == "fitted"
    assert regression["blend"] == pytest.approx(1.0)
    # 日照が増えるほど実績が増える入力なので、日照4時間の推定は学習内の最大2.0を超える。
    coefficients = regression["coefficients"]
    assert coefficients["intercept"] + 4.0 * coefficients["sunshine_hours"] > 2.0
