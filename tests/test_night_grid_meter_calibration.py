from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import csv

import pytest

from app.energy_plan.decision_feedback import _cost_model_from_plan, _simulate_actual_day
from app.energy_plan.financial_contract import apply_financial_contract
from app.energy_plan.optimization import soc_cost_model_from_env
from app.energy_plan.monitoring_history import night_grid_calibration_evidence
from app.energy_plan.workflow import _read_rows
from app.energy_plan.soc_cost import (
    ForecastScenario,
    PvForecastUncertainty,
    SocCostModel,
    TEPCO_NIGHT_GRID_METER_FACTOR,
    evaluate_soc_candidate,
    optimize_soc_by_expected_cost,
)


def test_production_meter_factor_and_legacy_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOC_EXPORT_CONTRACT_STATUS", "unknown")
    monkeypatch.setenv("SOC_EXPORT_VALUE_MODE", "neutral")
    model = soc_cost_model_from_env(battery_round_trip_efficiency=1.0, target_date="2026-12-14",
                                   as_of=datetime(2026, 12, 14, tzinfo=timezone.utc))
    assert model.night_grid_meter_factor == pytest.approx(1.007677107)
    assert soc_cost_model_from_env(battery_round_trip_efficiency=1.0, target_date="2026-12-13").night_grid_meter_factor == 1.0
    assert soc_cost_model_from_env(
        battery_round_trip_efficiency=1.0, target_date="2026-12-14",
        as_of=datetime(2026, 12, 13, 14, tzinfo=timezone.utc),
    ).night_grid_meter_factor == 1.0
    old = _cost_model_from_plan({})
    assert old.night_grid_meter_factor == 1.0
    replay = _cost_model_from_plan({"daytime_soc_optimization": {"cost_model": {
        "night_grid_meter_factor": model.night_grid_meter_factor,
    }}})
    assert replay.night_grid_meter_factor == model.night_grid_meter_factor


def test_raw_csv_night_grid_produces_auditable_billing_energy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "14")
    monkeypatch.setenv("SOC_EXPORT_CONTRACT_STATUS", "unknown")
    monkeypatch.setenv("SOC_EXPORT_VALUE_MODE", "neutral")
    path = tmp_path / "meter.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["年月日", "時刻", "買電電力量[kWh]", "売電電力量[kWh]"])
        start = datetime(2026, 11, 15)
        for slot in range(30 * 48):
            stamp = start + timedelta(minutes=30 * slot)
            writer.writerow([stamp.strftime("%Y/%m/%d"), stamp.strftime("%H:%M"),
                             1.0 if stamp.hour < 7 or stamp.hour == 23 else 2.0, 0.0])
    original = path.read_bytes()
    rows = _read_rows([path])
    model = soc_cost_model_from_env(battery_round_trip_efficiency=1.0, target_date="2026-12-15",
                                   as_of=datetime(2026, 12, 14, tzinfo=timezone.utc))
    evidence = night_grid_calibration_evidence(rows, target_date="2026-12-15", factor=model.night_grid_meter_factor)
    assert evidence["status"] == "ready"
    assert evidence["sample_count"] == 30 * 16
    assert evidence["raw_kwh"] == pytest.approx(480.0)
    assert evidence["calibrated_kwh"] == pytest.approx(model.calibrated_night_grid_kwh(480.0))
    assert path.read_bytes() == original
    assert sum(float(row["buy"]) for row in rows if 7 <= row["dt"].hour < 23) == pytest.approx(30 * 32 * 2)
    assert night_grid_calibration_evidence(rows[:-1], target_date="2026-12-15", factor=model.night_grid_meter_factor)["status"] == "unavailable"


def test_meter_evidence_uses_last_closed_period_during_early_forecast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "14")
    path = tmp_path / "meter.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["年月日", "時刻", "買電電力量[kWh]", "売電電力量[kWh]"])
        start = datetime(2026, 10, 15)
        for slot in range(31 * 48):
            stamp = start + timedelta(minutes=30 * slot)
            writer.writerow([stamp.strftime("%Y/%m/%d"), stamp.strftime("%H:%M"), 1.0, 0.0])
    evidence = night_grid_calibration_evidence(
        _read_rows([path]), target_date="2026-12-15", factor=TEPCO_NIGHT_GRID_METER_FACTOR,
        as_of=datetime(2026, 12, 14, 10),
    )
    assert evidence["status"] == "ready"
    assert evidence["previous_period_not_closed"] is True
    assert evidence["period_start"] == "2026-10-15"
    assert evidence["period_end"] == "2026-11-14"
    assert evidence["raw_kwh"] == pytest.approx(31 * 16)


@pytest.mark.parametrize("capacity_model", [False, True])
def test_meter_factor_changes_only_grid_price_not_physics(capacity_model: bool) -> None:
    model = SocCostModel(39.1, 28.85, 1.0, 0.0, export_value_mode="neutral")
    kwargs = dict(
        target_soc_percent=40.0, soc_now_percent=0.0, capacity_kwh=10.0,
        hourly_load_kwh={3: 1.0, 4: 1.0, 5: 1.0, 6: 1.0},
        hourly_pv_kwh={3: 0.0, 4: 0.0, 5: 0.0, 6: 0.0},
        uncertainty=PvForecastUncertainty(1.0, 0.0, 0.0, 0, "test"),
        joint_scenarios=(ForecastScenario("one", 1.0, 1.0, 1.0),),
    )
    if capacity_model:
        kwargs.update(night_charge_rate_percent_per_hour=30.0, night_grid_limit_kw=5.0,
                      night_charge_soc_per_kwh=10.0)
    baseline = evaluate_soc_candidate(cost_model=model, **kwargs)
    calibrated = evaluate_soc_candidate(
        cost_model=replace(model, night_grid_meter_factor=TEPCO_NIGHT_GRID_METER_FACTOR), **kwargs
    )
    assert calibrated.required_night_charge_kwh == pytest.approx(baseline.required_night_charge_kwh)
    assert calibrated.target_soc_percent == baseline.target_soc_percent
    assert calibrated.expected_day_buy_kwh == pytest.approx(baseline.expected_day_buy_kwh)
    assert calibrated.night_charge_cost_yen == pytest.approx(
        baseline.night_charge_cost_yen * TEPCO_NIGHT_GRID_METER_FACTOR
    )


def test_feedback_replays_recorded_calibration_without_changing_soc() -> None:
    baseline = SocCostModel(39.1, 28.85, 1.0, 0.0, export_value_mode="neutral")
    kwargs = dict(target_soc_percent=40.0, capacity_kwh=10.0, soc_now_percent=0.0,
                  hourly_pv_kwh={}, hourly_load_kwh={}, peak_target_soc_percent=0.0,
                  peak_unmet_rate_yen_per_kwh=0.0)
    old = _simulate_actual_day(cost_model=baseline, **kwargs)
    calibrated = _simulate_actual_day(
        cost_model=replace(baseline, night_grid_meter_factor=TEPCO_NIGHT_GRID_METER_FACTOR), **kwargs
    )
    assert calibrated["required_night_charge_kwh"] == old["required_night_charge_kwh"]
    assert calibrated["end_soc_percent"] == old["end_soc_percent"]
    assert calibrated["objective_yen"] == pytest.approx(old["objective_yen"] * TEPCO_NIGHT_GRID_METER_FACTOR)


def test_carried_energy_uses_same_calibrated_night_purchase_basis() -> None:
    model = SocCostModel(39.1, 28.85, 1.0, 0.0, export_value_mode="neutral",
                         night_grid_meter_factor=TEPCO_NIGHT_GRID_METER_FACTOR)
    contracted = apply_financial_contract(model, "2026-12-14")
    assert contracted.terminal_energy_value_yen_per_kwh == pytest.approx(
        28.85 * TEPCO_NIGHT_GRID_METER_FACTOR
    )


def test_calibrated_cost_selects_the_economically_cheaper_candidate() -> None:
    model = SocCostModel(29.0, 28.85, 1.0, 0.0, export_value_mode="neutral")
    kwargs = dict(capacity_kwh=1.0, soc_now_percent=0.0, reserve_soc_percent=0.0,
                  hourly_load_kwh={18: 1.0}, hourly_pv_kwh={},
                  uncertainty=PvForecastUncertainty(1.0, 0.0, 0.0, 0, "test"),
                  joint_scenarios=(ForecastScenario("one", 1.0, 1.0, 1.0),))
    baseline = optimize_soc_by_expected_cost(cost_model=model, **kwargs)
    corrected = optimize_soc_by_expected_cost(
        cost_model=replace(model, night_grid_meter_factor=TEPCO_NIGHT_GRID_METER_FACTOR), **kwargs
    )
    assert baseline is not None and corrected is not None
    assert baseline.target_soc_7_percent == 100.0
    assert corrected.target_soc_7_percent == 0.0
    assert corrected.total_expected_cost_yen == pytest.approx(29.0)


@pytest.mark.parametrize("factor", [0.0, -1.0, float("nan"), float("inf")])
def test_invalid_factor_cannot_enter_cost_optimization(factor: float) -> None:
    model = SocCostModel(39.1, 28.85, 1.0, 0.0, night_grid_meter_factor=factor)
    with pytest.raises(ValueError, match="night-grid meter factor"):
        evaluate_soc_candidate(
            target_soc_percent=0.0, soc_now_percent=0.0, capacity_kwh=10.0,
            hourly_load_kwh={}, hourly_pv_kwh={},
            uncertainty=PvForecastUncertainty(1.0, 0.0, 0.0, 0, "test"),
            cost_model=model,
        )

@pytest.fixture(autouse=True)
def historical_three_am_schedule(monkeypatch):
    from datetime import time

    from app.runtime import night_soc_time_contract as timing

    monkeypatch.setattr(timing, "NIGHT_CHARGE_START", time(3))
