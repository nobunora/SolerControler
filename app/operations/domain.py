from __future__ import annotations

import json
import math
from datetime import time
from pathlib import Path
from typing import Any, Iterator

import requests

from app.operations.monitoring_csv import iter_monitoring_points
from app.domain.tariff import tiered_day_increment_cost
from app.domain.time_windows import DailyWindow, minute_of_day, parse_hhmm
from app.configuration.environment import env
from app.parsing.numbers import to_float, to_int
from app.domain.measurement_time import hourly_time_contract


# readable-code-audit: skip STRUCT-04 — plan values and hourly weather must be combined by hour before rows can preserve the forecast document contract
def extract_hourly_forecast_from_plan(data: dict[str, Any]) -> list[dict[str, Any]]:
    forecast = data.get("forecast", {})
    forecast_date = str(forecast.get("date", "")).strip() if isinstance(forecast, dict) else ""
    optimization = data.get("daytime_soc_optimization", {})
    if not forecast_date or not isinstance(optimization, dict):
        return []
    pv_by_hour = optimization.get("hourly_pv_forecast_kwh", {})
    load_by_hour = optimization.get("hourly_load_forecast_kwh", {})
    if not isinstance(pv_by_hour, dict):
        pv_by_hour = {}
    if not isinstance(load_by_hour, dict):
        load_by_hour = {}
    weather_by_hour: dict[int, dict[str, Any]] = {}
    rationale = data.get("decision_rationale")
    night = rationale.get("night_soc_projection") if isinstance(rationale, dict) else None
    night = night if isinstance(night, dict) and night.get("target_date") == forecast_date and night.get("status") == "ready" else {}
    night_soc = night.get("hourly_soc_percent", {})
    night_charge = night.get("hourly_grid_charge_kwh", {})
    hourly_weather = forecast.get("hourly_weather", []) if isinstance(forecast, dict) else []
    if isinstance(hourly_weather, list):
        for item in hourly_weather:
            if not isinstance(item, dict):
                continue
            hour = to_int(item.get("hour"))
            if hour is not None and 0 <= hour <= 23:
                weather_by_hour[hour] = item

    hours: set[int] = set(weather_by_hour)
    for source in (pv_by_hour, load_by_hour):
        for raw_hour in source:
            try:
                hour = int(raw_hour)
            except (TypeError, ValueError):
                continue
            if 0 <= hour <= 23:
                hours.add(hour)

    # HISTORICAL_FAILURE_LOCK: missing forecasts must not become valid zero rows.
    # Legacy PV models cover 07-22, sunrise models 05-22. Only hours outside
    # the declared model window may be implicit night-time zero; gaps inside it
    # and every missing load remain unavailable for persistence validation.
    pv_start = 5 if any(str(hour) in pv_by_hour or hour in pv_by_hour for hour in (5, 6)) else 7
    rows: list[dict[str, Any]] = []
    for hour in sorted(hours):
        pv_kwh = to_float(pv_by_hour.get(str(hour), pv_by_hour.get(hour)))
        if pv_by_hour and str(hour) not in pv_by_hour and hour not in pv_by_hour and (hour < pv_start or hour > 22):
            pv_kwh = 0.0
        load_kwh = to_float(load_by_hour.get(str(hour), load_by_hour.get(hour)))
        pv_kwh = pv_kwh if pv_kwh is not None and math.isfinite(pv_kwh) and pv_kwh >= 0.0 else None
        load_kwh = load_kwh if load_kwh is not None and math.isfinite(load_kwh) and load_kwh >= 0.0 else None
        weather = weather_by_hour.get(hour, {})
        saved_soc = to_float(night_soc.get(str(hour))) if isinstance(night_soc, dict) and hour < 7 else None
        saved_grid_charge = to_float(night_charge.get(str(hour))) if isinstance(night_charge, dict) and hour < 7 else None
        saved_soc = saved_soc if saved_soc is not None and math.isfinite(saved_soc) and 0 <= saved_soc <= 100 else None
        saved_grid_charge = saved_grid_charge if saved_grid_charge is not None and math.isfinite(saved_grid_charge) and saved_grid_charge >= 0 else None
        rows.append(
            {
                "date": forecast_date,
                "hour": hour,
                **({"forecast_soc_percent": saved_soc,
                    "forecast_grid_charge_kwh": saved_grid_charge}
                   if night and hour < 7 and isinstance(night_soc, dict) and isinstance(night_charge, dict) else {}),
                "forecast_pv_kwh": round(pv_kwh, 4) if pv_kwh is not None else None,
                "forecast_load_kwh": round(load_kwh, 4) if load_kwh is not None else None,
                "forecast_charge_kwh": round(max(0.0, pv_kwh - load_kwh), 4) if pv_kwh is not None and load_kwh is not None else None,
                "forecast_weather_code": to_int(weather.get("weather_code")),
                "forecast_precipitation_mm": to_float(weather.get("precipitation_mm")),
                "forecast_precipitation_probability": to_float(weather.get("precipitation_probability")),
                "forecast_cloud_cover": to_float(weather.get("cloud_cover")),
                "forecast_shortwave_radiation_w_m2": to_float(weather.get("shortwave_radiation_w_m2")),
                "forecast_temp_c": to_float(weather.get("temp_c")),
                "forecast_relative_humidity_percent": to_float(weather.get("relative_humidity_percent")),
                "forecast_dew_point_c": to_float(weather.get("dew_point_c")),
                "forecast_wind_speed_10m": to_float(weather.get("wind_speed_10m")),
            }
        )
    return [hourly_time_contract(row) for row in rows]


def extract_final_pv_totals_from_plan(data: dict[str, Any]) -> dict[str, float | str | None]:
    hourly_rows = extract_hourly_forecast_from_plan(data)
    if hourly_rows:
        if any(row.get("forecast_pv_kwh") is None for row in hourly_rows):
            return {field: None for field in ("total_kwh", "morning_kwh", "midday_kwh", "evening_kwh", "peak_kw")}
        total = morning = midday = evening = peak = 0.0
        for row in hourly_rows:
            hour = to_int(row.get("hour"))
            pv_kwh = max(0.0, to_float(row.get("forecast_pv_kwh")) or 0.0)
            total += pv_kwh
            peak = max(peak, pv_kwh)
            if hour is None:
                continue
            if 7 <= hour < 10:
                morning += pv_kwh
            elif 10 <= hour < 16:
                midday += pv_kwh
            elif 16 <= hour < 23:
                evening += pv_kwh
        return {
            "total_kwh": round(total, 4), "morning_kwh": round(morning, 4),
            "midday_kwh": round(midday, 4), "evening_kwh": round(evening, 4),
            "peak_kw": round(peak, 4), "source": "daytime_soc_optimization.hourly_pv_forecast_kwh",
        }
    pv_forecast = data.get("pv_array_forecast", {})
    totals = pv_forecast.get("totals", {}) if isinstance(pv_forecast, dict) else {}
    return {
        "total_kwh": to_float(totals.get("total_kwh") if isinstance(totals, dict) else None),
        "morning_kwh": to_float(totals.get("morning_kwh") if isinstance(totals, dict) else None),
        "midday_kwh": to_float(totals.get("midday_kwh") if isinstance(totals, dict) else None),
        "evening_kwh": to_float(totals.get("evening_kwh") if isinstance(totals, dict) else None),
        "peak_kw": to_float(totals.get("peak_kw") if isinstance(totals, dict) else None),
        "source": "pv_array_forecast.totals",
    }


def extract_final_pv_source_from_plan(data: dict[str, Any]) -> str:
    result = data.get("result", {})
    if isinstance(result, dict) and (source := str(result.get("final_pv_forecast_source") or "").strip()):
        return source
    rationale = data.get("decision_rationale", {})
    final_pv = rationale.get("final_pv_forecast", {}) if isinstance(rationale, dict) else {}
    if isinstance(final_pv, dict) and (source := str(final_pv.get("source") or "").strip()):
        return source
    pv_forecast = data.get("pv_array_forecast", {})
    forecast = data.get("forecast", {})
    return str(
        (pv_forecast.get("source") if isinstance(pv_forecast, dict) else None)
        or (forecast.get("source") if isinstance(forecast, dict) else None)
        or "forecast"
    )


def safe_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def parse_hhmm_to_minute(*, value: str, name: str) -> int:
    return minute_of_day(parse_hhmm(value, name=name))


def is_within_window(value: int, *, start_minute: int, end_minute: int) -> bool:
    return DailyWindow(
        time(start_minute // 60, start_minute % 60),
        time(end_minute // 60, end_minute % 60),
    ).contains(time(value // 60, value % 60))


# readable-code-audit: skip NAME-02 — this is a compatibility pass-through for the tariff function's keyword contract
def tiered_increment_cost(**kwargs: float) -> float:
    return tiered_day_increment_cost(**kwargs)


def read_summary(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"summary root must be an object: {path}")
    return value


def read_json_if_exists(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _extract_settings_metric_source(
    *, summary: dict[str, Any], night_plan: dict[str, Any] | None,
) -> dict[str, Any]:
    results = summary.get("setting_results")
    source_item: dict[str, Any] = {}
    source_index = 0
    if isinstance(results, list):
        for idx, item in enumerate(results):
            if not isinstance(item, dict):
                continue
            source_item, source_index = item, idx
            if str(item.get("status", "")).strip() in {"applied", "skipped-no-change"}:
                break
    run_id = str(summary.get("run_id") or "").strip()
    status = str(source_item.get("status") or "").strip()
    profile = str(source_item.get("profile") or "").strip()
    source_doc_id = str(source_item.get("source_doc_id") or "").strip()
    slot = str(summary.get("_metrics_slot") or "").strip()
    if not source_doc_id and run_id and slot and profile:
        source_doc_id = f"{run_id}-{slot}-{source_index:02d}-{profile}"
    root = night_plan if isinstance(night_plan, dict) else {}
    quality = root.get("plan_quality", {}) if isinstance(root.get("plan_quality", {}), dict) else {}
    should_apply = quality.get("should_apply")
    return {
        "settings_run_id": run_id, "source_doc_id": source_doc_id,
        "source_status": status, "source_profile": profile,
        "plan_quality_status": str(quality.get("status") or "").strip(),
        "plan_should_apply": int(should_apply) if isinstance(should_apply, bool) else None,
    }


def extract_battery_daily_from_summary(
    *, summary: dict[str, Any], night_plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    np_summary = summary.get("night_charge_plan", {})
    if not isinstance(np_summary, dict):
        np_summary = {}
    root = night_plan if isinstance(night_plan, dict) else {}
    result = root.get("result", {}) if isinstance(root.get("result", {}), dict) else {}
    forecast = root.get("forecast", {}) if isinstance(root.get("forecast", {}), dict) else {}
    quality = root.get("plan_quality", {}) if isinstance(root.get("plan_quality", {}), dict) else {}
    if quality.get("should_apply") is False:
        result = {}
    prefer_plan = env("DATA_PREFER_NIGHT_PLAN_METRICS", default="false").strip().lower() in {"1", "true", "yes", "on"}
    day = str(np_summary.get("forecast_date") or forecast.get("date") or "").strip()
    if not day:
        return None
    target_soc = to_float(result.get("target_soc_7_percent")) if prefer_plan else None
    target_soc = target_soc if target_soc is not None else to_float(np_summary.get("target_soc_7_percent_raw"))
    target_soc = target_soc if target_soc is not None else to_float(result.get("target_soc_7_percent"))
    night_kwh = to_float(result.get("required_night_charge_kwh")) if prefer_plan else None
    night_kwh = night_kwh if night_kwh is not None else to_float(np_summary.get("required_night_charge_kwh"))
    night_kwh = night_kwh if night_kwh is not None else to_float(result.get("required_night_charge_kwh"))
    return {
        "date": day, "target_soc": target_soc, "night_charge_kwh": night_kwh,
        "pv_charge_end_soc": None, "pv_charge_end_at": None,
        **_extract_settings_metric_source(summary=summary, night_plan=night_plan),
    }


def iter_monitoring_rows(csv_path: Path) -> Iterator[dict[str, Any]]:
    for point in iter_monitoring_points(csv_path):
        yield point.as_storage_row()


def _daily_value(daily: dict[str, Any], key: str, index: int) -> float | None:
    values = daily.get(key)
    if not isinstance(values, list) or index >= len(values):
        return None
    return to_float(values[index])


def fetch_open_meteo_daily_actuals(
    *, lat: float, lon: float, start_date: str, end_date: str, timezone: str,
) -> dict[str, dict[str, float | int | None]]:
    """Return observed weather by local date for an inclusive date range."""
    params: dict[str, str | float] = {
        "latitude": lat, "longitude": lon, "start_date": start_date, "end_date": end_date,
        "daily": "sunshine_duration,temperature_2m_mean,weather_code,precipitation_sum,shortwave_radiation_sum",
        "timezone": timezone,
    }
    response = requests.get(
        "https://archive-api.open-meteo.com/v1/archive",
        params=params,
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    daily_value = payload.get("daily", {}) if isinstance(payload, dict) else {}
    daily = daily_value if isinstance(daily_value, dict) else {}
    dates = daily.get("time")
    actuals: dict[str, dict[str, float | int | None]] = {}
    for index, day in enumerate(dates if isinstance(dates, list) else []):
        sunshine_s = _daily_value(daily, "sunshine_duration", index)
        weather_code = _daily_value(daily, "weather_code", index)
        actuals[str(day)] = {
            "actual_hours": sunshine_s / 3600.0 if sunshine_s is not None else None,
            "actual_temp_c": _daily_value(daily, "temperature_2m_mean", index),
            "actual_weather_code": int(weather_code) if weather_code is not None else None,
            "actual_precipitation_sum_mm": _daily_value(daily, "precipitation_sum", index),
            "actual_shortwave_radiation_sum_mj_m2": _daily_value(daily, "shortwave_radiation_sum", index),
        }
    return actuals
