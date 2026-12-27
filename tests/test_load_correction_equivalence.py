"""Load-only correction results, ownership and callback isolation contracts."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.forecasting import correction, correction_model

# 旧統合経路(PVと消費を一緒に補正)を退役する直前に、消費だけの結果が旧経路と一致することを
# 全ケースで確認してから採取した固定値。全キーを桁落ちなしで比較する。
_LOAD_RESULT_SHA256 = {
    "normal": "03861476364e4b6113c54a61db1435cfa52ba3cc36e515d4c90f1d7eb8ca2a9d",
    "heat": "5c08112925714ac8b6a51e1af04503ee03d30d3a856b3e23e8972af3d4fac4d4",
    "empty_history": "85486941f468d74877e49aa47d61c65895d823170d6d60d61befa5aa6777861a",
    "missing": "03861476364e4b6113c54a61db1435cfa52ba3cc36e515d4c90f1d7eb8ca2a9d",
    "zero_temperature": "03861476364e4b6113c54a61db1435cfa52ba3cc36e515d4c90f1d7eb8ca2a9d",
}


def _policy(*, enabled=True):
    return correction.ForecastCorrectionPolicy(
        enabled=enabled, skip_pv_correction=False, allow_load_safety_floor=True,
        pv_ewma_alpha=0.2, pv_ratio_min=0.9, pv_ratio_max=1.35,
        load_ewma_alpha=0.5, load_ratio_min=0.7, load_ratio_max=1.8,
    )


def _input(case="normal"):
    days = ["2026-05-30", "2026-05-31"]
    rows = [
        {"dt": datetime.fromisoformat(f"{day}T{hour:02}:00:00"),
         "load": 1.2 + index * 0.1, "pv": None if case == "missing" else 0.8}
        for index, day in enumerate(days) for hour in range(24)
    ]
    forecast = {
        "hourly_weather": [
            {"hour": hour, "temp_c": 0.0 if case == "zero_temperature" else
             (35.0 + hour / 12.0 if case == "heat" else 25.0),
             "relative_humidity_percent": 65.0, "dew_point_c": 20.0}
            for hour in range(24)
        ],
    }
    return SimpleNamespace(
        rows=[] if case == "empty_history" else rows,
        hourly_load_forecast={hour: 0.5 + hour * 0.02 for hour in range(24)},
        target_date="2026-06-01", latitude=35.0, longitude=139.0,
        timezone="Asia/Tokyo", forecast=forecast,
    )


def _ports(monkeypatch, case="normal", comfort=None):
    events = []
    days = ["2026-05-30", "2026-05-31"]
    history = {
        day: {hour: {"pv": 1.0, "load": 1.0} for hour in range(24)}
        for day in days
    } if case != "empty_history" else {}
    weather = {
        day: {hour: {"temp_c": 30.0, "relative_humidity_percent": 70.0,
                    "dew_point_c": 22.0} for hour in range(24)}
        for day in ["2026-05-29", *days, "2026-06-01"]
    }
    temperature = {
        "enabled": True, "applied": case == "heat",
        "multiplier_delta": 0.2 if case == "heat" else 0.0,
        "load_scenarios": [{"label": "temperature", "probability": 1.0, "multiplier": 1.1}],
    }
    comfort = comfort if comfort is not None else {
        "enabled": True, "applied": False, "reason": "insufficient_samples",
    }

    def history_loader(**kwargs):
        events.append("history")
        return history, "sqlite_forecast_hourly"

    def weather_fetch(**kwargs):
        events.append("archive_weather" if kwargs["archive"] else "target_weather")
        return weather

    def temperature_corrector(**kwargs):
        events.append("temperature")
        return temperature

    def comfort_predictor(**kwargs):
        events.append("comfort")
        return comfort

    original_actual = correction_model.actual_hourly_totals_by_day
    original_pairs = correction_model.daily_pairs_for_ratio
    original_ewma = correction_model.ewma_ratio_from_daily_pairs

    def actual_totals(*args, **kwargs):
        events.append("actual")
        return original_actual(*args, **kwargs)

    def daily_pairs(**kwargs):
        events.append(f"pairs_{kwargs['key']}")
        return original_pairs(**kwargs)

    def ewma(*args, **kwargs):
        events.append("ewma_" + events[-1].removeprefix("pairs_"))
        return original_ewma(*args, **kwargs)

    monkeypatch.setenv("LOAD_COMFORT_MODEL_ENABLED", "true")
    monkeypatch.setenv("LOAD_TEMPERATURE_CORRECTION_HOURS", "0-23")
    monkeypatch.setattr(correction, "_load_forecast_hourly_history", history_loader)
    monkeypatch.setattr(correction, "fetch_hourly_weather", weather_fetch)
    monkeypatch.setattr(correction, "_evening_temperature_correction", temperature_corrector)
    monkeypatch.setattr(correction, "predict_hourly_comfort_load", comfort_predictor)
    monkeypatch.setattr(correction_model, "actual_hourly_totals_by_day", actual_totals)
    monkeypatch.setattr(correction_model, "daily_pairs_for_ratio", daily_pairs)
    monkeypatch.setattr(correction_model, "ewma_ratio_from_daily_pairs", ewma)
    return events, history, weather, temperature, comfort


def _load_only(correction_input, policy):
    return correction.build_load_forecast_correction(
        rows=correction_input.rows, hourly_load_forecast=correction_input.hourly_load_forecast,
        target_date=correction_input.target_date, latitude=correction_input.latitude,
        longitude=correction_input.longitude, timezone=correction_input.timezone,
        forecast=correction_input.forecast, policy=policy,
    )


@pytest.mark.parametrize("case", list(_LOAD_RESULT_SHA256))
def test_load_only_result_matches_the_retired_combined_path(monkeypatch, case):
    correction_input = _input(case)
    events, *shared = _ports(monkeypatch, case)
    original = deepcopy(shared)
    result = _load_only(correction_input, _policy())
    payload = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    assert hashlib.sha256(payload).hexdigest() == _LOAD_RESULT_SHA256[case]
    assert set(result) == {"enabled", "hourly_load_kwh", "load_scenarios", "rationale"}
    assert len(result["hourly_load_kwh"]) == 24
    assert shared == original
    assert events.count("history") == events.count("actual") == events.count("ewma_load") == 1
    assert "ewma_pv" not in events


@pytest.mark.parametrize("applied,hour_count", [(True, 24), (False, 24), (True, 23)])
def test_comfort_replaces_values_and_scenarios(monkeypatch, applied, hour_count):
    comfort = {
        "enabled": True, "applied": applied, "confidence": 0.75,
        "hourly_load_kwh": {hour: 0.75 + hour * 0.01 for hour in range(hour_count)},
        "_residual_multipliers": [0.9, 1.0, 1.1],
    }
    original = deepcopy(comfort)
    _ports(monkeypatch, "heat", comfort)
    first = _load_only(_input("heat"), _policy())
    second = _load_only(_input("heat"), _policy())
    assert first == second
    assert comfort == original
    if applied and hour_count == 24:
        assert first["hourly_load_kwh"] == original["hourly_load_kwh"]
        assert len(first["load_scenarios"]) == 5
        assert first["load_scenarios"][2]["multiplier"] == 1.0
    else:
        assert first["hourly_load_kwh"] != original["hourly_load_kwh"]
        assert first["load_scenarios"] == [{"label": "temperature", "probability": 1.0, "multiplier": 1.1}]
    assert "_residual_multipliers" not in first["rationale"]["comfort_load_model"]
    first["rationale"]["comfort_load_model"]["reason"] = "changed_by_reader"
    first["load_scenarios"][0]["multiplier"] = 99.0
    assert first != second
    assert comfort == original


def test_disabled_preserves_raw_load(monkeypatch):
    events, *_ = _ports(monkeypatch)
    correction_input = _input("zero_temperature")
    result = _load_only(correction_input, _policy(enabled=False))
    assert result == {
        "enabled": False, "hourly_load_kwh": correction_input.hourly_load_forecast,
        "load_scenarios": [], "rationale": {"enabled": False, "reason": "disabled"},
    }
    assert result["hourly_load_kwh"] is correction_input.hourly_load_forecast
    assert events == []


def test_load_only_has_no_pv_callbacks_or_extra_io(monkeypatch):
    events, *_ = _ports(monkeypatch)
    correction_input = _input()
    correction_input.forecast.clear()
    result = _load_only(correction_input, _policy())
    assert len(result["hourly_load_kwh"]) == 24
    assert events == [
        "history", "actual", "pairs_load", "ewma_load", "archive_weather", "target_weather",
        "temperature", "comfort",
    ]
