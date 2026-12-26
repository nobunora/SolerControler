"""最下部の表へ渡す「計画が実際に使った値」と、説明欄の時刻の契約。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.dashboard.slice_assembler import _build_plan_decision_summary, extract_pv_forecast_diagnostics
from app.runtime import night_soc_time_contract as contract


def plan() -> dict[str, Any]:
    hourly = {str(hour): 1.0 for hour in range(24)}
    return {
        "forecast": {"date": "2026-12-26"},
        "result": {
            "target_soc_7_percent": 100.0, "required_night_charge_kwh": 9.149539461792017,
            "expected_morning_soc_percent": 100.0, "predicted_pv_kwh": 7.578856419630463,
            "soc_expected_day_buy_kwh": 8.734953956673031, "soc_expected_sell_kwh": 0.0,
        },
        "inputs": {"daytime_load_forecast_kwh": 23.467774894186594, "reserve_soc_percent": 0.0},
        "daytime_soc_optimization": {
            "hourly_load_forecast_kwh": hourly,
            "cost_model": {
                "night_buy_rate_yen_per_kwh": 28.9, "day_tier1_rate_yen_per_kwh": 31.85,
                "day_tier2_rate_yen_per_kwh": 39.15, "day_tier3_rate_yen_per_kwh": 43.62,
                "day_tier1_upper_kwh": 90.0, "day_tier2_upper_kwh": 230.0,
                "sell_revenue_yen_per_kwh": 24.0, "monthly_day_buy_kwh_before_target": 102.236,
            },
        },
        "decision_rationale": {
            "cost_breakdown_yen": {
                "night_charge_yen": 266.4610222633538, "expected_day_buy_yen": 341.9734474037489,
                "total_expected_yen": 608.4344696671027,
            },
            "night_soc_projection": {
                "charge_start_time": "02:00", "charge_end_time": "06:45", "initial_soc_percent": 0.0,
                "target_reachable": True, "target_reached_at": "2026-12-26T04:42:36.538166+09:00",
                "estimated_soc_at_cutoff_percent": 100.0, "grid_limit_kw_assuming_unity_power_factor": 5.0,
                "hourly_soc_percent": hourly,
                "charge_rate": {
                    "percent_per_hour": 36.898333597159095, "sample_count": 12, "lookback_days": 14,
                    "source": "csv-14d-degradation-trend-ewma-soc-rate",
                },
            },
            "battery_response": {
                "charge_soc_per_kwh": 10.909177756102524, "discharge_soc_per_kwh": 12.78301811468968,
                "drift_soc_per_hour": 0.011820641140258893, "hourly_charge_soc_per_kwh": hourly,
            },
            "battery_calibration": {"adopted": True, "training_counts": {"intervals": 2076, "dates": 72}},
        },
    }


def test_summary_carries_the_values_the_plan_actually_used():
    summary = _build_plan_decision_summary(plan())
    # 採用された蓄電池応答をそのまま渡す（保存係数の基準値ではない）。
    assert summary["battery_response_source"] == "adopted"
    assert summary["charge_soc_per_kwh"] == 10.909178 and summary["discharge_soc_per_kwh"] == 12.783018
    assert summary["drift_soc_per_hour"] == 0.011821
    assert summary["battery_training_intervals"] == 2076 and summary["battery_training_dates"] == 72
    assert summary["target_soc_percent"] == 100.0 and summary["night_charge_kwh"] == 9.149539
    assert summary["initial_soc_percent"] == 0.0 and summary["target_reachable"] is True
    assert summary["charge_start_time"] == "02:00" and summary["charge_end_time"] == "06:45"
    assert summary["charge_rate_percent_per_hour"] == 36.898334 and summary["charge_rate_sample_count"] == 12
    assert summary["night_buy_rate_yen_per_kwh"] == 28.9 and summary["day_tier3_rate_yen_per_kwh"] == 43.62
    assert summary["expected_total_cost_yen"] == 608.43447 and summary["reserve_soc_percent"] == 0.0


def test_summary_is_small_scalar_only_and_replaces_the_dead_overnight_field():
    document = plan()
    diagnostics = extract_pv_forecast_diagnostics(document)
    summary = diagnostics["plan_decision"]
    assert summary == _build_plan_decision_summary(document)
    # 時間別の配列は渡さない。転送量は初期表示の一部なので上限を固定する。
    assert all(isinstance(value, (bool, int, float, str)) for value in summary.values())
    assert len(json.dumps(summary, separators=(",", ":"), allow_nan=False).encode()) <= 2048
    # 書き込むコードが無く常に空だった項目は、画面へ渡さない。
    assert "overnight_load_forecast" not in diagnostics


def test_response_source_distinguishes_adopted_retained_and_baseline():
    document = plan()
    calibration = document["decision_rationale"]["battery_calibration"]
    calibration.update(adopted=False, retained_previous_response=True)
    assert _build_plan_decision_summary(document)["battery_response_source"] == "retained"
    calibration.update(retained_previous_response=False, retained_previous_model=True)
    assert _build_plan_decision_summary(document)["battery_response_source"] == "retained"
    calibration.update(retained_previous_model=False)
    assert _build_plan_decision_summary(document)["battery_response_source"] == "baseline"
    # 応答そのものが保存されていない計画では、採否も示さない。
    del document["decision_rationale"]["battery_response"]
    summary = _build_plan_decision_summary(document)
    assert "battery_response_source" not in summary and "charge_soc_per_kwh" not in summary


def test_missing_or_invalid_values_are_omitted_not_invented():
    assert _build_plan_decision_summary({}) == {}
    assert _build_plan_decision_summary({"result": "broken", "decision_rationale": []}) == {}
    document = plan()
    document["result"].update(target_soc_7_percent=float("nan"), required_night_charge_kwh="9.1", expected_morning_soc_percent=140.0)
    projection = document["decision_rationale"]["night_soc_projection"]
    projection.update(charge_start_time="2:00", target_reachable="yes", target_reached_at="2026-12-26T04:42:36", initial_soc_percent=True)
    projection["charge_rate"].update(percent_per_hour=float("inf"), sample_count=12.5, source="bad source\n")
    summary = _build_plan_decision_summary(document)
    for key in ("target_soc_percent", "night_charge_kwh", "expected_morning_soc_percent", "charge_start_time", "target_reachable",
                "target_reached_at", "initial_soc_percent", "charge_rate_percent_per_hour", "charge_rate_sample_count", "charge_rate_source"):
        assert key not in summary
    assert summary["charge_end_time"] == "06:45"
    json.dumps(summary, allow_nan=False)


def test_explanation_times_match_the_time_contract():
    template = (Path(__file__).resolve().parents[1] / "templates" / "dashboard.html").read_text(encoding="utf-8")
    start = template.index('<div class="equation">')
    explanation = template[start:template.index("</div>", start)]
    forecast = contract.forecast_start_minutes()
    for label in (f"{forecast // 60:02d}:{forecast % 60:02d}", contract.NIGHT_CHARGE_START.strftime("%H:%M"),
                  contract.FORCED_MONITOR_CUTOFF.strftime("%H:%M"), contract.GREEN_START.strftime("%H:%M")):
        assert f"<b>{label}</b>" in explanation
    # 充電開始時刻を逆算していた旧方式の説明を戻さない。
    for obsolete in ("逆算", "カットオフ", "operation_conditions.json", "0時跨ぎ禁止"):
        assert obsolete not in explanation
