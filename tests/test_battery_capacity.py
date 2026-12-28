from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from app.domain.battery_capacity import (
    INITIAL_CAPACITY_KWH, battery_health, discharge_began_previous_day, full_discharge_by_date,
)


def samples(start: str, values: list[tuple[float, float, float]]) -> list[dict[str, Any]]:
    """(充電, 放電, 残量) を30分ごとの行にする。"""
    first = datetime.fromisoformat(start)
    return [{"ts": (first + timedelta(minutes=30 * index)).isoformat(), "charge_kwh": charge, "discharge_kwh": discharge, "soc_percent": soc}
            for index, (charge, discharge, soc) in enumerate(values)]


FULL_RUN = [(0.5, 0, 100), (0, 0, 100), (0, 4, 50), (0, 3.5, 1), (0, 0.3, 0), (0, 0, 0)]


def test_full_discharge_includes_the_tail_after_the_display_reaches_empty() -> None:
    assert full_discharge_by_date(samples("2026-08-01T10:00:00", FULL_RUN)) == {"2026-08-01": pytest.approx(7.8)}


def test_small_charge_during_the_run_is_deducted_and_a_large_one_rejects_it() -> None:
    run = lambda charge: samples("2026-08-01T10:00:00", [(0, 0, 100), (charge, 4, 50), (0, 3.5, 1), (0, 0, 0)])  # noqa: E731
    assert full_discharge_by_date(run(0.2)) == {"2026-08-01": pytest.approx(7.5 - 0.18)}
    assert full_discharge_by_date(run(0.3)) == {}


@pytest.mark.parametrize("change", ["gap", "missing_energy", "not_full", "not_empty", "unfinished_tail"])
def test_incomplete_runs_are_not_measured(change: str) -> None:
    rows = samples("2026-08-01T10:00:00", FULL_RUN)
    if change == "gap":
        del rows[2]
    elif change == "missing_energy":
        rows[2]["discharge_kwh"] = None
    elif change == "not_full":
        rows[0]["soc_percent"] = rows[1]["soc_percent"] = 99
    elif change == "not_empty":
        rows = rows[:3]
    else:
        rows = rows[:4]
    assert full_discharge_by_date(rows) == {}


def test_run_over_midnight_belongs_to_the_day_it_empties_and_needs_only_the_previous_day() -> None:
    rows = samples("2026-08-01T22:30:00", FULL_RUN)
    assert full_discharge_by_date(rows) == {"2026-08-02": pytest.approx(7.8)}
    older = samples("2026-07-20T00:00:00", [(0, 0, 40)] * 48)
    assert full_discharge_by_date([*older, *rows]) == full_discharge_by_date(rows)
    # 23:00以降だけを読んだときは、前日から続く放電だと分かる。満充電まで読んでいれば不要。
    assert discharge_began_previous_day(samples("2026-08-01T23:30:00", FULL_RUN[2:]), "2026-08-02")
    assert not discharge_began_previous_day(rows, "2026-08-02")
    assert not discharge_began_previous_day(samples("2026-08-01T23:00:00", [(0, 0, 0)] * 6), "2026-08-02")


def flows(days: int, *, loss_per_day: float = 0.0, every: int = 5) -> list[dict[str, Any]]:
    first = datetime(2026, 4, 17)
    return [{"date": (first + timedelta(days=index)).date().isoformat(), "charge_kwh": 9.0, "discharge_kwh": 8.3,
             **({"full_discharge_kwh": 8.3 - loss_per_day * index} if index % every == 0 else {})} for index in range(days)]


def test_health_counts_from_first_use_with_a_fixed_initial_capacity() -> None:
    health = battery_health(flows(200, loss_per_day=0.002), {})
    assert health["initial_capacity_kwh"] == INITIAL_CAPACITY_KWH == 8.3
    assert health["equivalent_cycles"] == pytest.approx(200)
    assert health["monthly_cycles"] == pytest.approx(30.4, abs=0.05)
    assert health["charge_kwh"] == pytest.approx(1800)
    assert (health["charge_days"], health["total_days"]) == (200, 200)
    # 直近10回(150日目〜195日目)の中央値。
    assert health["capacity_kwh"] == pytest.approx(8.3 - 0.002 * 172.5)
    assert health["fade_per_cycle"] == pytest.approx(0.345 / 8.3 / 200)
    # 1.66kWhの低下には830日かかる。
    assert health["eighty_percent_year"] == 2028
    assert [item["month"] for item in health["months"]] == ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]


def test_months_without_a_full_discharge_stay_empty_and_temperature_is_normalized() -> None:
    rows = [{"date": "2026-04-17", "charge_kwh": 1, "discharge_kwh": 1, "full_discharge_kwh": 8.0},
            {"date": "2026-06-17", "charge_kwh": 1, "discharge_kwh": 1, "full_discharge_kwh": 8.0}]
    health = battery_health(rows, {"2026-04-17": 30.0})
    assert health["months"] == [{"month": "2026-04", "samples": 1, "capacity_kwh": pytest.approx(8.0 - 8.3 * 0.009, abs=0.001)},
                                {"month": "2026-05", "samples": 0, "capacity_kwh": None},
                                {"month": "2026-06", "samples": 1, "capacity_kwh": 8.0}]


def test_too_few_measurements_or_no_loss_make_no_claim() -> None:
    assert battery_health([], {}) == {}
    assert battery_health([{"date": "2026-04-17", "charge_kwh": None, "discharge_kwh": None}], {}) == {}
    few = battery_health(flows(6), {})
    assert few["capacity_kwh"] is few["monthly_cycles"] is few["eighty_percent_year"] is few["fade_per_cycle"] is None
    steady = battery_health(flows(100), {})
    assert steady["capacity_kwh"] == 8.3 and steady["fade_per_cycle"] == 0 and steady["eighty_percent_year"] is None
