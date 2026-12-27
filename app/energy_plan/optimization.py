"""Scenario preparation shared by Energy Plan SOC optimizers."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from typing import Any, Callable, TYPE_CHECKING
from zoneinfo import ZoneInfo

from app.configuration.electricity_tariff import current_tariff_schedule, rates_on
from app.domain.tariff import DEFAULT_DAY_TIER1_UPPER_KWH, DEFAULT_DAY_TIER2_UPPER_KWH
from app.energy_plan.env_values import _env_bool, _env_float, _env_float_clamped
from app.energy_plan.energy_model import DaytimeSocOptimizationResult
from app.energy_plan.energy_model import optimize_target_soc_for_daytime, to_dict
from app.energy_plan.decision_feedback import load_soc_decision_prior_from_firestore
from app.energy_plan.financial_contract import apply_financial_contract
from app.energy_plan.soc_cost import SocCostModel, SocOptimizationRequest, optimize_soc_request, to_plain_dict
from app.energy_plan.soc_cost import DEFAULT_SIGMA_BUCKETS, TEPCO_NIGHT_GRID_METER_FACTOR, ForecastScenario, PvForecastUncertainty, SigmaBucket
from app.energy_plan.night_charge_capacity import NIGHT_GRID_LIMIT_KW, first_half_load_shares, simulate_night_charge_capacity
from app.runtime.forced_charge_monitor import estimate_forced_charge_rate_percent_per_hour
from app.runtime import night_soc_time_contract as timing

if TYPE_CHECKING:
    from app.energy_plan.soc_constraints import SocConstraintSet
    from app.energy_plan.workflow import EnergyModelConfig, EnergyModelContext, NightChargePreparation, PvForecastBundle


@dataclass(frozen=True)
class LegacyOptimizationDecision:
    result: DaytimeSocOptimizationResult | None
    payload: dict[str, object] | None


@dataclass
class OptimizationDecision:
    result_payload: dict[str, Any]
    optimization_payload: dict[str, object] | None
    cost_optimization_payload: dict[str, object] | None


def run_legacy_optimizer(
    *, capacity_kwh: float, soc_now_percent: float, reserve_soc_percent: float,
    battery_round_trip_efficiency: float, hourly_load_kwh: dict[int, float],
    hourly_pv_kwh: dict[int, float], sunset_hour: int, soc_step_percent: float,
    target_peak_soc_percent: float, buy_tolerance_kwh: float, sell_tolerance_kwh: float,
    max_target_soc_percent: float, morning_headroom: dict[str, object],
    daytime_net_surplus: dict[str, object], historical_soc_gain: dict[str, object],
    hourly_weather_shape: dict[str, object], physical_diagnostics: dict[str, object],
) -> LegacyOptimizationDecision:
    result = optimize_target_soc_for_daytime(
        effective_capacity_kwh_value=capacity_kwh, soc_now_percent=soc_now_percent,
        reserve_soc_percent=reserve_soc_percent, battery_round_trip_efficiency=battery_round_trip_efficiency,
        hourly_load_kwh=hourly_load_kwh, hourly_pv_kwh=hourly_pv_kwh, sunset_hour=sunset_hour,
        soc_step_percent=soc_step_percent, target_peak_soc_percent=target_peak_soc_percent,
        buy_tolerance_kwh=buy_tolerance_kwh, sell_tolerance_kwh=sell_tolerance_kwh,
        max_target_soc_percent=max_target_soc_percent,
    )
    if result is None:
        return LegacyOptimizationDecision(None, None)
    payload: dict[str, object] = {**to_dict(result), "objective": "avoid_daytime_buy_and_sell_then_peak_soc_near_target", "target_peak_soc_percent": target_peak_soc_percent, "buy_tolerance_kwh": buy_tolerance_kwh, "sell_tolerance_kwh": sell_tolerance_kwh, "target_soc_7_percent_after_peak_objective": result.target_soc_7_percent, "required_night_charge_kwh_after_peak_objective": result.required_night_charge_kwh, "legacy_pv_headroom_cap": {"applied": False, "reason": "replaced_by_peak_soc_objective"}, "morning_pv_headroom_guard": morning_headroom, "daytime_net_surplus_headroom_guard": daytime_net_surplus, "historical_daytime_soc_gain_guard": historical_soc_gain, "sunset_hour": sunset_hour, "hourly_weather_pv_shape": hourly_weather_shape, "pv_physical_forecast": physical_diagnostics, "hourly_load_forecast_kwh": {str(key): round(value, 4) for key, value in sorted(hourly_load_kwh.items())}, "hourly_pv_forecast_kwh": {str(key): round(value, 4) for key, value in sorted(hourly_pv_kwh.items())}}
    return LegacyOptimizationDecision(result, payload)


def cost_max_target_soc(
    *, respect_morning_headroom: bool, apply_pv_headroom_caps: bool,
    morning_headroom: dict[str, object], daytime_net_surplus: dict[str, object],
    historical_soc_gain: dict[str, object],
) -> float:
    """Return the optimizer's SOC ceiling after applicable safety guards."""
    maximum = 100.0
    if respect_morning_headroom and apply_pv_headroom_caps:
        maximum = _cap_or_unbounded(morning_headroom.get("cap_target_soc_percent"))
    for guard in (daytime_net_surplus, historical_soc_gain):
        if apply_pv_headroom_caps and guard.get("applied"):
            maximum = min(maximum, _cap_or_unbounded(guard.get("cap_target_soc_percent")))
    return maximum


def apply_uncertainty_floor(uncertainty: PvForecastUncertainty) -> PvForecastUncertainty:
    floor = max(0.0, _env_float("SOC_COST_PV_UNCERTAINTY_STD_FLOOR", 0.30))
    std = max(uncertainty.std_multiplier, floor)
    return PvForecastUncertainty(uncertainty.mean_multiplier, std, std * std, uncertainty.sample_count, uncertainty.source if std == uncertainty.std_multiplier else f"{uncertainty.source}+std_floor")


def sigma_buckets() -> tuple[SigmaBucket, ...]:
    if not _env_bool("SOC_COST_UPSIDE_SCENARIO_ENABLED", False):
        return DEFAULT_SIGMA_BUCKETS
    probability = _env_float_clamped("SOC_COST_UPSIDE_SCENARIO_PROBABILITY", 0.08, min_value=0.0, max_value=0.5)
    if probability <= 0:
        return DEFAULT_SIGMA_BUCKETS
    total = sum(max(0.0, bucket.probability) for bucket in DEFAULT_SIGMA_BUCKETS) or 1.0
    base = tuple(SigmaBucket(bucket.label, max(0.0, bucket.probability) / total * (1.0 - probability), bucket.z_value) for bucket in DEFAULT_SIGMA_BUCKETS)
    return base + (SigmaBucket("pv_upside_guard", probability, _env_float("SOC_COST_UPSIDE_SCENARIO_Z", 3.0)),)


def weather_upside_probability(forecast: dict[str, object]) -> float:
    if not _env_bool("SOC_COST_WEATHER_UPSIDE_SCENARIO_ENABLED", True):
        return 0.0
    if str(forecast.get("weather_class") or "").strip().lower() not in {"cloudy", "rain", "rainy"}:
        return 0.0
    return _env_float_clamped("SOC_COST_WEATHER_UPSIDE_SCENARIO_PROBABILITY", 0.12, min_value=0.0, max_value=0.5)


def load_scenarios(forecast_correction: dict[str, object] | None = None) -> tuple[ForecastScenario, ...] | None:
    if not _env_bool("SOC_COST_LOAD_SCENARIOS_ENABLED", True):
        return None
    adaptive = (forecast_correction or {}).get("load_scenarios")
    if isinstance(adaptive, list):
        scenarios: list[ForecastScenario] = []
        for item in adaptive:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            probability = _optional_float(item.get("probability"))
            multiplier = _optional_float(item.get("multiplier"))
            if label and probability is not None and probability > 0 and multiplier is not None and multiplier > 0:
                scenarios.append(ForecastScenario(label, probability, 1.0, multiplier))
        if scenarios:
            return tuple(scenarios)
    low = _env_float_clamped("SOC_COST_LOAD_LOW_PROBABILITY", 0.20, min_value=0.0, max_value=1.0)
    high = _env_float_clamped("SOC_COST_LOAD_HIGH_PROBABILITY", 0.20, min_value=0.0, max_value=1.0)
    return (
        ForecastScenario("load_low", low, 1.0, _env_float("SOC_COST_LOAD_LOW_MULTIPLIER", 0.82)),
        ForecastScenario("load_mid", max(0.0, 1.0 - low - high), 1.0, _env_float("SOC_COST_LOAD_MID_MULTIPLIER", 1.00)),
        ForecastScenario("load_high", high, 1.0, _env_float("SOC_COST_LOAD_HIGH_MULTIPLIER", 1.18)),
    )


def paired_scenarios(forecast_correction: dict[str, object] | None = None) -> tuple[ForecastScenario, ...] | None:
    if not _env_bool("SOC_COST_PAIRED_SCENARIOS_ENABLED", True):
        return None
    paired = (forecast_correction or {}).get("paired_scenarios")
    if not isinstance(paired, list):
        return None
    scenarios: list[ForecastScenario] = []
    for item in paired:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        probability = _optional_float(item.get("probability"))
        pv_multiplier = _optional_float(item.get("pv_multiplier"))
        load_multiplier = _optional_float(item.get("load_multiplier"))
        if label and probability is not None and probability > 0 and pv_multiplier is not None and pv_multiplier > 0 and load_multiplier is not None and load_multiplier > 0:
            scenarios.append(ForecastScenario(label, probability, pv_multiplier, load_multiplier))
    return tuple(scenarios) if len(scenarios) >= 3 else None




def soc_cost_model_from_env(
    *,
    battery_round_trip_efficiency: float,
    monthly_day_buy_kwh_before_target: float = 0.0,
    expected_rest_of_month_day_buy_kwh: float = 0.0,
    target_date: str | None = None,
    as_of: datetime | None = None,
) -> SocCostModel:
    """Prices intentionally live in one place so the objective is easy to audit."""

    schedule = current_tariff_schedule()
    rates = rates_on(target_date, schedule) if target_date is not None else schedule[-1]
    day_rate = rates.day_tier2_yen
    sell_value_ratio = _env_float_clamped("SOC_COST_SELL_VALUE_RATIO", 0.0, min_value=0.0, max_value=1.0)
    day_buy_penalty = max(0.0, _env_float("SOC_COST_DAY_BUY_PENALTY_FACTOR", 1.0))
    export_value_mode = os.getenv("SOC_EXPORT_VALUE_MODE", "penalty").strip().lower() or "penalty"
    sell_revenue = max(0.0, _env_float("SOC_SELL_REVENUE_YEN_PER_KWH", 0.0))
    export_contract_status = os.getenv("SOC_EXPORT_CONTRACT_STATUS", "").strip().lower()
    valid_contract_statuses = {"active", "inactive", "unknown"}
    if export_contract_status not in valid_contract_statuses:
        raise RuntimeError(
            "SOC_EXPORT_CONTRACT_STATUS must be active, inactive, or unknown"
        )
    if export_contract_status == "active" and export_value_mode != "revenue":
        raise RuntimeError(
            "SOC_EXPORT_VALUE_MODE must be revenue when SOC_EXPORT_CONTRACT_STATUS is active"
        )
    if export_contract_status == "inactive" and export_value_mode not in {"penalty", "neutral"}:
        raise RuntimeError(
            "SOC_EXPORT_VALUE_MODE must be penalty or neutral when SOC_EXPORT_CONTRACT_STATUS is inactive"
        )
    if export_contract_status == "unknown" and export_value_mode != "neutral":
        raise RuntimeError(
            "SOC_EXPORT_VALUE_MODE must be neutral when SOC_EXPORT_CONTRACT_STATUS is unknown"
        )
    if export_value_mode == "revenue" and sell_revenue <= 0:
        raise RuntimeError(
            "SOC_SELL_REVENUE_YEN_PER_KWH must be positive when SOC_EXPORT_VALUE_MODE is revenue"
        )
    charge_efficiency = _env_float(
        "SOC_COST_USABLE_CHARGE_EFFICIENCY",
        _env_float("SOC_COST_CHARGE_EFFICIENCY", battery_round_trip_efficiency),
    )
    sell_loss_raw = os.getenv("SOC_COST_SELL_OPPORTUNITY_LOSS_YEN_PER_KWH", "").strip()
    sell_loss_override = (
        _env_float("SOC_COST_SELL_OPPORTUNITY_LOSS_YEN_PER_KWH", 0.0)
        if sell_loss_raw
        else _env_float("SOC_EXPORT_PENALTY_YEN_PER_KWH", day_rate)
        if export_value_mode == "penalty"
        else None
    )
    tariff_mode = os.getenv("COST_TARIFF_MODE", "night8_tiered").strip().lower() or "night8_tiered"
    if not _env_bool("SOC_TIERED_DAY_BUY_COST_ENABLED", True):
        tariff_mode = "flat"
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError("night-grid calibration as-of time must have a timezone")
    meter_available = (as_of is not None
                       and as_of.astimezone(ZoneInfo("Asia/Tokyo")).date() >= date(2026, 12, 14))
    return SocCostModel(
        day_buy_rate_yen_per_kwh=day_rate,
        night_buy_rate_yen_per_kwh=rates.night_yen,
        # Six complete billing periods: TEPCO / KP-NET night-grid import.
        # Calibrate billing energy, not battery charge or household load.
        night_grid_meter_factor=(TEPCO_NIGHT_GRID_METER_FACTOR
                                 if meter_available and target_date is not None and date.fromisoformat(target_date) >= date(2026, 12, 14)
                                 else 1.0),
        charge_efficiency=max(0.01, charge_efficiency),
        sell_value_ratio=sell_value_ratio,
        day_buy_penalty_factor=day_buy_penalty,
        sell_opportunity_loss_yen_per_kwh_override=(
            max(0.0, sell_loss_override) if sell_loss_override is not None else None
        ),
        export_value_mode=export_value_mode,
        sell_revenue_yen_per_kwh=sell_revenue,
        tariff_mode=tariff_mode,
        monthly_day_buy_kwh_before_target=max(0.0, monthly_day_buy_kwh_before_target),
        day_tier1_upper_kwh=_env_float("NIGHT8_DAY_TIER1_UPPER_KWH", DEFAULT_DAY_TIER1_UPPER_KWH),
        day_tier2_upper_kwh=_env_float("NIGHT8_DAY_TIER2_UPPER_KWH", DEFAULT_DAY_TIER2_UPPER_KWH),
        day_tier1_rate_yen_per_kwh=rates.day_tier1_yen,
        day_tier2_rate_yen_per_kwh=rates.day_tier2_yen,
        day_tier3_rate_yen_per_kwh=rates.day_tier3_yen,
        monthly_tariff_projection_enabled=_env_bool(
            "SOC_MONTHLY_TARIFF_PROJECTION_ENABLED", True
        ),
        monthly_tier_landing_enabled=_env_bool("SOC_MONTHLY_TIER_LANDING_ENABLED", False),
        expected_rest_of_month_day_buy_kwh=max(0.0, expected_rest_of_month_day_buy_kwh),
        tier1_underuse_penalty_yen_per_kwh=max(
            0.0,
            _env_float("SOC_TIER1_UNDERUSE_PENALTY_YEN_PER_KWH", 0.0),
        ),
        tier1_crossing_penalty_yen_per_kwh=max(
            0.0,
            _env_float("SOC_TIER1_CROSSING_PENALTY_YEN_PER_KWH", 0.0),
        ),
        tier2_extra_penalty_yen_per_kwh=max(
            0.0,
            _env_float("SOC_TIER2_EXTRA_PENALTY_YEN_PER_KWH", 0.0),
        ),
        tier3_extra_penalty_yen_per_kwh=max(
            0.0,
            _env_float("SOC_TIER3_EXTRA_PENALTY_YEN_PER_KWH", 0.0),
        ),
    )



@dataclass(frozen=True)
class _NightCharging:
    """夜間充電の前提。経過時間は充電開始(02:00)と旧記録(03:00)の両基準で持つ。"""

    rate_percent_per_hour: float
    soc_per_kwh: float
    first_half_shares: dict[int, float]
    elapsed_hours: float
    elapsed_hours_after_03: float


@dataclass(frozen=True)
class _DecisionPrior:
    """過去の判断結果から得た補正。payloadは記録用の原本。"""

    payload: dict[str, object] | None
    regret_yen_by_soc: dict[float | str, float] | None
    weight: float
    max_penalty_yen: float


@dataclass(frozen=True)
class _CostInputs:
    """費用最適化への入力のうち、設定・予測・過去の判断から決めた値。"""

    uncertainty: PvForecastUncertainty
    cost_model: SocCostModel
    max_target_soc_percent: float
    load_scenarios: tuple[ForecastScenario, ...] | None
    paired_scenarios: tuple[ForecastScenario, ...] | None
    weather_upside_probability: float
    peak_target_soc_percent: float | None
    peak_penalty_factor: float
    prior: _DecisionPrior


def _prepare_night_charging(
    context: EnergyModelContext, night_charge: NightChargePreparation, as_of: datetime | None,
) -> _NightCharging:
    from app.energy_plan.plan_quality import _to_optional_float

    if not night_charge.charge_rate_info:
        night_charge.charge_rate_info = estimate_forced_charge_rate_percent_per_hour(context.csv_paths)
    night_rate = _to_optional_float(night_charge.charge_rate_info.get("percent_per_hour"))
    if night_rate is None or night_rate <= 0:
        raise ValueError("night charging rate is unavailable")
    load_shares = first_half_load_shares(context.rows, target_date=context.target_date)
    elapsed, legacy_elapsed = _elapsed_charge_hours(context, as_of)
    return _NightCharging(night_rate, context.coefficients.soc_per_kwh_charge, load_shares, elapsed, legacy_elapsed)


def _elapsed_charge_hours(context: EnergyModelContext, as_of: datetime | None) -> tuple[float, float]:
    """計画時点までに過ぎた充電時間を、(充電開始から, 03:00から)で返す。"""
    if as_of is None:
        return 0.0, 0.0
    if as_of.utcoffset() is None:
        raise ValueError("night charging planning time must have a timezone")
    zone = ZoneInfo(context.config.timezone)
    target_day = date.fromisoformat(context.target_date)
    cutoff = datetime.combine(target_day, timing.FORCED_MONITOR_CUTOFF, tzinfo=zone)

    def elapsed_since(start: time) -> float:
        return max(0.0, (min(as_of, cutoff) - datetime.combine(target_day, start, tzinfo=zone)).total_seconds() / 3600)

    return elapsed_since(timing.NIGHT_CHARGE_START), elapsed_since(time(3))


def _prepare_cost_model(
    context: EnergyModelContext, night_charge: NightChargePreparation, as_of: datetime | None,
) -> SocCostModel:
    from app.energy_plan.plan_quality import _soc_cost_model_from_env, _to_optional_float

    cost_model = _soc_cost_model_from_env(
        battery_round_trip_efficiency=context.coefficients.battery_round_trip_efficiency,
        target_date=context.target_date,
        as_of=as_of,
        monthly_day_buy_kwh_before_target=(
            _to_optional_float(night_charge.monthly_day_buy_before_target.get("kwh"))
            or 0.0
        ),
        expected_rest_of_month_day_buy_kwh=(
            _to_optional_float(night_charge.expected_rest_of_month_day_buy.get("kwh"))
            or 0.0
        ),
    )
    return apply_financial_contract(cost_model, context.target_date)


def _peak_penalty_terms(correction: dict[str, object]) -> tuple[float | None, float]:
    """予測補正から、日中の目標最高SOCと未達時の重みを取り出す。"""
    from app.energy_plan.plan_quality import _to_optional_float

    peak_penalty = correction.get("peak_penalty", {})
    if not isinstance(peak_penalty, dict):
        return None, 0.0
    return (
        _to_optional_float(peak_penalty.get("target_peak_soc_percent")),
        _to_optional_float(peak_penalty.get("applied_factor")) or 0.0,
    )


def _load_decision_prior(
    context: EnergyModelContext, pv_forecast: PvForecastBundle,
    prior_loader: Callable[..., dict[str, object] | None] | None,
    target_features_builder: Callable[..., dict[str, object]] | None,
) -> _DecisionPrior:
    from app.energy_plan.plan_quality import _soc_decision_target_features, _to_optional_float

    prior_reader = prior_loader or load_soc_decision_prior_from_firestore
    target_builder = target_features_builder or _soc_decision_target_features
    prior = prior_reader(
        target_date=context.target_date,
        target_features=target_builder(
            forecast=context.forecast,
            hourly_load_forecast=pv_forecast.hourly_load_kwh,
            hourly_pv_forecast=pv_forecast.hourly_pv_kwh,
            final_pv_forecast_source=pv_forecast.source,
        ),
    )
    if not isinstance(prior, dict):
        return _DecisionPrior(prior, None, 0.0, 0.0)
    regret_curve: dict[float | str, float] | None = None
    raw_curve = prior.get("regret_yen_by_soc")
    if prior.get("applied") and isinstance(raw_curve, dict):
        regret_curve = {
            key: float(value)
            for key, value in raw_curve.items()
            if isinstance(key, (str, int, float)) and isinstance(value, (int, float)) and not isinstance(value, bool)
        }
    return _DecisionPrior(
        payload=prior,
        regret_yen_by_soc=regret_curve,
        weight=_to_optional_float(prior.get("weight")) or 0.0,
        max_penalty_yen=_to_optional_float(prior.get("max_penalty_yen")) or 0.0,
    )


def _prepare_cost_inputs(
    context: EnergyModelContext, night_charge: NightChargePreparation, pv_forecast: PvForecastBundle,
    constraints: SocConstraintSet, *,
    prior_loader: Callable[..., dict[str, object] | None] | None,
    target_features_builder: Callable[..., dict[str, object]] | None,
    as_of: datetime | None,
) -> _CostInputs:
    uncertainty = apply_uncertainty_floor(pv_forecast.uncertainty)
    cost_model = _prepare_cost_model(context, night_charge, as_of)
    cost_max_soc = cost_max_target_soc(
        respect_morning_headroom=context.config.cost_respect_morning_headroom_cap,
        apply_pv_headroom_caps=constraints.apply_pv_headroom_caps,
        morning_headroom=constraints.morning_headroom,
        daytime_net_surplus=constraints.daytime_net_surplus,
        historical_soc_gain=constraints.historical_soc_gain,
    )
    load_scenario_values = load_scenarios(pv_forecast.correction)
    paired_scenario_values = paired_scenarios(pv_forecast.correction)
    weather_upside_probability_value = weather_upside_probability(context.forecast)
    peak_target_soc, peak_penalty_factor = _peak_penalty_terms(pv_forecast.correction)
    prior = _load_decision_prior(context, pv_forecast, prior_loader, target_features_builder)
    if cost_model.financial_objective != "legacy":
        # Monetary objective only: avoid adding heuristic penalties to cash costs.
        peak_penalty_factor = 0.0
        prior = replace(
            prior, weight=0.0, max_penalty_yen=0.0,
            payload={**(prior.payload or {}), "applied": False, "reason": "disabled_net_cost_objective"},
        )
    return _CostInputs(
        uncertainty=uncertainty,
        cost_model=cost_model,
        max_target_soc_percent=cost_max_soc,
        load_scenarios=load_scenario_values,
        paired_scenarios=paired_scenario_values,
        weather_upside_probability=weather_upside_probability_value,
        peak_target_soc_percent=peak_target_soc,
        peak_penalty_factor=peak_penalty_factor,
        prior=prior,
    )


def _cost_optimization_request(
    context: EnergyModelContext, night_charge: NightChargePreparation, pv_forecast: PvForecastBundle,
    inputs: _CostInputs, charging: _NightCharging,
) -> SocOptimizationRequest:
    config = context.config
    return SocOptimizationRequest(
        capacity_kwh=night_charge.result.effective_capacity_kwh,
        soc_now_percent=context.latest_soc_percent,
        reserve_soc_percent=night_charge.inputs.reserve_soc_percent,
        hourly_load_kwh=pv_forecast.hourly_load_kwh,
        hourly_pv_kwh=pv_forecast.hourly_pv_kwh,
        uncertainty=inputs.uncertainty,
        cost_model=inputs.cost_model,
        soc_step_percent=config.cost_soc_step_percent,
        max_target_soc_percent=inputs.max_target_soc_percent,
        sigma_buckets=sigma_buckets(),
        min_pv_multiplier=config.cost_min_pv_multiplier,
        max_pv_multiplier=config.cost_max_pv_multiplier,
        load_scenarios=inputs.load_scenarios,
        joint_scenarios=inputs.paired_scenarios,
        weather_upside_probability=inputs.weather_upside_probability,
        weather_upside_z=config.cost_weather_upside_z,
        peak_soc_target_percent=inputs.peak_target_soc_percent,
        peak_soc_unmet_penalty_yen_per_kwh=(
            inputs.cost_model.day_buy_rate_yen_per_kwh * max(0.0, inputs.peak_penalty_factor)
        ),
        expected_overnight_discharge_kwh=night_charge.expected_overnight_discharge_kwh,
        decision_prior_regret_yen_by_soc=inputs.prior.regret_yen_by_soc,
        decision_prior_weight=inputs.prior.weight,
        decision_prior_max_penalty_yen=inputs.prior.max_penalty_yen,
        hourly_pv_max_kwh=pv_forecast.hourly_pv_max_kwh,
        battery_response=context.battery_response,
        night_charge_rate_percent_per_hour=charging.rate_percent_per_hour,
        night_grid_limit_kw=NIGHT_GRID_LIMIT_KW,
        night_charge_soc_per_kwh=charging.soc_per_kwh,
        night_charge_start_offset_hours=charging.elapsed_hours,
        first_half_shares=charging.first_half_shares,
    )


def _cost_risk_payload(config: EnergyModelConfig, inputs: _CostInputs, optimized: Any) -> dict[str, object]:
    """売買のリスクと、費用計算に使った料金条件の記録。"""
    cost_model = inputs.cost_model
    return {
        "expected_day_buy_kwh": optimized.expected_day_buy_kwh_risk,
        "expected_sell_kwh": optimized.expected_sell_kwh_risk,
        "worst_case_day_buy_kwh": optimized.worst_case_day_buy_kwh,
        "worst_case_sell_kwh": optimized.worst_case_sell_kwh,
        "buy_risk": optimized.buy_risk,
        "sell_risk": optimized.sell_risk,
        "peak_unmet_penalty_factor": inputs.peak_penalty_factor,
        "export_value_mode": cost_model.export_value_mode,
        **({"night_grid_meter_factor": cost_model.night_grid_meter_factor}
           if cost_model.night_grid_meter_factor != 1.0 else {}),
        "sell_revenue_yen_per_kwh": cost_model.sell_revenue_yen_per_kwh,
        "sell_opportunity_loss_yen_per_kwh": cost_model.sell_opportunity_loss_yen_per_kwh,
        "tariff_mode": cost_model.tariff_mode,
        "monthly_day_buy_kwh_before_target": cost_model.monthly_day_buy_kwh_before_target,
        "expected_rest_of_month_day_buy_kwh": cost_model.expected_rest_of_month_day_buy_kwh,
        "monthly_tariff_projection_enabled": cost_model.monthly_tariff_projection_enabled,
        "monthly_tier_landing_enabled": cost_model.monthly_tier_landing_enabled,
        "monthly_tier_landing_penalty_yen": optimized.expected_monthly_tier_landing_penalty_yen,
        "projected_monthly_day_buy_kwh": round(
            cost_model.monthly_day_buy_kwh_before_target
            + cost_model.expected_rest_of_month_day_buy_kwh
            + optimized.expected_day_buy_kwh,
            4,
        ),
        "monthly_tier_landing_penalties": {
            "tier1_underuse_yen_per_kwh": cost_model.tier1_underuse_penalty_yen_per_kwh,
            "tier1_crossing_yen_per_kwh": cost_model.tier1_crossing_penalty_yen_per_kwh,
            "tier2_extra_yen_per_kwh": cost_model.tier2_extra_penalty_yen_per_kwh,
            "tier3_extra_yen_per_kwh": cost_model.tier3_extra_penalty_yen_per_kwh,
        },
        "day_buy_tiers": {
            "tier1_upper_kwh": cost_model.day_tier1_upper_kwh,
            "tier2_upper_kwh": cost_model.day_tier2_upper_kwh,
            "tier1_rate_yen_per_kwh": cost_model.day_tier1_rate_yen_per_kwh,
            "tier2_rate_yen_per_kwh": cost_model.day_tier2_rate_yen_per_kwh,
            "tier3_rate_yen_per_kwh": cost_model.day_tier3_rate_yen_per_kwh,
        },
        "scenario_count": len(optimized.forecast_scenarios),
        "scenario_method": (
            "smoothed_paired_pv_load_residuals"
            if inputs.paired_scenarios
            else "pv_sigma_x_load_scenarios_with_weather_upside"
        ),
        "weather_upside_probability": inputs.weather_upside_probability,
        "weather_upside_z": config.cost_weather_upside_z,
    }


def _optimized_result_payload(cost_model: SocCostModel, optimized: Any) -> dict[str, object]:
    """最適化結果の記録。計量補正がない日は、補正の項目を出さない。"""
    payload = to_plain_dict(optimized)
    if cost_model.night_grid_meter_factor != 1.0:
        payload["calibrated_night_grid_charge_kwh"] = cost_model.calibrated_night_grid_kwh(
            optimized.required_night_charge_kwh
        )
        return payload
    saved_model = payload.get("cost_model")
    if isinstance(saved_model, dict):
        saved_model.pop("night_grid_meter_factor", None)
    return payload


def _cost_optimization_payload(
    context: EnergyModelContext, night_charge: NightChargePreparation, pv_forecast: PvForecastBundle,
    constraints: SocConstraintSet, legacy: LegacyOptimizationDecision,
    inputs: _CostInputs, charging: _NightCharging, optimized: Any,
) -> dict[str, object]:
    """採用した目標SOCの根拠を、保存する計画の形に組み立てる。"""
    cost_model = inputs.cost_model
    return {
        **_optimized_result_payload(cost_model, optimized),
        "objective": cost_model.financial_objective if cost_model.financial_objective != "legacy" else "minimize_night_charge_cost_plus_expected_day_buy_cost_plus_expected_sell_opportunity_loss",
        "terminal_energy_valuation": {
            "basis": "deliverable_ac_inventory_at_night_purchase_rate" if context.battery_response is not None else "carried_inventory_at_night_purchase_rate",
            "overnight_discharge_assumed": False,
            "rate_yen_per_kwh": cost_model.terminal_energy_value_yen_per_kwh,
            "expected_credit_yen": optimized.expected_terminal_energy_credit_yen,
        },
        "morning_pv_headroom_guard": constraints.morning_headroom,
        "daytime_net_surplus_headroom_guard": constraints.daytime_net_surplus,
        "historical_daytime_soc_gain_guard": constraints.historical_soc_gain,
        "respect_morning_headroom_guard": bool(
            context.config.cost_respect_morning_headroom_cap and constraints.apply_pv_headroom_caps
        ),
        "pv_headroom_cap_policy": {
            "apply_caps": constraints.apply_pv_headroom_caps,
            "reason": (
                "existing_forecast_selected"
                if constraints.apply_pv_headroom_caps
                else "physical_pv_selected"
            ),
            "selected_method": pv_forecast.selected_method,
        },
        "max_target_soc_percent_after_guards": inputs.max_target_soc_percent,
        "night_grid_capacity": {"grid_limit_kw_assuming_unity_power_factor": NIGHT_GRID_LIMIT_KW,
                                "forecast_basis": "hourly_forecast_with_optional_historical_half_hour_load_shape",
                                "elapsed_hours_after_03": charging.elapsed_hours_after_03,
                                "pv_opportunity_cost": "existing_export_value_contract",
                                "initial_soc_source": "existing_planner_input_not_realtime_api"},
        "forecast_correction": pv_forecast.correction.get("rationale", {}),
        "pv_physical_forecast": pv_forecast.physical_diagnostics,
        "hourly_weather_pv_shape": pv_forecast.hourly_weather_shape,
        "soc_decision_feedback_prior": inputs.prior.payload,
        "monthly_day_buy_before_target": night_charge.monthly_day_buy_before_target,
        "expected_rest_of_month_day_buy": night_charge.expected_rest_of_month_day_buy,
        "soc_cost_risk": _cost_risk_payload(context.config, inputs, optimized),
        "hourly_load_forecast_kwh": {
            str(k): round(v, 4)
            for k, v in sorted(pv_forecast.hourly_load_kwh.items())
        },
        "hourly_pv_forecast_kwh": {
            str(k): round(v, 4)
            for k, v in sorted(pv_forecast.hourly_pv_kwh.items())
        },
        **({"hourly_pv_max_kwh": {str(k): v for k, v in sorted(pv_forecast.hourly_pv_max_kwh.items())}}
           if pv_forecast.hourly_pv_max_kwh is not None else {}),
        "legacy_peak_objective": legacy.payload,
    }


def _keep_base_targets(result_payload: dict[str, Any]) -> None:
    """最適化で上書きする前の目標SOCと充電量を、比較用に残す。"""
    result_payload["target_soc_7_percent_base"] = result_payload.get("target_soc_7_percent")
    result_payload["required_night_charge_kwh_base"] = result_payload.get("required_night_charge_kwh")


def _apply_cost_result(result_payload: dict[str, Any], optimized: Any, effective_capacity_kwh: float) -> None:
    _keep_base_targets(result_payload)
    result_payload.update(
        {
            "target_soc_7_percent": optimized.target_soc_7_percent,
            "expected_morning_soc_percent": 100.0 * optimized.target_energy_kwh / effective_capacity_kwh,
            "required_night_charge_kwh": optimized.required_night_charge_kwh,
            "target_soc_7_percent_cost_optimized": optimized.target_soc_7_percent,
            "required_night_charge_kwh_cost_optimized": optimized.required_night_charge_kwh,
            "soc_expected_total_cost_yen": optimized.total_expected_cost_yen,
            "soc_expected_day_buy_kwh": optimized.expected_day_buy_kwh,
            "soc_expected_sell_kwh": optimized.expected_sell_kwh,
            "soc_expected_peak_unmet_kwh": optimized.expected_peak_unmet_kwh,
            "soc_expected_peak_unmet_cost_yen": optimized.expected_peak_unmet_cost_yen,
        }
    )


def _apply_night_capacity(
    context: EnergyModelContext, night_charge: NightChargePreparation, pv_forecast: PvForecastBundle,
    legacy: LegacyOptimizationDecision, charging: _NightCharging,
    result_payload: dict[str, Any], optimization_payload: dict[str, object] | None,
) -> None:
    """費用最適化を使わない計画に、夜間の受電上限で届く朝のSOCを反映する。"""
    # Preserve the device stop target even when its forecast is unreachable.
    overnight_soc = (max(0.0, night_charge.expected_overnight_discharge_kwh)
                     * (context.battery_response.discharge_coefficient(23)
                        if context.battery_response is not None
                        else 100.0 / night_charge.result.effective_capacity_kwh))
    initial = max(0.0, min(100.0, context.latest_soc_percent) - overnight_soc)
    schedule = simulate_night_charge_capacity(
        initial_soc_percent=initial, target_soc_percent=float(result_payload["target_soc_7_percent"]),
        rate_percent_per_hour=charging.rate_percent_per_hour, charge_soc_per_kwh=charging.soc_per_kwh,
        hourly_load_kwh=pv_forecast.hourly_load_kwh, hourly_pv_kwh=pv_forecast.hourly_pv_kwh,
        battery_response=context.battery_response,
        start_offset_hours=charging.elapsed_hours,
        first_half_shares=charging.first_half_shares,
    )
    result_payload["expected_morning_soc_percent"] = schedule.end_soc_percent
    result_payload["required_night_charge_kwh"] = schedule.charge_kwh
    if optimization_payload is not None:
        optimization_payload["night_grid_capacity"] = {
            "grid_limit_kw_assuming_unity_power_factor": NIGHT_GRID_LIMIT_KW,
            "forecast_basis": "hourly_forecast_with_optional_historical_half_hour_load_shape",
            "elapsed_hours_after_03": charging.elapsed_hours_after_03,
            "initial_soc_source": "existing_planner_input_not_realtime_api",
            "target_soc_before_capacity_limit": legacy.result.target_soc_7_percent if legacy.result else None,
            "expected_morning_soc_percent": schedule.end_soc_percent,
        }


def run_current_optimizer(
    context: EnergyModelContext,
    night_charge: NightChargePreparation,
    pv_forecast: PvForecastBundle,
    constraints: SocConstraintSet,
    legacy: LegacyOptimizationDecision,
    *,
    optimize_request: Callable[[SocOptimizationRequest], Any] = optimize_soc_request,
    prior_loader: Callable[..., dict[str, object] | None] | None = None,
    target_features_builder: Callable[..., dict[str, object]] | None = None,
    as_of: datetime | None = None,
) -> OptimizationDecision:
    charging = _prepare_night_charging(context, night_charge, as_of)
    result_payload = dict(night_charge.result_payload)
    optimization_payload: dict[str, object] | None = None
    cost_payload: dict[str, object] | None = None
    if context.config.cost_optimization_enabled:
        inputs = _prepare_cost_inputs(
            context, night_charge, pv_forecast, constraints,
            prior_loader=prior_loader, target_features_builder=target_features_builder, as_of=as_of,
        )
        optimized = optimize_request(_cost_optimization_request(context, night_charge, pv_forecast, inputs, charging))
        if optimized is not None:
            cost_payload = _cost_optimization_payload(
                context, night_charge, pv_forecast, constraints, legacy, inputs, charging, optimized,
            )
            _apply_cost_result(result_payload, optimized, night_charge.result.effective_capacity_kwh)
            optimization_payload = cost_payload

    if optimization_payload is None and legacy.payload is not None and legacy.result is not None:
        _keep_base_targets(result_payload)
        result_payload["target_soc_7_percent"] = legacy.result.target_soc_7_percent
        result_payload["required_night_charge_kwh"] = legacy.result.required_night_charge_kwh
        optimization_payload = legacy.payload
    if cost_payload is None:
        _apply_night_capacity(
            context, night_charge, pv_forecast, legacy, charging, result_payload, optimization_payload,
        )
    return OptimizationDecision(
        result_payload=result_payload,
        optimization_payload=optimization_payload,
        cost_optimization_payload=cost_payload,
    )



def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _cap_or_unbounded(value: object) -> float:
    parsed = _optional_float(value)
    return max(0.0, min(100.0, parsed)) if parsed is not None else 100.0
