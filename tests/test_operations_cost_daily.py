from __future__ import annotations

import pytest

from app.configuration.electricity_tariff import ElectricityRates
from app.operations.cost_daily import DailyCostPolicy, EnergyInterval, apply_cumulative_baseline, calculate_daily_costs


def test_calculate_daily_costs_characterizes_tiered_boundaries_and_missing_values() -> None:
    intervals = [
        EnergyInterval("2026-05-01T06:59:00+09:00", -1.0, -2.0),
        EnergyInterval("2026-05-01T07:00:00+09:00", 2.0, 1.0),
        EnergyInterval("2026-05-01T22:59:00+09:00", 0.0, 1.0),
        EnergyInterval("2026-05-01T23:00:00+09:00", 1.0, 0.0),
        EnergyInterval("2026-05-02T00:00:00+09:00", None, None),
        EnergyInterval("not-a-timestamp", 100.0, 0.0),
    ]
    policy = DailyCostPolicy(
        tariff_mode="night8_tiered",
        tariff=(ElectricityRates("2000-01-01", 1.0, 2.0, 3.0, 4.0),),
    )

    results = calculate_daily_costs(intervals, policy)

    assert [(x.date, x.self_consumption_kwh, x.savings_yen) for x in results] == [
        ("2026-05-01", 2.0, 5.0),
        ("2026-05-02", 0.0, 0.0),
    ]


@pytest.mark.parametrize("mode", ["flat", "night8_tiered"])
def test_calculate_daily_costs_empty_input_writes_no_results(mode: str) -> None:
    assert calculate_daily_costs([], DailyCostPolicy(tariff_mode=mode)) == []


def test_calculate_daily_costs_preserves_flat_precision_and_cumulative_values() -> None:
    results = calculate_daily_costs(
        [
            EnergyInterval("2026-05-01T07:00:00", 1.001, 0.001),
            EnergyInterval("2026-05-02T07:00:00", 2.0, 0.5),
        ],
        DailyCostPolicy(tariff_mode="flat", day_rate_yen_per_kwh=31.0),
    )

    assert results[0].savings_yen == pytest.approx(31.0)
    assert results[1].cumulative_kwh == pytest.approx(2.5)
    assert results[1].cumulative_yen == pytest.approx(77.5)


def test_apply_cumulative_baseline_preserves_daily_values_and_offsets_totals() -> None:
    results = calculate_daily_costs(
        [
            EnergyInterval("2026-09-01T07:00:00", 2.0, 1.0),
            EnergyInterval("2026-09-02T07:00:00", 3.0, 1.0),
        ],
        DailyCostPolicy(tariff_mode="flat", day_rate_yen_per_kwh=10.0),
    )

    adjusted = apply_cumulative_baseline(results, base_kwh=100.0, base_yen=2000.0)

    assert adjusted[0].self_consumption_kwh == pytest.approx(results[0].self_consumption_kwh)
    assert adjusted[0].savings_yen == pytest.approx(results[0].savings_yen)
    assert adjusted[0].cumulative_kwh == pytest.approx(101.0)
    assert adjusted[0].cumulative_yen == pytest.approx(2010.0)
    assert adjusted[1].cumulative_kwh == pytest.approx(103.0)
    assert adjusted[1].cumulative_yen == pytest.approx(2030.0)


def test_day_tiers_continue_over_month_start_and_reset_on_the_fifteenth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOC_MONTHLY_TIER_CLOSE_DAY", raising=False)
    monkeypatch.delenv("DASHBOARD_AGGREGATION_CLOSE_DAY", raising=False)
    # Each day has 10 kWh of daytime self-consumption, valued at the marginal tier.
    results = calculate_daily_costs(
        [
            EnergyInterval("2026-08-31T12:00:00", 100.0, 90.0),
            EnergyInterval("2026-09-01T12:00:00", 150.0, 140.0),
            EnergyInterval("2026-09-14T12:00:00", 20.0, 10.0),
            EnergyInterval("2026-09-15T12:00:00", 20.0, 10.0),
        ],
        DailyCostPolicy(tariff_mode="night8_tiered"),
    )

    assert [(result.date, result.savings_yen) for result in results] == [
        ("2026-08-31", pytest.approx(10 * 39.10)),
        ("2026-09-01", pytest.approx(130 * 39.10 + 20 * 43.62 - 140 * 39.10)),
        ("2026-09-14", pytest.approx(10 * 43.62)),
        ("2026-09-15", pytest.approx(10 * 31.80)),
    ]


def test_day_tier_reset_follows_configured_closing_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "20")
    results = calculate_daily_costs(
        [
            EnergyInterval("2026-09-14T12:00:00", 100.0, 90.0),
            EnergyInterval("2026-09-15T12:00:00", 20.0, 10.0),
            EnergyInterval("2026-09-21T12:00:00", 20.0, 10.0),
        ],
        DailyCostPolicy(tariff_mode="night8_tiered"),
    )

    assert [result.savings_yen for result in results] == [
        pytest.approx(10 * 39.10), pytest.approx(10 * 39.10), pytest.approx(10 * 31.80),
    ]


def test_revised_prices_apply_from_their_own_date_without_resetting_the_tier() -> None:
    schedule = (
        ElectricityRates("2024-11-15", 31.80, 39.10, 43.62, 28.85),
        ElectricityRates("2026-11-01", 31.85, 39.15, 43.62, 28.90),
    )
    results = calculate_daily_costs(
        [
            EnergyInterval("2026-10-31T01:00:00", 10.0, 0.0),
            EnergyInterval("2026-10-31T12:00:00", 100.0, 90.0),
            EnergyInterval("2026-11-01T01:00:00", 10.0, 0.0),
            EnergyInterval("2026-11-01T12:00:00", 20.0, 10.0),
        ],
        DailyCostPolicy(tariff_mode="night8_tiered", tariff=schedule),
    )

    assert results[0].savings_yen == pytest.approx(10 * 39.10 + 10 * 28.85)
    assert results[1].savings_yen == pytest.approx(10 * 39.15 + 10 * 28.90)
