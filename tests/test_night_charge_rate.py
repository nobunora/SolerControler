from datetime import date, datetime, timedelta

import pytest

from app.energy_plan.night_charge_rate import SOURCE, estimate_night_charge_rate

TARGET = date(2026, 12, 30)


def night(day: date, *, step: float, charge: float, start_soc: float = 0.0) -> list[dict]:
    begin = datetime(day.year, day.month, day.day, 2)
    return [{"dt": begin + timedelta(minutes=30 * i), "soc": min(100.0, start_soc + step * i),
             "charge": charge if i else 0.0} for i in range(7)]


def history(cold_nights: int = 6, warm_nights: int = 6) -> tuple[list[dict], list[dict]]:
    """寒い夜は毎時22%、暖かい夜は毎時40%で充電した実績。"""
    rows, weather = [], []
    for age in range(1, cold_nights + warm_nights + 1):
        day, cold = TARGET - timedelta(days=age), age <= cold_nights
        rows += night(day, step=11.0 if cold else 20.0, charge=1.04 if cold else 1.9)
        weather.append({"date": day.isoformat(), "temp": 3.0 if cold else 13.0})
    oldest = TARGET - timedelta(days=cold_nights + warm_nights + 1)
    return rows, [*weather, {"date": oldest.isoformat(), "temp": 13.0 if warm_nights else 3.0}]


def estimate(rows, weather, temp=3.0):
    return estimate_night_charge_rate(rows=rows, weather_rows=weather, forecast={"temp_c": temp},
                                      target_date=TARGET.isoformat())


def test_cold_night_uses_slow_charging_that_the_old_threshold_ignored():
    rows, weather = history()
    result = estimate(rows, weather)
    assert result["source"] == SOURCE
    assert result["percent_per_hour"] == pytest.approx(22.0, abs=0.5)  # 1.2kWh未満・毎時25%未満でも学習する


def test_warm_night_follows_warm_history_even_after_a_cold_spell():
    rows, weather = history()
    weather = [{**row, "temp": 23.0} if row["date"] == "2026-12-29" else row for row in weather]
    # 前日と当日の平均が暖かい夜に近ければ、直近が寒くても速い実績を重くみる。
    assert estimate(rows, weather, temp=3.0)["percent_per_hour"] > 35.0


def test_unseen_cold_uses_the_nearest_nights_without_underflow():
    rows, weather = history()
    assert estimate(rows, weather, temp=-300.0)["percent_per_hour"] == pytest.approx(22.0, abs=0.5)


def test_taper_gaps_invalid_and_future_rows_are_not_learned():
    rows, weather = history(warm_nights=0)
    expected = estimate(rows, weather)["percent_per_hour"]
    day = TARGET - timedelta(days=1)
    extra = [
        {"dt": datetime(day.year, day.month, day.day, 5, 30), "soc": 97.0, "charge": 1.04},   # 満充電の手前
        {"dt": datetime(day.year, day.month, day.day, 6, 30), "soc": 99.0, "charge": 1.04},   # 欠測を挟む
        {"dt": datetime(day.year, day.month, day.day, 6), "soc": None, "charge": float("nan")},
        *night(TARGET, step=25.0, charge=2.4),                                                  # 対象日以後
    ]
    assert estimate([*rows, *extra], weather)["percent_per_hour"] == pytest.approx(expected)


@pytest.mark.parametrize("case", ["few_nights", "no_weather", "no_forecast"])
def test_missing_evidence_returns_none_so_the_caller_keeps_the_old_estimate(case):
    rows, weather = history(cold_nights=4 if case == "few_nights" else 6, warm_nights=0)
    assert estimate(rows, [] if case == "no_weather" else weather,
                    temp=None if case == "no_forecast" else 3.0) is None
