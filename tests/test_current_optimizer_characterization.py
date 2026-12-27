"""run_current_optimizerの計画と記録根拠を、関数分割の前後で固定する。

期待値は分割前のコードから採取した。項目名・並び・文字列・真偽値は要約値で、
小数は重み付き合計で照合し、Python版による最終桁の差だけを許す。
最適化の計算式や記録項目を意図して変えたときは、差の内容を確認したうえで
summarize(observe(...))の値へ更新する。
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.configuration.electricity_tariff import TARIFF_SCHEDULE_ENV
from app.energy_plan import financial_contract, optimization
from app.energy_plan.battery_response import BatterySocResponse
from app.energy_plan.energy_model import EnergyModelCoefficients
from app.energy_plan.soc_constraints import SocConstraintSet
from app.energy_plan.soc_cost import PvForecastUncertainty, optimize_soc_request
from app.energy_plan.workflow import EnergyModelConfig, EnergyModelContext, NightChargePreparation, PvForecastBundle

# 本番の単価・契約の更新で期待値が動かないよう、この試験だけの固定値を使う。
TARIFF = [
    {"effective_from": "2026-01-01", "day_tier1_yen": 31.0, "day_tier2_yen": 38.5, "day_tier3_yen": 42.5, "night_yen": 24.25},
    {"effective_from": "2026-12-01", "day_tier1_yen": 32.5, "day_tier2_yen": 39.75, "day_tier3_yen": 43.0, "night_yen": 25.5},
]
CONTRACT = {"export_start_date": "2026-09-01", "export_start_month": "2026-09",
            "export_years_1_to_4_yen_per_kwh": 24.0, "export_years_5_to_10_yen_per_kwh": 8.3}
SEASONS = {
    # 名前: (対象日, 日中の発電量合計の目安, 1時間当たりの基本消費量)
    "summer": ("2026-07-20", 24.0, 0.55),
    "autumn": ("2026-10-15", 15.0, 0.40),
    "winter": ("2026-12-20", 8.0, 0.95),
    "spring": ("2027-04-05", 20.0, 0.45),
    "later_rate": ("2031-02-10", 9.0, 0.90),
}
NO_CAP = {"applied": False, "cap_target_soc_percent": None, "reason": "not_applied"}
PRIOR = {"applied": True, "regret_yen_by_soc": {"40": 0.0, "60": 12.5, "80": 30, "bad": None, "flag": True},
         "weight": 0.4, "max_penalty_yen": 25.0, "reason": "recent_feedback"}
PAIRED = [{"label": f"p{i}", "probability": p, "pv_multiplier": pv, "load_multiplier": load}
          for i, (p, pv, load) in enumerate([(0.3, 0.6, 1.1), (0.5, 1.0, 1.0), (0.2, 1.3, 0.9)])]
RESPONSE = BatterySocResponse(8.5, 11.5, 0.02, {3: 8.2, 12: 8.8}, {18: 12.0, 23: 11.8})


@dataclass(frozen=True)
class Case:
    season: str = "summer"
    soc: float = 30.0
    env: dict[str, str] = field(default_factory=dict)
    as_of: str | None = "02:00"
    correction: dict[str, Any] = field(default_factory=dict)
    prior: Any = None
    morning: dict[str, Any] = field(default_factory=lambda: dict(NO_CAP))
    surplus: dict[str, Any] = field(default_factory=lambda: dict(NO_CAP))
    gain: dict[str, Any] = field(default_factory=lambda: dict(NO_CAP))
    apply_caps: bool = True
    respect_morning: bool = True
    cost_enabled: bool = True
    optimizer_returns_none: bool = False
    legacy: bool = True
    response: BatterySocResponse | None = None
    pv_max: bool = False
    half_hour_rows: bool = False
    month_buy: Any = 110.0
    rest_buy: Any = 0.0
    overnight: float = 0.0
    reserve: float = 0.0
    weather: str = "sunny"
    rate: Any = 30.0
    std: float = 0.2


LEGACY_ENV = {"SOC_EXPORT_CONTRACT_STATUS": "inactive", "SOC_EXPORT_VALUE_MODE": "penalty"}
CASES: dict[str, Case] = {
    "summer_neutral": Case(),
    "summer_empty_battery": Case(soc=0.0),
    "summer_full_battery": Case(soc=100.0),
    "summer_penalty": Case(env=LEGACY_ENV),
    "summer_active_revenue": Case(env={"SOC_EXPORT_CONTRACT_STATUS": "active", "SOC_EXPORT_VALUE_MODE": "revenue",
                                       "SOC_SELL_REVENUE_YEN_PER_KWH": "15"}),
    "legacy_prior_and_peak": Case(prior=PRIOR, correction={"peak_penalty": {
        "target_peak_soc_percent": 95, "applied_factor": 0.5}, "rationale": {"note": "補正あり"}}),
    "legacy_prior_not_applied": Case(prior={**PRIOR, "applied": False}),
    "legacy_prior_wrong_shape": Case(prior={**PRIOR, "regret_yen_by_soc": [1, 2]}, correction={"peak_penalty": "不正"}),
    "legacy_tier_landing": Case(env={"SOC_MONTHLY_TIER_LANDING_ENABLED": "true", "SOC_TIER1_CROSSING_PENALTY_YEN_PER_KWH": "3",
                                     "SOC_TIER2_EXTRA_PENALTY_YEN_PER_KWH": "2"}, month_buy=85.0, rest_buy=40.0),
    "legacy_flat_tariff": Case(env={"SOC_TIERED_DAY_BUY_COST_ENABLED": "false"}),
    "autumn_contract": Case("autumn"),
    "autumn_contract_ignores_prior": Case("autumn", prior=PRIOR, correction={"peak_penalty": {
        "target_peak_soc_percent": 95, "applied_factor": 0.5}}),
    "autumn_paired": Case("autumn", correction={"paired_scenarios": PAIRED}),
    "autumn_load_scenarios": Case("autumn", correction={"load_scenarios": [
        {"label": "少", "probability": 0.4, "multiplier": 0.8}, {"label": "多", "probability": 0.6, "multiplier": 1.2}, "不正"]}),
    "autumn_rain": Case("autumn", weather="rain", std=0.5),
    "autumn_sigma_upside": Case("autumn", env={"SOC_COST_UPSIDE_SCENARIO_ENABLED": "true"}),
    "winter_tier1": Case("winter", soc=12.5, month_buy=None),
    "winter_tier3": Case("winter", soc=55.0, month_buy="231.5", rest_buy=80.0),
    "winter_battery_response": Case("winter", response=RESPONSE, overnight=0.6, half_hour_rows=True),
    "winter_late_start": Case("winter", as_of="05:20", half_hour_rows=True),
    "winter_after_cutoff": Case("winter", as_of="08:00"),
    "winter_previous_evening": Case("winter", as_of="-1 21:00"),
    "winter_reserve": Case("winter", reserve=20.0, overnight=1.2),
    "spring_pv_max": Case("spring", pv_max=True, response=RESPONSE),
    "spring_morning_cap": Case("spring", morning={"applied": True, "cap_target_soc_percent": 35.0}),
    "spring_zero_cap": Case("spring", surplus={"applied": True, "cap_target_soc_percent": 0.0}),
    "spring_gain_cap": Case("spring", gain={"applied": True, "cap_target_soc_percent": 50.0}, respect_morning=False,
                            morning={"applied": True, "cap_target_soc_percent": 10.0}),
    "spring_caps_not_used": Case("spring", surplus={"applied": True, "cap_target_soc_percent": 5.0}, apply_caps=False),
    "later_export_rate": Case("later_rate"),
    "no_planning_time": Case(as_of=None),
    "charge_rate_estimated": Case("winter", rate="missing"),
    "cost_disabled": Case("winter", cost_enabled=False),
    "cost_disabled_response": Case("winter", cost_enabled=False, response=RESPONSE, overnight=0.7, half_hour_rows=True, as_of="03:30"),
    "cost_disabled_without_legacy": Case("autumn", cost_enabled=False, legacy=False),
    "optimizer_none_uses_legacy": Case("summer", optimizer_returns_none=True, overnight=0.5),
    "optimizer_none_without_legacy": Case("winter", optimizer_returns_none=True, legacy=False, soc=100.0),
    "error_naive_time": Case(as_of="naive"),
    "error_zero_rate": Case(rate=0),
    "error_contract_status": Case(env={"SOC_EXPORT_CONTRACT_STATUS": ""}),
    "error_revenue_missing": Case(env={"SOC_EXPORT_CONTRACT_STATUS": "active", "SOC_EXPORT_VALUE_MODE": "revenue"}),
}


def _planning_time(case: Case, target_date: str) -> datetime | None:
    if case.as_of is None:
        return None
    if case.as_of == "naive":
        return datetime.fromisoformat(f"{target_date}T02:00:00")
    clock = case.as_of.removeprefix("-1 ")
    value = datetime.fromisoformat(f"{target_date}T{clock}:00+09:00")
    return value - timedelta(days=1) if case.as_of.startswith("-1 ") else value


def _inputs(case: Case) -> tuple[EnergyModelContext, NightChargePreparation, PvForecastBundle, SocConstraintSet,
                                 optimization.LegacyOptimizationDecision]:
    target_date, pv_total, base_load = SEASONS[case.season]
    load = {hour: round(base_load * (1.8 if 17 <= hour <= 21 else 1.0) + 0.01 * hour, 4) for hour in range(24)}
    weights = {hour: max(0.0, 1.0 - ((hour - 12) / 6.0) ** 2) for hour in range(24)}
    pv = {hour: round(pv_total * weight / sum(weights.values()), 4) for hour, weight in weights.items()}
    rows: list[dict[str, Any]] = []
    if case.half_hour_rows:
        rows = [{"dt": datetime(2026, 7, day, hour, minute), "load": 0.2 + 0.01 * hour + (0.15 if minute else 0.0)}
                for day in (1, 2) for hour in range(24) for minute in (0, 30)]
    config = EnergyModelConfig(
        artifacts_dir=Path("artifacts"), latitude=35.0, longitude=139.0, timezone="Asia/Tokyo",
        consumption_min_training_days=1, consumption_fallback_window_days=7, reserve_soc_percent=case.reserve,
        cycle_count=0.0, battery_temp_c=None, pv_midday_load_fraction=0.46, daytime_soc_step_percent=5.0,
        daytime_target_peak_soc_percent=99.0, daytime_buy_tolerance_kwh=0.05, daytime_sell_tolerance_kwh=0.1,
        cost_optimization_enabled=case.cost_enabled, cost_respect_morning_headroom_cap=case.respect_morning,
        cost_soc_step_percent=5.0, cost_weather_upside_z=3.5, cost_min_pv_multiplier=0.0, cost_max_pv_multiplier=3.0)
    coefficients = EnergyModelCoefficients(
        soc_per_kwh_charge=9.5, soc_per_kwh_discharge=10.5, soc_drift_per_slot=0.0, battery_round_trip_efficiency=0.9,
        battery_usable_capacity_kwh=10.0, pv_self_consumption_ratio=0.7, pv_direct_use_ratio=0.5, pv_to_battery_ratio=0.2,
        pv_kwh_per_sunhour=2.0, pv_temp_coeff_per_deg=-0.01, battery_temp_coeff_per_deg=-0.01,
        battery_cycle_capacity_fade_per_cycle=0.001)
    context = EnergyModelContext(
        config=config, csv_paths=[], rows=rows, coefficients=coefficients, historical_profile={},
        forecast={"weather_class": case.weather, "temp_c": 18.0, "shortwave_radiation_sum_mj_m2": "14.2"},
        target_date=target_date, latest_soc_percent=case.soc, occupancy_events=[], battery_response=case.response)
    night_charge = NightChargePreparation(
        pv_array_forecast=None, inputs=SimpleNamespace(reserve_soc_percent=case.reserve),  # type: ignore[arg-type]
        result=SimpleNamespace(effective_capacity_kwh=9.8),  # type: ignore[arg-type]
        result_payload={"target_soc_7_percent": 45.0, "required_night_charge_kwh": 2.1, "effective_capacity_kwh": 9.8},
        monthly_day_buy_before_target={"kwh": case.month_buy, "source": "試験"},
        expected_rest_of_month_day_buy={"kwh": case.rest_buy, "source": "試験"},
        expected_overnight_discharge_kwh=case.overnight,
        charge_rate_info={} if case.rate == "missing" else {"percent_per_hour": case.rate})
    pv_forecast = PvForecastBundle(
        array_forecast=None, hourly_load_kwh=load, hourly_pv_kwh=pv, hourly_weather_shape={"source": "形状"},
        physical_diagnostics={"status": "診断"}, correction=copy.deepcopy(case.correction), selected_method="existing",
        source="test", uncertainty=PvForecastUncertainty(1.0, case.std, case.std ** 2, 12, "test"), sunset_hour=18,
        hourly_pv_max_kwh={hour: value * 1.4 for hour, value in pv.items()} if case.pv_max else None)
    constraints = SocConstraintSet(
        reserve_soc_percent=case.reserve, max_target_soc_percent=100.0, apply_pv_headroom_caps=case.apply_caps,
        active_constraints=[], morning_headroom=case.morning, daytime_net_surplus=case.surplus, historical_soc_gain=case.gain)
    legacy = optimization.LegacyOptimizationDecision(None, None)
    if case.legacy:
        legacy = optimization.run_legacy_optimizer(
            capacity_kwh=9.8, soc_now_percent=case.soc, reserve_soc_percent=case.reserve, battery_round_trip_efficiency=0.9,
            hourly_load_kwh=load, hourly_pv_kwh=pv, sunset_hour=18, soc_step_percent=5.0, target_peak_soc_percent=99.0,
            buy_tolerance_kwh=0.05, sell_tolerance_kwh=0.1, max_target_soc_percent=100.0, morning_headroom=case.morning,
            daytime_net_surplus=case.surplus, historical_soc_gain=case.gain, hourly_weather_shape={}, physical_diagnostics={})
        assert legacy.payload is not None
    return context, night_charge, pv_forecast, constraints, legacy


def plain(value: Any) -> Any:
    """並び順を保ち、キーの型も区別できるJSON向けの形にする。"""
    if is_dataclass(value) and not isinstance(value, type):
        return plain(asdict(value))
    if isinstance(value, SimpleNamespace):
        return plain(vars(value))
    if isinstance(value, dict):
        return [[repr(key), plain(item)] for key, item in value.items()]
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value if value is None or isinstance(value, (bool, int, float, str)) else repr(value)


def observe(name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """計画・根拠に加え、最適化への依頼内容と入力側の書換えも採取する。"""
    case = CASES[name]
    for key in list(os.environ):
        if key.startswith(("SOC_", "COST_", "NIGHT8_", "ADJUST03_", "DAYTIME_")):
            monkeypatch.delenv(key)
    for key, value in {"SOC_EXPORT_CONTRACT_STATUS": "unknown", "SOC_EXPORT_VALUE_MODE": "neutral", **case.env}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(TARIFF_SCHEDULE_ENV, json.dumps(TARIFF))
    monkeypatch.setattr(optimization, "TEPCO_NIGHT_GRID_METER_FACTOR", 1.04)
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(CONTRACT), encoding="utf-8")
    monkeypatch.setattr(financial_contract, "CONTRACT_PATH", contract)
    context, night_charge, pv_forecast, constraints, legacy = _inputs(case)
    calls: list[Any] = []

    def prior_loader(**kwargs: Any) -> Any:
        calls.append(["prior", plain(kwargs)])
        return copy.deepcopy(case.prior)

    def optimize(request: Any) -> Any:
        calls.append(["request", plain(request)])
        return None if case.optimizer_returns_none else optimize_soc_request(request)

    try:
        decision = optimization.run_current_optimizer(
            context, night_charge, pv_forecast, constraints, legacy, optimize_request=optimize, prior_loader=prior_loader,
            as_of=_planning_time(case, context.target_date))
        outcome: list[Any] = [
            "ok", plain(decision), decision.optimization_payload is decision.cost_optimization_payload,
            decision.optimization_payload is legacy.payload, decision.result_payload is night_charge.result_payload]
    except Exception as error:
        outcome = ["error", type(error).__name__, str(error)]
    return {"outcome": outcome, "calls": calls,
            "inputs_after": plain([night_charge, pv_forecast, constraints, legacy.payload, legacy.result])}


def summarize(observed: dict[str, Any]) -> tuple[str, float]:
    """(小数以外の全記録の要約値, 小数の重み付き合計)。"""
    floats: list[float] = []

    def strip(value: Any) -> Any:
        if isinstance(value, float):
            floats.append((len(floats) % 97 + 1) * value)
            return "小数"
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items()}
        return [strip(item) for item in value] if isinstance(value, list) else value

    shape = json.dumps(strip(observed), ensure_ascii=False).encode()
    return hashlib.sha256(shape).hexdigest()[:16], math.fsum(floats)


EXPECTED: dict[str, tuple[str, float]] = {
    "summer_neutral": ("40ad62bc535bdb1e", 601699.1837486582),
    "summer_empty_battery": ("1bb23a0bdd71ea24", 584798.1174352593),
    "summer_full_battery": ("8c1068f72ae83c6a", 743118.9954592566),
    "summer_penalty": ("687ca7cf831f3257", 1611212.3565247424),
    "summer_active_revenue": ("6a804dc989f50820", 189198.68766962577),
    "legacy_prior_and_peak": ("d742a9571d270a5e", 642297.5626326967),
    "legacy_prior_not_applied": ("dbed244809319124", 609086.569909774),
    "legacy_prior_wrong_shape": ("9026015dc5e8cae0", 610996.3227171752),
    "legacy_tier_landing": ("8e80fb53d71d5612", 609217.2311809141),
    "legacy_flat_tariff": ("159b2226f7345bc1", 601699.1837486582),
    "autumn_contract": ("848625ae7851b6f9", 480448.2664207761),
    "autumn_contract_ignores_prior": ("9a5561a9af6ce7aa", 512175.0409937081),
    "autumn_paired": ("b926c3c1ff0cf8d7", 380945.7391471359),
    "autumn_load_scenarios": ("b9911381d94238ec", 448549.1374270519),
    "autumn_rain": ("22e52bf14bd88eb7", -188024.41084060178),
    "autumn_sigma_upside": ("658e19bd77f475e8", 540780.5853845761),
    "winter_tier1": ("4fe6be554c34af94", 1084075.3519401809),
    "winter_tier3": ("7456c744720ec343", 1195493.1518711585),
    "winter_battery_response": ("5edc3c540e4f21c5", 1291764.9068776602),
    "winter_late_start": ("340721a0d378ba47", 1290445.3008711669),
    "winter_after_cutoff": ("97ab63ebbc903981", 1493287.1811571883),
    "winter_previous_evening": ("2c974576aafe0bd9", 1168368.616274339),
    "winter_reserve": ("37b69f9d21e1f027", 1202771.3376492045),
    "spring_pv_max": ("368794e9ab6fe698", 382899.01924577804),
    "spring_morning_cap": ("ee3e2e9377bff2f8", 351289.9578156784),
    "spring_zero_cap": ("079dcb2bac2b7cab", 492127.5752440383),
    "spring_gain_cap": ("8d8955c0092df2ee", 319669.9998407626),
    "spring_caps_not_used": ("855fd567fe648ac3", 312516.5988463714),
    "later_export_rate": ("3357d7464e33744d", 1043650.6112246752),
    "no_planning_time": ("40ad62bc535bdb1e", 601699.1837486582),
    "charge_rate_estimated": ("18f025aa49e20f29", 1172483.5633818218),
    "cost_disabled": ("76728b317733b504", 75496.65189516649),
    "cost_disabled_response": ("76728b317733b504", 75595.65829552895),
    "cost_disabled_without_legacy": ("87ba3698d69bdfba", 10033.002894736843),
    "optimizer_none_uses_legacy": ("acd6c10bbb57885a", 108504.76670408163),
    "optimizer_none_without_legacy": ("a9c89517eb971c64", 75264.5962),
    "error_naive_time": ("71bdf29d93b2d73c", 41286.6497755102),
    "error_zero_rate": ("e21d52d3a8b49e6b", 40400.44202040816),
    "error_contract_status": ("a6ecce1ce431865e", 41286.6497755102),
    "error_revenue_missing": ("d338ad29025cc62e", 41286.6497755102),
}


@pytest.mark.parametrize("name", CASES)
def test_plan_and_recorded_rationale_are_unchanged(name, monkeypatch, tmp_path):
    shape, total = summarize(observe(name, monkeypatch, tmp_path))
    assert shape == EXPECTED[name][0]
    assert total == pytest.approx(EXPECTED[name][1], rel=1e-9)
