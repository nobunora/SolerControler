from __future__ import annotations

import json

import pytest

from app.configuration import electricity_tariff as tariff
from app.dashboard.firestore_repository import _billing_usage_summary
from app.energy_plan.optimization import soc_cost_model_from_env


@pytest.fixture(autouse=True)
def bundled_schedule(monkeypatch):
    monkeypatch.delenv(tariff.TARIFF_SCHEDULE_ENV, raising=False)


@pytest.mark.parametrize(("day", "night", "tier1"), [
    ("2020-01-01", 28.85, 31.80), ("2026-10-31", 28.85, 31.80), ("2026-11-01", 28.90, 31.85), ("2026-12-25", 28.90, 31.85),
])
def test_prices_follow_their_effective_date(day: str, night: float, tier1: float) -> None:
    rates = tariff.rates_on(day)
    assert (rates.night_yen, rates.day_tier1_yen) == (night, tier1)


def test_planner_uses_the_target_date_and_ignores_retired_price_settings(monkeypatch) -> None:
    monkeypatch.setenv("NIGHT8_NIGHT_RATE_YEN", "1")
    monkeypatch.setenv("SOC_COST_NIGHT_RATE_YEN_PER_KWH", "1")
    monkeypatch.setenv("SOC_EXPORT_CONTRACT_STATUS", "unknown")
    monkeypatch.setenv("SOC_EXPORT_VALUE_MODE", "neutral")
    before = soc_cost_model_from_env(battery_round_trip_efficiency=0.9, target_date="2026-10-31")
    after = soc_cost_model_from_env(battery_round_trip_efficiency=0.9, target_date="2026-11-01")
    assert (before.night_buy_rate_yen_per_kwh, before.day_buy_rate_yen_per_kwh) == (28.85, 39.10)
    assert (after.night_buy_rate_yen_per_kwh, after.day_buy_rate_yen_per_kwh) == (28.90, 39.15)
    assert (after.day_tier1_rate_yen_per_kwh, after.day_tier2_rate_yen_per_kwh) == (31.85, 39.15)


@pytest.mark.parametrize(("review_date", "expected"), [("2026-10-14", 28.85), ("2026-12-14", 28.90)])
def test_dashboard_bill_uses_the_price_in_force(review_date: str, expected: float) -> None:
    summary = _billing_usage_summary(review_date, [{"date": review_date, "day_buy_kwh": 0.0, "night_buy_kwh": 1.0}])
    assert summary["projected_night_cost_yen"] == pytest.approx(expected)


def test_schedule_survives_the_process_boundary(monkeypatch) -> None:
    rows = tariff.schedule_to_rows(tariff.BUNDLED_TARIFF_SCHEDULE)
    rows.append({**rows[-1], "effective_from": "2027-04-01", "night_yen": 29.5, "unconfirmed": []})
    monkeypatch.setenv(tariff.TARIFF_SCHEDULE_ENV, json.dumps(rows))
    assert tariff.rates_on("2027-04-01").night_yen == 29.5
    assert tariff.current_tariff_schedule()[:2] == tariff.BUNDLED_TARIFF_SCHEDULE


@pytest.mark.parametrize("change", [
    {"night_yen": 0.0}, {"night_yen": float("nan")}, {"night_yen": "28.9"}, {"day_tier1_yen": 50.0},
    {"effective_from": "2024-11-15"}, {"unconfirmed": ["typo"]},
])
def test_unusable_schedules_are_rejected(change: dict) -> None:
    rows = tariff.schedule_to_rows(tariff.BUNDLED_TARIFF_SCHEDULE)
    with pytest.raises(ValueError):
        tariff.schedule_from_rows([rows[0], {**rows[1], **change}])
