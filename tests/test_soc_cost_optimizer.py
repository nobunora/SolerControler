from __future__ import annotations

import pytest

from app.energy_plan.soc_cost import (
    ForecastScenario,
    PvForecastUncertainty,
    SocCostModel,
    evaluate_soc_candidate,
    optimize_soc_by_expected_cost,
    simulate_daytime_soc_percent,
    _simulate_day,
)


@pytest.mark.parametrize("current,target,discharge,expected", [(80,20,0,80), (80,20,1,70), (20,80,0,80)])
def test_charging_target_cannot_discard_existing_inventory(current, target, discharge, expected):
    candidate = evaluate_soc_candidate(
        target_soc_percent=target, soc_now_percent=current, capacity_kwh=10,
        hourly_load_kwh={}, hourly_pv_kwh={}, expected_overnight_discharge_kwh=discharge,
        uncertainty=PvForecastUncertainty(1,0,0,0,"exact"),
        cost_model=SocCostModel(39.1,28.85,1,0),
        joint_scenarios=(ForecastScenario("exact",1,1,1),))
    assert candidate.target_soc_percent == pytest.approx(expected)
    assert candidate.scenario_replays[0].end_soc_percent == pytest.approx(expected)
    assert candidate.required_night_charge_kwh == pytest.approx(max(0, (expected-current)/10+discharge))


def test_cheaper_daytime_purchase_wins_over_zero_daytime_purchase():
    result = optimize_soc_by_expected_cost(
        capacity_kwh=1, soc_now_percent=0, reserve_soc_percent=0,
        hourly_load_kwh={18:1}, hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(1,0,0,0,"exact"),
        cost_model=SocCostModel(10,30,1,0),
        joint_scenarios=(ForecastScenario("exact",1,1,1),))
    assert result.target_soc_7_percent == 0
    assert result.expected_day_buy_kwh == 1
    assert result.total_expected_cost_yen == 10


def test_soc_search_prices_only_attainable_night_charge():
    load = {3: 4, 4: 2, 5: 0, 6: 5, 18: 10}
    pv = {3: 0, 4: 0, 5: 0, 6: 0}
    result = optimize_soc_by_expected_cost(
        capacity_kwh=10, soc_now_percent=0, reserve_soc_percent=0,
        hourly_load_kwh=load, hourly_pv_kwh=pv,
        uncertainty=PvForecastUncertainty(1, 0, 0, 0, "exact"),
        cost_model=SocCostModel(40, 20, 1, 0),
        night_charge_rate_percent_per_hour=40, night_grid_limit_kw=5,
        night_charge_soc_per_kwh=10,
        joint_scenarios=(ForecastScenario("exact", 1, 1, 1),))
    assert result is not None
    assert result.target_soc_7_percent == pytest.approx(80)
    assert result.required_night_charge_kwh == pytest.approx(8)
    assert result.night_charge_cost_yen == pytest.approx(160)
    assert result.expected_day_buy_kwh == pytest.approx(2)


def test_night_pv_surplus_is_not_priced_as_grid_and_lost_export_is_charged():
    candidate = evaluate_soc_candidate(
        target_soc_percent=30, soc_now_percent=0, capacity_kwh=10,
        hourly_load_kwh={3: 5, 4: 5, 5: 5, 6: 1}, hourly_pv_kwh={3: 0, 4: 0, 5: 0, 6: 4},
        uncertainty=PvForecastUncertainty(1, 0, 0, 0, "exact"),
        cost_model=SocCostModel(40, 20, 1, 0, export_value_mode="revenue", sell_revenue_yen_per_kwh=10),
        night_charge_rate_percent_per_hour=40, night_grid_limit_kw=5, night_charge_soc_per_kwh=10,
        joint_scenarios=(ForecastScenario("exact", 1, 1, 1),))
    assert candidate.required_night_charge_kwh == pytest.approx(0.75)
    assert candidate.night_charge_cost_yen == pytest.approx(37.5)


def test_stop_target_can_exceed_nominal_arrival_when_low_load_is_economical():
    result = optimize_soc_by_expected_cost(
        capacity_kwh=10, soc_now_percent=0, reserve_soc_percent=0,
        hourly_load_kwh={3: 4, 4: 4, 5: 4, 6: 4, 18: 20},
        hourly_pv_kwh={3: 0, 4: 0, 5: 0, 6: 0},
        uncertainty=PvForecastUncertainty(1, 0, 0, 0, "exact"),
        cost_model=SocCostModel(40, 20, 1, 0),
        night_charge_rate_percent_per_hour=40, night_grid_limit_kw=5, night_charge_soc_per_kwh=10,
        joint_scenarios=(ForecastScenario("low", 0.5, 1, 0.25), ForecastScenario("high", 0.5, 1, 1)),
    )
    assert result is not None
    assert result.target_soc_7_percent == pytest.approx(50)
    assert result.target_energy_kwh == pytest.approx(3.75)
    assert result.required_night_charge_kwh == pytest.approx(3.75)
    assert result.night_charge_cost_yen == pytest.approx(87.5)


def test_csv_load_reaches_the_night_capacity_and_cost_calculation(tmp_path):
    from app.energy_plan.forecast_inputs import build_hourly_load_forecast
    from app.energy_plan.workflow import _read_rows

    csv_path = tmp_path / "night.csv"
    header = "年月日,時刻,消費電力量[kWh],発電電力量[kWh],買電電力量[kWh],売電電力量[kWh]\n"
    rows = "".join(f"2026/11/01,{hour:02d}:{minute:02d},2,0,1,0\n"
                   for hour in range(3, 7) for minute in (0, 30))
    csv_path.write_text(header + rows, encoding="utf-8-sig")
    parsed = _read_rows([csv_path])
    load = build_hourly_load_forecast(parsed, daytime_load_kwh=0, morning_load_kwh=0)
    assert [load[h] for h in range(3, 7)] == [4, 4, 4, 4]
    candidate = evaluate_soc_candidate(
        target_soc_percent=100, soc_now_percent=0, capacity_kwh=10,
        hourly_load_kwh=load, hourly_pv_kwh={h: 0 for h in range(24)},
        uncertainty=PvForecastUncertainty(1, 0, 0, 0, "exact"),
        cost_model=SocCostModel(40, 20, 1, 0),
        night_charge_rate_percent_per_hour=40, night_grid_limit_kw=5, night_charge_soc_per_kwh=10,
        joint_scenarios=(ForecastScenario("exact", 1, 1, 1),))
    assert candidate.target_soc_percent == 100
    assert candidate.target_energy_kwh == pytest.approx(3.75)
    assert candidate.required_night_charge_kwh == pytest.approx(3.75)
    assert candidate.night_charge_cost_yen == pytest.approx(75)


def test_night_heating_peak_limits_cost_and_saved_soc_before_hourly_aggregation(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.energy_plan.night_charge_capacity import first_half_load_shares
    from app.energy_plan.night_soc_projection import build_night_soc_projection
    from app.energy_plan.workflow import _read_rows
    from app.operations.forecast_snapshot import build_forecast_snapshot_rows

    path = tmp_path / "heating.csv"
    path.write_text(
        "年月日,時刻,消費電力量[kWh],発電電力量[kWh],買電電力量[kWh],売電電力量[kWh]\n"
        "2026/12/16,03:00,2.5,0,2.5,0\n"
        "2026/12/16,03:30,0,0,0,0\n"
        "2026/12/16,06:00,2.5,0,2.5,0\n"
        "2026/12/16,06:30,0,0,0,0\n"
        "2026/12/17,03:00,0,0,0,0\n"
        "2026/12/17,03:30,2.5,0,2.5,0\n",
        encoding="utf-8-sig",
    )
    # With a 3 kW battery limit: at 03:00–03:30 heating leaves 0 kW,
    # then at 03:30–04:00 the battery can take 3 kW. At 06:30 it can
    # charge for only 15 minutes. Target-day readings must not shape the forecast.
    load = dict.fromkeys(range(24), 5.0) | {3: 2.5, 6: 2.5}
    pv = dict.fromkeys(load, 0.0)
    shares = first_half_load_shares(_read_rows([path]), target_date="2026-12-17")
    candidate = evaluate_soc_candidate(
        target_soc_percent=100, soc_now_percent=0, capacity_kwh=10,
        hourly_load_kwh=load, hourly_pv_kwh=pv,
        uncertainty=PvForecastUncertainty(1, 0, 0, 0, "exact"),
        cost_model=SocCostModel(40, 20, 1, 0),
        night_charge_rate_percent_per_hour=30, night_grid_limit_kw=5,
        night_charge_soc_per_kwh=10, first_half_shares=shares,
        joint_scenarios=(ForecastScenario("exact", 1, 1, 1),),
    )
    forecast = build_night_soc_projection(
        target_date="2026-12-17", timezone_name="Asia/Tokyo",
        generated_at=datetime(2026, 12, 17, 2, 40, tzinfo=ZoneInfo("Asia/Tokyo")),
        rows=[{"dt": datetime(2026, 12, 17, 2), "soc": 0}],
        target_soc=100, soc_per_kwh_charge=10, rate_info={"percent_per_hour": 30},
        hourly_load_kwh=load, hourly_pv_kwh=pv, first_half_shares=shares,
    )
    assert candidate.required_night_charge_kwh == pytest.approx(2.25)
    assert candidate.night_charge_cost_yen == pytest.approx(45)
    assert forecast["hourly_grid_charge_kwh"]["3"] == pytest.approx(1.5)
    assert forecast["hourly_grid_charge_kwh"]["6"] == pytest.approx(0.75)
    assert forecast["hourly_soc_percent"]["4"] == pytest.approx(15)
    assert forecast["estimated_soc_at_cutoff_percent"] == pytest.approx(22.5)

    snapshots = build_forecast_snapshot_rows({
        "generated_at": forecast["generated_at"],
        "forecast": {"date": "2026-12-17"},
        "daytime_soc_optimization": {"hourly_pv_forecast_kwh": pv, "hourly_load_forecast_kwh": load},
        "decision_rationale": {"night_soc_projection": forecast},
    }, ingested_at=forecast["generated_at"], timezone="Asia/Tokyo")
    assert snapshots[4]["forecast_soc_percent"] == pytest.approx(15)
    assert snapshots[6]["forecast_grid_charge_kwh"] == pytest.approx(0.75)


def test_equal_cost_does_not_promote_zero_daytime_purchase():
    result = optimize_soc_by_expected_cost(
        capacity_kwh=1, soc_now_percent=0, reserve_soc_percent=0,
        hourly_load_kwh={18:1}, hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(1,0,0,0,"exact"),
        cost_model=SocCostModel(1,1,1,0),
        joint_scenarios=(ForecastScenario("exact",1,1,1),))
    assert result.target_soc_7_percent == 0
    assert result.expected_day_buy_kwh == 1
    assert result.total_expected_cost_yen == 1


@pytest.mark.parametrize("step", [0.0, 0.1, 1.0, 10.0])
def test_soc_search_has_a_finite_candidate_bound(step):
    result = optimize_soc_by_expected_cost(
        capacity_kwh=1, soc_now_percent=0, reserve_soc_percent=0, soc_step_percent=step,
        hourly_load_kwh={18:1}, hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(1,0,0,0,"exact"),
        cost_model=SocCostModel(39.1,28.85,1,0),
        joint_scenarios=(ForecastScenario("exact",1,1,1),))
    assert 1 <= result.evaluated_candidate_count <= 1001
    assert result.target_soc_7_percent == pytest.approx(100)


def test_existing_soc_above_forecast_guard_remains_one_feasible_candidate():
    result = optimize_soc_by_expected_cost(
        capacity_kwh=10, soc_now_percent=80.3, reserve_soc_percent=0, max_target_soc_percent=60,
        hourly_load_kwh={7:0}, hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(1,0,0,0,"exact"),
        cost_model=SocCostModel(39.1,28.85,1,0),
        joint_scenarios=(ForecastScenario("exact",1,1,1),))
    assert result.evaluated_candidate_count == 1
    assert result.target_soc_7_percent == pytest.approx(80.3)
    assert result.required_night_charge_kwh == 0
    assert result.selected_candidate.scenario_replays[0].end_soc_percent == pytest.approx(80.3)


@pytest.mark.parametrize("field", ["capacity_kwh", "soc_step_percent", "soc_now_percent"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_search_inputs_are_rejected(field, value):
    args = dict(capacity_kwh=1, soc_now_percent=0, reserve_soc_percent=0, soc_step_percent=1,
        hourly_load_kwh={18:1}, hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(1,0,0,0,"exact"), cost_model=SocCostModel(39.1,28.85,1,0))
    args[field] = value
    with pytest.raises(ValueError, match="finite"):
        optimize_soc_by_expected_cost(**args)


def test_nonfinite_probability_is_not_normalized_into_a_plan():
    with pytest.raises(ValueError, match="scenario"):
        evaluate_soc_candidate(target_soc_percent=0, soc_now_percent=0, capacity_kwh=1,
            hourly_load_kwh={}, hourly_pv_kwh={},
            uncertainty=PvForecastUncertainty(1,0,0,0,"exact"), cost_model=SocCostModel(39.1,28.85,1,0),
            joint_scenarios=(ForecastScenario("invalid",float("inf"),1,1),))


@pytest.mark.parametrize("multiplier", [1.0, 1.6, 2.05])
def test_scenario_pv_cannot_exceed_saved_hourly_capability(multiplier):
    maximum = {h:0.0 for h in range(24)}
    maximum[12] = 1.0
    candidate = evaluate_soc_candidate(
        target_soc_percent=0, soc_now_percent=0, capacity_kwh=1,
        hourly_load_kwh={}, hourly_pv_kwh={12:1.0}, hourly_pv_max_kwh=maximum,
        uncertainty=PvForecastUncertainty(1,.3,.09,0,"initial"),
        cost_model=SocCostModel(39.1,28.85,1,0),
        joint_scenarios=(ForecastScenario("upside",1,multiplier,1),))
    assert candidate.expected_sell_kwh == 0
    assert candidate.scenario_replays[0].end_soc_percent == 100


def test_dashboard_soc_curve_matches_optimizer_peak_and_end() -> None:
    load = {hour: 0.5 for hour in range(7, 23)}
    pv = {hour: 1.0 for hour in range(8, 15)}
    curve = simulate_daytime_soc_percent(
        target_soc_percent=28.0, capacity_kwh=8.7, hourly_load_kwh=load, hourly_pv_kwh=pv,
    )
    replay = _simulate_day(
        start_energy_kwh=8.7 * 0.28, capacity_kwh=8.7, hourly_load_kwh=load,
        hourly_pv_kwh=pv, pv_multiplier=1.0, load_multiplier=1.0,
    )
    assert curve[7] == pytest.approx(28.0)
    assert max(curve, key=lambda hour: curve[hour]) == 15
    assert max(curve.values()) == pytest.approx(replay[2])
    assert curve[23] == pytest.approx(replay[4])


def test_cost_optimizer_replays_may_27_tradeoff() -> None:
    """5/27の議論で使った形: 夜間原価も入れるとSOCは40%台へ寄る。"""

    hourly_pv = {
        7: 0.3706,
        8: 0.7681,
        9: 1.2925,
        10: 0.9496,
        11: 1.0504,
        12: 1.0605,
        13: 1.0612,
        14: 0.9829,
        15: 0.7656,
        16: 0.4869,
        17: 0.3004,
        18: 0.1797,
        19: 0.0264,
        20: 0.0,
        21: 0.0,
        22: 0.0,
    }
    hourly_load = {
        7: 1.0674,
        8: 0.9132,
        9: 0.8654,
        10: 0.7930,
        11: 0.8615,
        12: 0.9201,
        13: 0.8834,
        14: 0.9012,
        15: 0.8832,
        16: 0.8706,
        17: 0.9113,
        18: 0.9474,
        19: 1.0339,
        20: 1.1015,
        21: 1.2168,
        22: 1.1633,
    }
    result = optimize_soc_by_expected_cost(
        capacity_kwh=8.769544884445438,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=PvForecastUncertainty(
            mean_multiplier=1.0920529947666542,
            std_multiplier=0.30401243300270075,
            variance_multiplier=0.09242355942022161,
            sample_count=9,
            source="test_5_27",
        ),
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=39.10,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93175261390142,
            sell_value_ratio=0.75,
        ),
        soc_step_percent=1.0,
    )

    assert result is not None
    assert result.target_soc_7_percent == pytest.approx(43.0)
    assert result.total_expected_cost_yen == pytest.approx(190.96, abs=0.1)
    assert result.expected_day_buy_kwh == pytest.approx(1.893, abs=0.001)
    assert result.expected_sell_kwh == pytest.approx(0.023, abs=0.001)


def test_cost_optimizer_charges_more_when_daytime_power_is_expensive() -> None:
    hourly_pv = {10: 4.0, 11: 4.0}
    hourly_load = {7: 2.0, 8: 2.0, 18: 2.0, 19: 2.0}
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )

    cheap_day = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=31.0,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.75,
        ),
        soc_step_percent=1.0,
    )
    expensive_day = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=45.0,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.75,
        ),
        soc_step_percent=1.0,
    )

    assert cheap_day is not None
    assert expensive_day is not None
    assert expensive_day.target_soc_7_percent > cheap_day.target_soc_7_percent


def test_cost_optimizer_ignores_sunrise_pv_before_its_7am_start() -> None:
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )
    common = {
        "capacity_kwh": 10.0,
        "soc_now_percent": 20.0,
        "reserve_soc_percent": 10.0,
        "hourly_load_kwh": {7: 2.0, 10: 1.0, 18: 2.0},
        "uncertainty": uncertainty,
        "cost_model": SocCostModel(
            day_buy_rate_yen_per_kwh=40.0,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.75,
        ),
        "soc_step_percent": 1.0,
    }

    baseline = optimize_soc_by_expected_cost(hourly_pv_kwh={10: 4.0}, **common)
    with_sunrise = optimize_soc_by_expected_cost(hourly_pv_kwh={5: 2.0, 6: 2.0, 10: 4.0}, **common)

    assert with_sunrise == baseline


def test_cost_optimizer_charges_more_for_higher_forecast_load() -> None:
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )
    common = {
        "capacity_kwh": 10.0,
        "soc_now_percent": 0.0,
        "reserve_soc_percent": 0.0,
        "hourly_pv_kwh": {10: 4.0, 11: 4.0},
        "uncertainty": uncertainty,
        "cost_model": SocCostModel(
            day_buy_rate_yen_per_kwh=45.0,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.75,
        ),
        "soc_step_percent": 1.0,
    }

    low_load = optimize_soc_by_expected_cost(
        hourly_load_kwh={7: 1.0, 18: 1.0},
        **common,
    )
    high_load = optimize_soc_by_expected_cost(
        hourly_load_kwh={7: 4.0, 8: 4.0, 18: 4.0, 19: 4.0},
        **common,
    )

    assert low_load is not None
    assert high_load is not None
    assert high_load.target_soc_7_percent > low_load.target_soc_7_percent
    assert high_load.required_night_charge_kwh > low_load.required_night_charge_kwh


def test_candidate_counts_night_charge_cost_and_reduces_day_buy() -> None:
    candidate = evaluate_soc_candidate(
        target_soc_percent=50.0,
        soc_now_percent=0.0,
        capacity_kwh=10.0,
        hourly_load_kwh={7: 5.0},
        hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(
            mean_multiplier=1.0,
            std_multiplier=0.0,
            variance_multiplier=0.0,
            sample_count=1,
            source="deterministic",
        ),
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=40.0,
            night_buy_rate_yen_per_kwh=20.0,
            charge_efficiency=0.8,
            sell_value_ratio=0.0,
        ),
    )

    # 5 kWhを蓄電池へ残すため、夜間買電は効率損失込みで6.25 kWhとなる。
    assert candidate.required_night_charge_kwh == pytest.approx(6.25)
    assert candidate.night_charge_cost_yen == pytest.approx(125.0)
    # 7時時点の5 kWhが家の負荷を賄い、日中買電を5 kWh削減する。
    assert candidate.expected_day_buy_kwh == pytest.approx(0.0)
    assert candidate.expected_day_buy_cost_yen == pytest.approx(0.0)
    assert candidate.total_expected_cost_yen == pytest.approx(125.0)


def test_decision_prior_regret_can_shift_close_soc_choice() -> None:
    result = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh={7: 0.01},
        hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(
            mean_multiplier=1.0,
            std_multiplier=0.0,
            variance_multiplier=0.0,
            sample_count=1,
            source="test",
        ),
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=1.0,
            night_buy_rate_yen_per_kwh=1.0,
            charge_efficiency=1.0,
            sell_value_ratio=0.0,
        ),
        soc_step_percent=1.0,
        decision_prior_regret_yen_by_soc={0: 100.0, 20: 0.0, 100: 80.0},
        decision_prior_weight=1.0,
        decision_prior_max_penalty_yen=200.0,
    )

    assert result is not None
    assert result.target_soc_7_percent == pytest.approx(20.0)
    assert result.decision_prior_cost_yen == pytest.approx(0.0)


def test_cost_optimizer_required_charge_includes_expected_overnight_discharge() -> None:
    candidate = evaluate_soc_candidate(
        target_soc_percent=30.0,
        soc_now_percent=30.0,
        capacity_kwh=10.0,
        hourly_load_kwh={7: 1.0},
        hourly_pv_kwh={},
        uncertainty=PvForecastUncertainty(
            mean_multiplier=1.0,
            std_multiplier=0.0,
            variance_multiplier=0.0,
            sample_count=10,
            source="deterministic",
        ),
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=39.10,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.9,
            sell_value_ratio=0.75,
        ),
        expected_overnight_discharge_kwh=1.8,
    )

    assert candidate.required_night_charge_kwh == pytest.approx(2.0)


def test_cost_optimizer_peak_unmet_penalty_raises_soc_target() -> None:
    hourly_pv = {12: 3.0}
    hourly_load = {18: 1.0, 19: 1.0}
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )
    cost_model = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.75,
    )

    without_penalty = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=cost_model,
        soc_step_percent=1.0,
    )
    with_penalty = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=cost_model,
        soc_step_percent=1.0,
        peak_soc_target_percent=95.0,
        peak_soc_unmet_penalty_yen_per_kwh=39.10 * 2.0,
    )

    assert without_penalty is not None
    assert with_penalty is not None
    assert with_penalty.target_soc_7_percent > without_penalty.target_soc_7_percent
    assert with_penalty.expected_peak_unmet_kwh <= without_penalty.selected_candidate.target_energy_kwh


def test_cost_optimizer_expands_load_scenarios_and_normalizes_probability() -> None:
    hourly_pv = {10: 2.0, 11: 2.0}
    hourly_load = {18: 1.0, 19: 1.0}
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )

    result = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=39.10,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.75,
        ),
        soc_step_percent=10.0,
        load_scenarios=(
            ForecastScenario("load_low", 0.2, 1.0, 0.82),
            ForecastScenario("load_mid", 0.6, 1.0, 1.0),
            ForecastScenario("load_high", 0.2, 1.0, 1.18),
        ),
    )

    assert result is not None
    assert len(result.forecast_scenarios) == 18
    assert sum(s.probability for s in result.forecast_scenarios) == pytest.approx(1.0)
    assert any("load_low" in s.label for s in result.forecast_scenarios)
    assert any("load_high" in s.label for s in result.forecast_scenarios)


def test_cost_optimizer_uses_joint_scenarios_without_cross_product() -> None:
    result = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=30.0,
        reserve_soc_percent=30.0,
        hourly_load_kwh={18: 2.0},
        hourly_pv_kwh={10: 2.0},
        uncertainty=PvForecastUncertainty(1.0, 0.2, 0.04, 10, "test"),
        cost_model=SocCostModel(39.10, 28.85, 0.93, 0.0),
        soc_step_percent=10.0,
        load_scenarios=(ForecastScenario("ignored_load", 1.0, 1.0, 1.8),),
        joint_scenarios=(
            ForecastScenario("paired_prior", 0.6, 1.0, 1.0),
            ForecastScenario("paired_hot", 0.4, 0.8, 1.4),
        ),
    )

    assert result is not None
    assert [scenario.label for scenario in result.forecast_scenarios] == [
        "paired_prior",
        "paired_hot",
    ]
    assert sum(scenario.probability for scenario in result.forecast_scenarios) == pytest.approx(1.0)


def test_cost_optimizer_returns_selected_and_rejected_candidate_summaries() -> None:
    hourly_pv = {10: 2.0, 11: 2.0}
    hourly_load = {7: 1.0, 18: 1.0, 19: 1.0}
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )

    result = optimize_soc_by_expected_cost(
        capacity_kwh=10.0,
        soc_now_percent=0.0,
        reserve_soc_percent=0.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=39.10,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.75,
        ),
        soc_step_percent=10.0,
    )

    assert result is not None
    assert result.candidate_summaries
    assert result.candidate_summaries[0].target_soc_percent == result.target_soc_7_percent
    assert result.candidate_summaries[0].rejection_reason == "selected"
    assert any(summary.rejection_reason != "selected" for summary in result.candidate_summaries)


def test_cost_optimizer_sell_loss_override_changes_cost() -> None:
    hourly_pv = {12: 5.0}
    hourly_load = {}
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )

    base = evaluate_soc_candidate(
        target_soc_percent=100.0,
        soc_now_percent=0.0,
        capacity_kwh=10.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=39.10,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.0,
        ),
        weather_upside_probability=0.0,
    )
    overridden = evaluate_soc_candidate(
        target_soc_percent=100.0,
        soc_now_percent=0.0,
        capacity_kwh=10.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=SocCostModel(
            day_buy_rate_yen_per_kwh=39.10,
            night_buy_rate_yen_per_kwh=28.85,
            charge_efficiency=0.93,
            sell_value_ratio=0.0,
            sell_opportunity_loss_yen_per_kwh_override=38.75,
        ),
        weather_upside_probability=0.0,
    )

    assert overridden.expected_sell_opportunity_cost_yen > base.expected_sell_opportunity_cost_yen
    assert overridden.total_expected_cost_yen > base.total_expected_cost_yen


def test_cost_model_can_penalize_or_credit_export() -> None:
    penalty = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.0,
        export_value_mode="penalty",
    )
    revenue = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.0,
        export_value_mode="revenue",
        sell_revenue_yen_per_kwh=16.0,
    )
    neutral = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.0,
        export_value_mode="neutral",
    )

    assert penalty.sell_opportunity_loss_yen_per_kwh == pytest.approx(39.10)
    assert revenue.sell_opportunity_loss_yen_per_kwh == pytest.approx(-16.0)
    assert neutral.sell_opportunity_loss_yen_per_kwh == pytest.approx(0.0)


def test_cost_model_uses_tiered_day_buy_increment_cost() -> None:
    cost_model = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.0,
        tariff_mode="night8_tiered",
        monthly_day_buy_kwh_before_target=89.0,
        day_tier1_upper_kwh=90.0,
        day_tier2_upper_kwh=230.0,
        day_tier1_rate_yen_per_kwh=31.80,
        day_tier2_rate_yen_per_kwh=39.10,
        day_tier3_rate_yen_per_kwh=43.62,
    )

    assert cost_model.day_buy_cost_yen(2.0) == pytest.approx(31.80 + 39.10)


def test_cost_model_projects_previous_billing_period_without_extra_penalty() -> None:
    cost_model = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.0,
        tariff_mode="night8_tiered",
        monthly_day_buy_kwh_before_target=55.579,
        expected_rest_of_month_day_buy_kwh=164.632,
        monthly_tariff_projection_enabled=True,
        monthly_tier_landing_enabled=False,
        tier1_underuse_penalty_yen_per_kwh=0.0,
        tier1_crossing_penalty_yen_per_kwh=0.0,
        tier2_extra_penalty_yen_per_kwh=0.0,
        tier3_extra_penalty_yen_per_kwh=0.0,
    )

    # 55.579 + 164.632 = 220.211 kWh before the candidate; the candidate is
    # priced by the real tier rates, not by an additional tier-3 penalty.
    assert cost_model.day_buy_cost_yen(8.0) == pytest.approx(
        8.0 * 39.10
    )
    assert cost_model.monthly_tier_landing_penalty_yen(8.0) == pytest.approx(0.0)


def test_cost_model_monthly_tier_landing_penalty_discourages_tier_crossing() -> None:
    cost_model = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.0,
        tariff_mode="night8_tiered",
        monthly_day_buy_kwh_before_target=80.0,
        expected_rest_of_month_day_buy_kwh=8.0,
        monthly_tier_landing_enabled=True,
        day_tier1_upper_kwh=90.0,
        day_tier2_upper_kwh=230.0,
        tier1_underuse_penalty_yen_per_kwh=0.2,
        tier1_crossing_penalty_yen_per_kwh=30.0,
    )

    assert cost_model.monthly_tier_landing_penalty_yen(1.0) == pytest.approx(0.2)
    assert cost_model.monthly_tier_landing_penalty_yen(4.0) == pytest.approx(60.0)


def test_cost_optimizer_peak_penalty_factor_scales_cost() -> None:
    hourly_pv = {12: 3.0}
    hourly_load = {18: 1.0, 19: 1.0}
    uncertainty = PvForecastUncertainty(
        mean_multiplier=1.0,
        std_multiplier=0.0,
        variance_multiplier=0.0,
        sample_count=10,
        source="deterministic",
    )
    cost_model = SocCostModel(
        day_buy_rate_yen_per_kwh=39.10,
        night_buy_rate_yen_per_kwh=28.85,
        charge_efficiency=0.93,
        sell_value_ratio=0.75,
    )

    factor_100 = evaluate_soc_candidate(
        target_soc_percent=0.0,
        soc_now_percent=0.0,
        capacity_kwh=10.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=cost_model,
        peak_soc_target_percent=95.0,
        peak_soc_unmet_penalty_yen_per_kwh=10.0,
        peak_soc_unmet_penalty_factor=1.0,
    )
    factor_045 = evaluate_soc_candidate(
        target_soc_percent=0.0,
        soc_now_percent=0.0,
        capacity_kwh=10.0,
        hourly_load_kwh=hourly_load,
        hourly_pv_kwh=hourly_pv,
        uncertainty=uncertainty,
        cost_model=cost_model,
        peak_soc_target_percent=95.0,
        peak_soc_unmet_penalty_yen_per_kwh=10.0,
        peak_soc_unmet_penalty_factor=0.45,
    )

    assert factor_100.expected_peak_unmet_cost_yen > 0.0
    assert factor_045.expected_peak_unmet_cost_yen == pytest.approx(factor_100.expected_peak_unmet_cost_yen * 0.45)

@pytest.fixture(autouse=True)
def historical_three_am_schedule(monkeypatch):
    from datetime import time

    from app.runtime import night_soc_time_contract as timing

    monkeypatch.setattr(timing, "NIGHT_CHARGE_START", time(3))
