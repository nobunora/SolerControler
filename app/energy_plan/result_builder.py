from __future__ import annotations

import json
import os
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from app.forecasting.pv_clear_ghi import ClearGhiForecast

from app.energy_plan import EnergyPlanOutput as EnergyModelOutput, PlanDocumentV1, summarize_hourly_pv as _hourly_pv_totals
from app.energy_plan.energy_model import to_dict
from app.energy_plan.optimization import OptimizationDecision, apply_uncertainty_floor as _apply_uncertainty_floor
from app.energy_plan.plan_quality import _build_plan_quality, _candidate_reason_summary, _decision_cost_breakdown, _to_optional_float
from app.energy_plan.soc_constraints import SocConstraintSet, active_constraint_names as _active_constraint_names
from app.energy_plan.soc_cost import to_plain_dict
from app.energy_plan.night_soc_projection import build_night_soc_projection
from app.energy_plan.night_charge_capacity import first_half_load_shares
from app.energy_plan.monitoring_history import night_grid_calibration_evidence
from app.runtime.forced_charge_monitor import estimate_forced_charge_rate_percent_per_hour

if TYPE_CHECKING:
    from app.energy_plan.workflow import ConsumptionForecastBundle, EnergyModelContext, NightChargePreparation, PvForecastBundle


def _clear_ghi_trace(forecast: ClearGhiForecast, *, timezone: str, hourly_load_kwh: dict[int, float]) -> dict[str, Any]:
    """Serialize the calculation that was used; do not recalculate or fetch inputs."""
    start = datetime.combine(forecast.target_date, time(), tzinfo=ZoneInfo(timezone))
    calibration = forecast.calibration
    pv = forecast.pv_kwh
    return {
        "schema_version": 1, "model_id": calibration.model_id, "basis_version": calibration.basis_version,
        "site_fingerprint": calibration.site_fingerprint, "target_date": forecast.target_date.isoformat(), "timezone": timezone,
        "as_of": forecast.as_of.isoformat(), "retrieved_at": forecast.retrieved_at.isoformat(),
        "provider_issued_at": forecast.provider_issued_at.isoformat() if forecast.provider_issued_at else None,
        "forecast_sha256": forecast.forecast_hash, "calibration_sha256": calibration.sha256,
        "calibration_pack": json.loads(calibration.raw_bytes),
        "hourly": [{"hour": hour, "interval_start": (start + timedelta(hours=hour)).isoformat(),
                    "interval_end": (start + timedelta(hours=hour + 1)).isoformat(),
                    "source_time": stamp.isoformat() if stamp else None, "q_kwh_m2": forecast.q_kwh_m2[hour],
                    "f_kwh_m2": forecast.f_kwh_m2[hour], "coefficient_raw": forecast.c_raw[hour], "pv_kwh": pv[hour]}
                   for hour, stamp in enumerate(forecast.source_times)],
        "repaired_hours": list(forecast.repaired_hours),
        "totals": {"full_day_pv_kwh": sum(pv), "decision_day_pv_kwh": sum(pv[7:23]),
                   "morning_pv_kwh": sum(pv[7:10]), "midday_pv_kwh": sum(pv[10:16]), "evening_pv_kwh": sum(pv[16:23]),
                   "decision_day_load_kwh": sum(hourly_load_kwh[h] for h in range(7, 23)),
                   "midday_load_kwh": sum(hourly_load_kwh[h] for h in range(10, 16))},
        "value_precision": "internal_full_precision_persisted_hourly_4dp",
        "source_radiation_semantics": "previous_hour_mean_w_m2_to_interval_kwh_m2",
    }
def _build_energy_model_output(
    context: EnergyModelContext,
    consumption: ConsumptionForecastBundle,
    night_charge: NightChargePreparation,
    pv_forecast: PvForecastBundle,
    constraints: SocConstraintSet,
    decision: OptimizationDecision,
) -> EnergyModelOutput:
    from app.energy_plan.workflow import (
        _consumption_forecast_to_dict,
        _occupancy_adjustment_to_dict,
    )

    coefficients: dict[str, Any] = to_dict(context.coefficients)
    array_forecast = night_charge.pv_array_forecast
    if isinstance(array_forecast, dict) and array_forecast.get("enabled"):
        calibration = array_forecast.get("calibration", {})
        arrays = array_forecast.get("arrays", [])
        if isinstance(calibration, dict):
            factor = _to_optional_float(calibration.get("effective_factor"))
            if factor is None:
                factor = _to_optional_float(calibration.get("factor"))
            if factor is not None:
                coefficients["pv_array_calibration_factor"] = factor
        if isinstance(arrays, list):
            coefficients["pv_array_total_capacity_kw"] = sum(
                _to_optional_float(array.get("capacity_kw")) or 0.0
                for array in arrays
                if isinstance(array, dict)
            )
    uncertainty = pv_forecast.uncertainty
    coefficients["pv_forecast_error_ratio_mean"] = uncertainty.mean_multiplier
    coefficients["pv_forecast_error_ratio_std"] = uncertainty.std_multiplier
    coefficients["pv_forecast_error_ratio_variance"] = uncertainty.variance_multiplier
    coefficients["pv_forecast_error_ratio_sample_count"] = float(uncertainty.sample_count)
    physical_scales = pv_forecast.physical_diagnostics.get("scales")
    if isinstance(physical_scales, dict):
        radiation_scale = _to_optional_float(physical_scales.get("radiation_scale"))
        global_bias_scale = _to_optional_float(physical_scales.get("global_bias_scale"))
        if radiation_scale is not None:
            coefficients["physical_pv_radiation_scale"] = radiation_scale
        if global_bias_scale is not None:
            coefficients["physical_pv_global_bias_scale"] = global_bias_scale

    result_payload = decision.result_payload
    final_pv_totals = _hourly_pv_totals(pv_forecast.hourly_pv_kwh)
    result_payload["final_predicted_pv_kwh"] = final_pv_totals["total_kwh"]
    result_payload["final_predicted_morning_pv_kwh"] = final_pv_totals["morning_kwh"]
    result_payload["final_predicted_midday_pv_kwh"] = final_pv_totals["midday_kwh"]
    result_payload["final_predicted_evening_pv_kwh"] = final_pv_totals["evening_kwh"]
    result_payload["final_pv_forecast_source"] = pv_forecast.source
    optimization_payload = decision.optimization_payload
    cost_payload = decision.cost_optimization_payload
    meter_evidence: dict[str, Any] | None = None
    if isinstance(cost_payload, dict):
        cost_model = cost_payload.get("cost_model")
        meter_factor = _to_optional_float(cost_model.get("night_grid_meter_factor")) if isinstance(cost_model, dict) else None
        if meter_factor is not None and meter_factor != 1.0:
            meter_evidence = night_grid_calibration_evidence(
                context.billing_rows if context.billing_rows is not None else context.rows,
                target_date=context.target_date, factor=meter_factor,
                as_of=datetime.now(ZoneInfo(context.config.timezone)),
            )
    plan_quality = _build_plan_quality(
        forecast=context.forecast,
        optimization_payload=optimization_payload,
        result_payload=result_payload,
    )
    active_constraints = _active_constraint_names(
        morning_headroom_guard=constraints.morning_headroom,
        daytime_net_surplus_headroom_guard=constraints.daytime_net_surplus,
        historical_soc_gain_guard=constraints.historical_soc_gain,
        respect_morning_headroom_guard=(
            bool(optimization_payload.get("respect_morning_headroom_guard"))
            if isinstance(optimization_payload, dict)
            else True
        ),
    )
    objective = (
        "minimize_night_charge_plus_day_buy_plus_sell_loss_plus_peak_unmet_plus_monthly_tier_plus_decision_prior_cost"
        if cost_payload is not None
        else "legacy_peak_soc_objective"
    )
    night_projection = build_night_soc_projection(
        target_date=context.target_date, timezone_name=context.config.timezone,
        generated_at=datetime.now(ZoneInfo(context.config.timezone)),
        rows=context.billing_rows if context.billing_rows is not None else context.rows,
        target_soc=result_payload.get("target_soc_7_percent"),
        soc_per_kwh_charge=context.coefficients.soc_per_kwh_charge,
        rate_info=night_charge.charge_rate_info or estimate_forced_charge_rate_percent_per_hour(context.csv_paths),
        battery_response=context.battery_response,
        hourly_load_kwh=pv_forecast.hourly_load_kwh,
        hourly_pv_kwh=pv_forecast.hourly_pv_kwh,
        first_half_shares=first_half_load_shares(context.rows, target_date=context.target_date),
    )
    if night_projection.get("status") == "ready" and result_payload.get("expected_morning_soc_percent") is not None:
        expected = float(result_payload["expected_morning_soc_percent"])
        cutoff_soc = float(night_projection["estimated_soc_at_cutoff_percent"])
        if abs(expected - cutoff_soc) > 0.00011:
            raise ValueError("night SOC projection and optimizer use different starting observations")
    document = PlanDocumentV1(
        csv_paths=[str(path) for path in context.csv_paths],
        plan_quality=plan_quality,
        forecast=context.forecast,
        pv_array_forecast=array_forecast,
        historical_profile=context.historical_profile,
        consumption_forecast=_consumption_forecast_to_dict(consumption.daily),
        base_consumption_forecast=_consumption_forecast_to_dict(consumption.base_daily),
        weather_history=consumption.training_diagnostics,
        occupancy_adjustment=_occupancy_adjustment_to_dict(consumption.occupancy_adjustment),
        coefficients=coefficients,
        inputs=to_dict(night_charge.inputs),
        result=result_payload,
        daytime_soc_optimization=optimization_payload,
        decision_rationale={
            "night_soc_projection": night_projection,
            **({"night_grid_meter_calibration": meter_evidence} if meter_evidence is not None else {}),
            **({"battery_response": context.battery_response.to_payload(),
                "battery_calibration": context.battery_calibration}
               if context.battery_response is not None else {}),
            **({"hourly_pv_bias_model": pv_forecast.ideal_max_provenance.get("hourly_pv_bias_model")}
               if pv_forecast.ideal_max_provenance is not None else {}),
            **({"pv_ideal_max": pv_forecast.ideal_max_provenance}
               if pv_forecast.ideal_max_provenance is not None else {}),
            **({"pv_clear_ghi": _clear_ghi_trace(pv_forecast.clear_ghi_forecast, timezone=context.config.timezone,
                                               hourly_load_kwh=pv_forecast.hourly_load_kwh)}
               if pv_forecast.clear_ghi_forecast is not None else {}),
            "plan_quality": plan_quality,
            "objective": objective,
            "selected_reason": (
                "lowest_total_cost_with_active_constraints"
                if cost_payload is not None
                else "legacy_peak_soc_objective_fallback"
            ),
            "active_constraints": active_constraints,
            "rejected_candidates": _candidate_reason_summary(optimization_payload),
            "cost_breakdown_yen": _decision_cost_breakdown(optimization_payload),
            "historical_daytime_soc_gain_guard": constraints.historical_soc_gain,
            "morning_pv_headroom_guard": constraints.morning_headroom,
            "daytime_net_surplus_headroom_guard": constraints.daytime_net_surplus,
            "hourly_weather_pv_shape": pv_forecast.hourly_weather_shape,
            "pv_physical_forecast": pv_forecast.physical_diagnostics,
            "forecast_correction": pv_forecast.correction.get("rationale", {}),
            "soc_decision_feedback_prior": (
                cost_payload.get("soc_decision_feedback_prior", {})
                if isinstance(cost_payload, dict)
                else {}
            ),
            "final_pv_forecast": {
                **final_pv_totals,
                "source": result_payload["final_pv_forecast_source"],
                "legacy_result_predicted_pv_kwh": result_payload.get("predicted_pv_kwh"),
            },
            "pv_uncertainty": to_plain_dict(_apply_uncertainty_floor(uncertainty)),
            "raw_target_soc_7_percent": result_payload.get("target_soc_7_percent_base"),
            "final_target_soc_7_percent": result_payload.get("target_soc_7_percent"),
            "final_required_night_charge_kwh": result_payload.get("required_night_charge_kwh"),
        },
    )
    return EnergyModelOutput(
        document=document,
        output_path=Path(os.getenv("KP_NIGHT_PLAN_PATH", "").strip()) if os.getenv("KP_NIGHT_PLAN_PATH", "").strip()
            else context.config.artifacts_dir / "night_charge_plan.json",
    )


