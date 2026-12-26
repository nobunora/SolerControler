from __future__ import annotations

import csv
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.energy_plan.monitoring_history import (
    load_monitoring_history, merge_monitoring_rows, missing_billing_days_projection,
    recent_forecast_rows, validate_current_billing_history,
)
from app.energy_plan.monthly_projection import (
    expected_rest_of_month_day_buy_kwh, monthly_day_buy_kwh_before_target,
)
from app.energy_plan.financial_contract import apply_financial_contract
from app.energy_plan.soc_cost import SocCostModel
from app.energy_plan.workflow import _read_rows, _load_execution_context, EnergyModelConfig


def day_rows(day: str, **changes):
    start = datetime.fromisoformat(day)
    return [{"dt": start + timedelta(minutes=30 * slot), "pv": 0.0, "load": 0.2, "buy": 0.1, "sell": 0.0, "charge": 0.0, "discharge": 0.0, "soc": 20.0, **changes} for slot in range(48)]


def test_seven_observed_days_cross_months_years_and_missing_calendar_days():
    days = ["2025-11-01", "2025-12-29", "2025-12-30", "2025-12-31", "2026-01-01", "2026-01-04", "2026-01-06", "2026-01-07"]
    rows = [row for day in days for row in day_rows(day)] + day_rows("2026-01-08")
    selected = recent_forecast_rows(rows, target_date="2026-01-08")
    assert sorted({row["dt"].date().isoformat() for row in selected}) == days[-7:]
    assert len(selected) == 336
    assert all(row["pv"] == 0.0 for row in selected)  # measured zero remains valid


@pytest.mark.parametrize("invalid", [None, -0.1, float("nan"), float("inf")])
@pytest.mark.parametrize("key", ["pv", "load"])
def test_invalid_day_is_skipped_without_turning_missing_into_zero(key, invalid):
    rows = [row for day in range(1, 9) for row in day_rows(f"2026-10-{day:02d}")]
    rows[-1][key] = invalid
    selected = recent_forecast_rows(rows, target_date="2026-10-09")
    assert sorted({row["dt"].day for row in selected}) == list(range(1, 8))


def test_partial_day_and_duplicate_intervals_do_not_qualify():
    rows = day_rows("2026-10-07")[:-1]
    rows.append(dict(rows[0]))
    assert recent_forecast_rows(rows, target_date="2026-10-08") == []


def test_older_days_are_available_without_calendar_month_limit(tmp_path, monkeypatch):
    db = tmp_path / "history.db"
    monkeypatch.setenv("DATA_BACKEND", "sqlite")
    monkeypatch.setenv("DATA_DB_PATH", str(db))
    rows = [row for day in range(1, 8) for row in day_rows(f"2025-12-{day:02d}")]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE monitoring_samples (ts TEXT, pv_kwh REAL, load_kwh REAL, buy_kwh REAL, sell_kwh REAL, charge_kwh REAL, discharge_kwh REAL, soc_percent REAL)")
        conn.executemany("INSERT INTO monitoring_samples VALUES (?,?,?,?,?,?,?,?)", [(r["dt"].isoformat(), r["pv"], r["load"], r["buy"], r["sell"], r["charge"], r["discharge"], r["soc"]) for r in rows])
    selected = recent_forecast_rows(load_monitoring_history(target_date="2026-10-08"), target_date="2026-10-08")
    assert len(selected) == 336
    assert selected[0]["dt"].date().isoformat() == "2025-12-01"


def test_csv_and_storage_billing_aggregate_crosses_months_without_double_count(tmp_path, monkeypatch):
    stored = [row for day in range(15, 31) for row in day_rows(f"2026-09-{day:02d}")]
    path = tmp_path / "october.csv"
    headers = ["年月日", "時刻", "発電電力量[kWh]", "消費電力量[kWh]", "買電電力量[kWh]", "売電電力量[kWh]", "充電電力量[kWh]", "放電電力量[kWh]", "蓄電残量(SOC)[%]"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for day in range(1, 8):
            for r in day_rows(f"2026-10-{day:02d}"):
                writer.writerow([r["dt"].strftime("%Y/%m/%d"), r["dt"].strftime("%H:%M"), r["pv"], r["load"], r["buy"], r["sell"], r["charge"], r["discharge"], r["soc"]])
    fresh = _read_rows([path])
    combined = merge_monitoring_rows(stored + fresh, fresh)
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "14")
    assert validate_current_billing_history(combined, target_date="2026-10-08") == []
    billed = monthly_day_buy_kwh_before_target(combined, target_date="2026-10-08")
    assert billed["kwh"] == pytest.approx(23 * 32 * 0.1)
    assert billed["sample_day_count"] == 23
    # CSV -> billing-period aggregate -> contract -> stepped objective.
    cost_model = apply_financial_contract(SocCostModel(
        39.1, 28.85, .92, 0, monthly_day_buy_kwh_before_target=billed["kwh"],
        expected_rest_of_month_day_buy_kwh=20,
    ), "2026-10-08")
    assert cost_model.day_buy_cost_yen(2) == pytest.approx(2 * 39.1)
    assert cost_model.sell_opportunity_loss_yen_per_kwh == -24
    assert len(recent_forecast_rows(combined, target_date="2026-10-08")) == 336
    assert validate_current_billing_history(fresh, target_date="2026-10-08") == [
        f"2026-09-{day:02d}" for day in range(15, 31)]


def test_csv_missing_measurement_is_preserved(tmp_path: Path):
    path = tmp_path / "missing.csv"
    path.write_text("年月日,時刻,発電電力量[kWh],消費電力量[kWh],買電電力量[kWh],売電電力量[kWh]\n2026/10/07,12:00,,,1.2,0\n", encoding="utf-8")
    row = _read_rows([path])[0]
    assert row["pv"] is None and row["load"] is None
    assert row["buy"] == 1.2


def test_billing_coverage_uses_configured_day_window(monkeypatch):
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "14")
    monkeypatch.setenv("NIGHT8_DAY_START_HHMM", "08:00")
    monkeypatch.setenv("NIGHT8_DAY_END_HHMM", "09:00")
    rows = [{"dt": datetime(2026, 10, day, 7), "buy": 0.1} for day in range(15, 16)]
    assert validate_current_billing_history(rows, target_date="2026-10-16") == ["2026-10-15"]
    rows[0]["dt"] = datetime(2026, 10, 15, 8)
    assert validate_current_billing_history(rows, target_date="2026-10-16") == []


def test_default_context_uses_stored_previous_month_and_seven_days_for_fitting(tmp_path, monkeypatch):
    from app.energy_plan.energy_model import EnergyModelCoefficients

    stored = [row for day in range(15, 31) for row in day_rows(f"2026-09-{day:02d}")]
    fresh = [row for day in range(1, 8) for row in day_rows(f"2026-10-{day:02d}")]
    fresh += day_rows("2026-10-08", soc=25.0)[:3]
    monkeypatch.setattr("app.energy_plan.workflow._csv_paths_from_env_or_latest", lambda _: [tmp_path / "fresh.csv"])
    monkeypatch.setattr("app.energy_plan.workflow._read_rows", lambda _: fresh)
    monkeypatch.setattr("app.energy_plan.workflow.load_monitoring_history", lambda **_: stored)
    monkeypatch.setattr("app.energy_plan.workflow._forecast_from_env_or_api", lambda **_: {"date": "2026-10-08", "sun_hours": 10.0, "temp_c": 20.0})
    monkeypatch.setattr("app.energy_plan.workflow.load_occupancy_events_from_env", lambda: [])
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "14")
    fitted = []

    def fit(rows):
        fitted.extend(rows)
        return EnergyModelCoefficients(10, 10, 0, 0.9, 9, 0.9, 0.5, 0.4, 1.45, -0.0035, -0.005, 0.0003)

    monkeypatch.setattr("app.energy_plan.workflow.fit_coefficients_from_rows", fit)
    context = _load_execution_context(EnergyModelConfig.from_env())
    assert context.latest_soc_percent == 25.0
    assert context.history_selection["days"] == [f"2026-10-{day:02d}" for day in range(1, 8)]
    assert len(fitted) == 336 and len(context.rows) == 336
    assert len(context.consumption_rows) == 23 * 48
    assert context.load_training_selection["requested_day_count"] == 60
    assert all(row["dt"].date().isoformat() < "2026-10-08" for row in context.rows)
    assert monthly_day_buy_kwh_before_target(context.billing_rows, target_date="2026-10-08")["kwh"] == pytest.approx(73.6)


def test_training_window_preserves_complete_day_rules_and_seven_day_default():
    start = datetime(2026, 8, 1)
    rows = [row for offset in range(75) for row in day_rows((start + timedelta(days=offset)).date().isoformat())]
    rows[-49]["load"] = None
    rows.pop(-1)
    target = "2026-10-15"
    rows += day_rows(target, load=99.0)
    selected = recent_forecast_rows(rows, target_date=target, day_count=60)
    assert len(selected) == 60 * 48
    assert selected[-1]["dt"].date().isoformat() == "2026-10-12"
    assert len(recent_forecast_rows(rows, target_date=target)) == 7 * 48
    assert all(row["load"] == 0.2 for row in selected)
    with pytest.raises(ValueError, match="180"):
        recent_forecast_rows(rows, target_date=target, day_count=181)


def test_long_training_history_fetches_older_than_billing_window(tmp_path, monkeypatch):
    db = tmp_path / "history.db"
    monkeypatch.setenv("DATA_BACKEND", "sqlite")
    monkeypatch.setenv("DATA_DB_PATH", str(db))
    rows = [row for offset in range(90) for row in day_rows((datetime(2026, 7, 1) + timedelta(days=offset)).date().isoformat())]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE monitoring_samples (ts TEXT, pv_kwh REAL, load_kwh REAL)")
        conn.executemany("INSERT INTO monitoring_samples VALUES (?,?,?)", [(r["dt"].isoformat(),r["pv"],r["load"]) for r in rows])
    loaded = load_monitoring_history(target_date="2026-10-15", minimum_complete_days=60)
    selected = recent_forecast_rows(loaded, target_date="2026-10-15", day_count=60)
    assert len(selected) == 60 * 48
    assert selected[0]["dt"] < datetime(2026, 9, 1)


def _tiered_cost(before: float, rest: float) -> SocCostModel:
    return apply_financial_contract(SocCostModel(
        39.1, 28.85, .92, 0, monthly_day_buy_kwh_before_target=before,
        expected_rest_of_month_day_buy_kwh=rest,
    ), "2026-10-08")


def test_missing_billing_days_never_price_the_night_from_the_cheap_first_tier():
    """2026-10-08の障害: 累積173.121kWhが27.161kWhに見え、安い段階で朝5%を採用した。"""
    correct = _tiered_cost(173.121, 0.0).day_buy_cost_yen(10)
    undercounted = _tiered_cost(27.161, 0.0).day_buy_cost_yen(10)
    assert undercounted < correct  # 補正しなければ障害が再発する
    projection = missing_billing_days_projection(
        {"kwh": 0.0, "source": "previous_billing_period_incomplete"},
        observed_kwh=27.161, missing_days=["2026-09-15"],
    )
    assert projection["source"] == "tier2_floor_for_missing_billing_days"
    assert _tiered_cost(27.161, projection["kwh"]).day_buy_cost_yen(10) == pytest.approx(correct)
    # 観測分だけで第2段階を超えていれば、上乗せしない。
    assert missing_billing_days_projection(
        {"kwh": 0.0, "source": "previous_billing_period_incomplete"},
        observed_kwh=120.0, missing_days=["2026-09-15"],
    )["kwh"] == 0.0


def test_complete_billing_history_or_previous_actuals_keep_the_existing_projection():
    incomplete = {"kwh": 0.0, "source": "previous_billing_period_incomplete"}
    for missing_days in (None, []):
        assert missing_billing_days_projection(incomplete, observed_kwh=1.0, missing_days=missing_days) is incomplete
    previous = {"kwh": 150.0, "source": "previous_billing_period_daytime_buy"}
    assert missing_billing_days_projection(previous, observed_kwh=1.0, missing_days=["2026-10-01"]) is previous


def _history(first: str, last: str, *, skip: tuple[str, ...] = ()) -> list[dict]:
    day, end, rows = datetime.fromisoformat(first), datetime.fromisoformat(last), []
    while day <= end:
        if day.date().isoformat() not in skip:
            rows += day_rows(day.date().isoformat(), soc=30.0)
        day += timedelta(days=1)
    return rows


def _build_plan(monkeypatch, tmp_path, rows):
    """本番と同じ履歴選択から計画の保存まで通す。外部通信だけを固定値にする。"""
    from datetime import date

    from app.energy_plan import workflow
    from app.energy_plan.energy_model import EnergyModelCoefficients
    from app.forecasting.consumption import ConsumptionForecast
    from app.operations import battery_calibration_state
    from test_clear_ghi_runtime import NOW, pack

    target = "2026-10-15"
    start = datetime.fromisoformat(target)
    weather = {"date": target, "source": "synthetic", "temp_c": 20.0, "sun_hours": 8.0,
               **workflow._radiation_provenance(
                   {"time": [(start + timedelta(hours=hour)).isoformat(timespec="minutes") for hour in range(25)],
                    "shortwave_radiation": [400.0] * 25}, target_date=target, timezone="Asia/Tokyo"),
               "pv_forecast_retrieved_at": NOW.isoformat()}
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KP_NIGHT_PLAN_PATH", raising=False)
    monkeypatch.delenv("NIGHT8_DAY_TIER1_UPPER_KWH", raising=False)
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "4")  # 対象の請求期間は10/5から
    monkeypatch.setenv("FORECAST_CORRECTION_ENABLED", "false")
    monkeypatch.setenv("SOC_EXPORT_CONTRACT_STATUS", "inactive")
    monkeypatch.setenv("SOC_EXPORT_VALUE_MODE", "penalty")
    monkeypatch.setattr(workflow, "_csv_paths_from_env_or_latest", lambda _: [])
    monkeypatch.setattr(workflow, "_read_rows", lambda _: rows[-48:])
    monkeypatch.setattr(workflow, "load_monitoring_history", lambda **_: rows)
    monkeypatch.setattr(workflow, "_forecast_from_env_or_api", lambda **_: weather)
    monkeypatch.setattr(workflow, "load_occupancy_events_from_env", lambda: [])
    monkeypatch.setattr(workflow, "load_soc_decision_prior_from_firestore", lambda **_: {"applied": False})
    monkeypatch.setattr(battery_calibration_state, "load_previous_battery_calibration", lambda **_: {})
    monkeypatch.setattr(workflow, "fit_coefficients_from_rows", lambda _: EnergyModelCoefficients(
        10., 10., 0., .9, 10., .7, .5, .2, 2., -.01, -.01, .001))
    daily = ConsumptionForecast(date(2026, 10, 15), .6, 8., "synthetic", 7, [])
    monkeypatch.setattr(workflow, "_build_consumption_forecasts", lambda context: workflow.ConsumptionForecastBundle(
        daily, daily, {"history_selection": context.history_selection}, None))
    config = replace(EnergyModelConfig.from_env(), artifacts_dir=tmp_path, latitude=35, longitude=135,
                     timezone="Asia/Tokyo", cost_optimization_enabled=True)
    output = workflow.build_energy_plan(config, calibration=pack(), as_of=NOW)
    output.persist()
    return json.loads(output.output_path.read_text(encoding="utf-8"))


def _degraded_events(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return [line for line in lines if line.get("event") == "billing_history_degraded"]


def test_complete_billing_history_adds_no_marker_warning_or_tariff_change(monkeypatch, tmp_path, capsys):
    rows = _history("2026-09-05", "2026-10-14")
    plan = _build_plan(monkeypatch, tmp_path, rows)
    assert _degraded_events(capsys) == []
    assert set(plan["weather_history"]["history_selection"]) == {"policy", "days", "sample_count", "requested_day_count"}
    optimization = plan["daytime_soc_optimization"]
    # 料金の入力は、既存の2関数の値とすべての桁で一致する。
    assert optimization["monthly_day_buy_before_target"] == monthly_day_buy_kwh_before_target(rows, target_date="2026-10-15")
    assert optimization["expected_rest_of_month_day_buy"] == expected_rest_of_month_day_buy_kwh(rows, target_date="2026-10-15")


@pytest.mark.parametrize("previous_complete", [True, False])
def test_missing_billing_days_still_produce_a_marked_plan(monkeypatch, tmp_path, capsys, previous_complete):
    missing = ("2026-10-06", "2026-10-07")
    rows = _history("2026-09-05" if previous_complete else "2026-10-05", "2026-10-14", skip=missing)
    plan = _build_plan(monkeypatch, tmp_path, rows)
    assert 0 <= plan["result"]["target_soc_7_percent"] <= 100
    selection = plan["weather_history"]["history_selection"]
    assert selection["billing_history_status"] == "degraded_missing_days"
    assert selection["billing_missing_days"] == list(missing)
    assert _degraded_events(capsys) == [{
        "event": "billing_history_degraded", "severity": "WARNING", "target_date": "2026-10-15",
        "missing_day_count": 2, "missing_days": list(missing),
    }]
    optimization = plan["daytime_soc_optimization"]
    observed = optimization["monthly_day_buy_before_target"]
    assert observed["kwh"] == pytest.approx(8 * 32 * 0.1)  # 欠けた日の買電量は作らない
    rest = optimization["expected_rest_of_month_day_buy"]
    if previous_complete:
        assert rest == expected_rest_of_month_day_buy_kwh(rows, target_date="2026-10-15")
    else:
        assert rest["source"] == "tier2_floor_for_missing_billing_days"
        assert observed["kwh"] + rest["kwh"] == pytest.approx(90.0)


def test_no_complete_observed_day_still_stops_the_plan(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="no complete observed days"):
        _build_plan(monkeypatch, tmp_path, day_rows("2026-10-14")[:-1])
