"""予報の気温・日照の欠損を0.0として扱わないことの回帰テスト。"""
from __future__ import annotations

import pytest

from app.energy_plan.weather_history import forecast_weather_row
from app.energy_plan.workflow import _forecast_day


def _history(*pairs: tuple[str, float | None, float | None]) -> list[dict[str, object]]:
    return [{"date": day, "temp": temp, "sunshine_hours": sunshine} for day, temp, sunshine in pairs]


def test_present_values_are_used_as_is_including_a_real_zero() -> None:
    # 0.0℃や日照0時間は有効な値であり、欠損と区別する。
    row = forecast_weather_row(
        {"date": "2026-12-27", "temp_c": 0.0, "sun_hours": 0.0, "precipitation_sum_mm": 1.0},
        recent_rows=_history(("2026-12-26", 9.0, 5.0)),
    )

    assert row["temp"] == 0.0
    assert row["sunshine_hours"] == 0.0


def test_missing_values_use_the_mean_of_the_last_seven_days_before_the_target() -> None:
    history = _history(
        ("2026-12-18", 30.0, 12.0),  # 8日前なので使わない
        ("2026-12-19", 4.0, 2.0), ("2026-12-20", 6.0, 4.0), ("2026-12-21", 8.0, 6.0),
        ("2026-12-22", 4.0, 2.0), ("2026-12-23", 6.0, 4.0), ("2026-12-24", 8.0, 6.0),
        ("2026-12-25", 6.0, 4.0),
        ("2026-12-27", 99.0, 99.0),  # 対象日以降は使わない
    )

    row = forecast_weather_row({"date": "2026-12-27", "temp_c": None}, recent_rows=history)

    assert row["temp"] == pytest.approx(6.0)
    assert row["sunshine_hours"] == pytest.approx(4.0)


def test_missing_values_ignore_unusable_history_values() -> None:
    history = _history(("2026-12-24", None, float("nan")), ("2026-12-25", 5.0, 3.0))

    row = forecast_weather_row({"date": "2026-12-27"}, recent_rows=history)

    assert row["temp"] == pytest.approx(5.0)
    assert row["sunshine_hours"] == pytest.approx(3.0)


def test_missing_values_without_any_history_keep_the_plan_running() -> None:
    # 補う実績もないときは従来どおり0.0とし、例外で計画作成を止めない。
    row = forecast_weather_row({"date": "2026-12-27", "temp_c": float("nan")})

    assert row["temp"] == 0.0
    assert row["sunshine_hours"] == 0.0


def test_forecast_day_keeps_a_missing_temperature_as_missing() -> None:
    response = {
        "daily": {
            "time": ["2026-12-26", "2026-12-27"],
            "sunshine_duration": [3600, 7200],
            "temperature_2m_mean": [5.5, None],
        },
        "hourly": {"time": [], "shortwave_radiation": []},
    }

    forecast = _forecast_day(response, timezone="Asia/Tokyo", target_date="2026-12-27")

    # 欠損を0.0℃にしない。電池容量の計算側は欠損を20℃として扱う。
    assert forecast["temp_c"] is None
    assert forecast["sun_hours"] == pytest.approx(2.0)


def test_forecast_day_keeps_a_real_zero_temperature() -> None:
    response = {
        "daily": {
            "time": ["2026-12-26", "2026-12-27"],
            "sunshine_duration": [3600, 7200],
            "temperature_2m_mean": [5.5, 0.0],
        },
        "hourly": {"time": [], "shortwave_radiation": []},
    }

    forecast = _forecast_day(response, timezone="Asia/Tokyo", target_date="2026-12-27")

    assert forecast["temp_c"] == 0.0
