"""HTTP provider adapters for PV array forecasts.

This module owns retrying requests and validating provider JSON.  Domain
calibration and provider selection remain outside this I/O boundary.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

import requests

from app.parsing.numbers import to_float

if TYPE_CHECKING:
    from app.forecasting.pv_array import PVArrayConfig


HttpGet = Callable[..., Any]


def parse_provider_time(raw: Any) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def response_json_object(response: Any, *, provider: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"{provider} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{provider} returned a non-object JSON payload")
    return payload


def http_get_with_retry(
    http_get: HttpGet,
    url: str,
    *,
    provider: str,
    **kwargs: Any,
) -> Any:
    """Request one provider endpoint, retrying only transient HTTP failures."""
    max_attempts = max(1, int(os.getenv("PV_HTTP_MAX_ATTEMPTS", "2")))
    retry_delay_seconds = max(0.0, float(os.getenv("PV_HTTP_RETRY_DELAY_SECONDS", "0.5")))
    for attempt in range(1, max_attempts + 1):
        try:
            response = http_get(url, **kwargs)
            response.raise_for_status()
            return response
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            retryable = status_code is None or 500 <= int(status_code) < 600
            if attempt >= max_attempts or not retryable:
                raise RuntimeError(f"{provider} request failed after {attempt} attempt(s)") from exc
            if retry_delay_seconds > 0:
                time.sleep(retry_delay_seconds)
    raise AssertionError("unreachable")


def open_meteo_params(*, lat: float, lon: float, timezone: str, start_date: str, end_date: str, array: PVArrayConfig) -> dict[str, Any]:
    return {"latitude": lat, "longitude": lon, "start_date": start_date, "end_date": end_date, "hourly": "global_tilted_irradiance,temperature_2m", "timezone": timezone, "tilt": array.tilt_deg, "azimuth": array.azimuth_deg}


def fetch_open_meteo_hourly(*, endpoint: str, lat: float, lon: float, timezone: str, start_date: str, end_date: str, array: PVArrayConfig, http_get: HttpGet, timeout_sec: int = 30) -> list[dict[str, Any]]:
    response = http_get_with_retry(http_get, endpoint, provider="Open-Meteo", params=open_meteo_params(lat=lat, lon=lon, timezone=timezone, start_date=start_date, end_date=end_date, array=array), timeout=timeout_sec)
    hourly = response_json_object(response, provider="Open-Meteo").get("hourly", {})
    if not isinstance(hourly, dict):
        raise RuntimeError("Open-Meteo hourly payload is not an object")
    times = hourly.get("time", [])
    gti_values = hourly.get("global_tilted_irradiance", [])
    temp_values = hourly.get("temperature_2m", [])
    rows: list[dict[str, Any]] = []
    for index, raw_time in enumerate(times if isinstance(times, list) else []):
        dt = parse_provider_time(raw_time)
        if dt is not None:
            rows.append({"time": dt, "gti_w_m2": to_float(gti_values[index] if index < len(gti_values) else None), "temp_c": to_float(temp_values[index] if index < len(temp_values) else None)})
    return rows
