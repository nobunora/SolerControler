"""Save observed weather for completed local days, independently of night-plan ingestion."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from app.configuration.environment import env
from app.operations.domain import fetch_open_meteo_daily_actuals

ACTUAL_WEATHER_SOURCE = "open-meteo-archive"
# Long enough to recover from several missed runs or late provider data, yet one small read per run.
ACTUAL_WEATHER_LOOKBACK_DAYS = 10

ActualWeather = dict[str, float | int | None]


def refresh_actual_weather(
    *,
    load_recorded: Callable[[str, str], dict[str, bool]],
    save: Callable[[dict[str, ActualWeather]], None],
    now_iso: str,
    timezone: str,
    lookback_days: int = ACTUAL_WEATHER_LOOKBACK_DAYS,
) -> list[str]:
    """Fetch recent completed days whose observation is missing and return the saved dates.

    ``load_recorded`` maps each stored date in the range to whether it already has an
    observation. The current day is never requested because its values are incomplete.
    """
    now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    today = now.astimezone(ZoneInfo(timezone)).date()
    days = [(today - timedelta(days=offset)).isoformat() for offset in range(lookback_days, 0, -1)]
    recorded = load_recorded(days[0], days[-1])
    missing = [day for day in days if not recorded.get(day)]
    if not missing:
        return []
    try:
        actuals = fetch_open_meteo_daily_actuals(
            lat=float(env("FORECAST_LATITUDE", default="35.67452")),
            lon=float(env("FORECAST_LONGITUDE", default="139.48216")),
            start_date=missing[0],
            end_date=missing[-1],
            timezone=timezone,
        )
    except (requests.RequestException, ValueError) as error:
        # Weather is supplementary: keep the import running and retry these dates next time.
        print(f"[db_pipeline] actual weather unavailable reason={type(error).__name__} pending={len(missing)}")
        return []
    rows: dict[str, ActualWeather] = {
        day: actuals[day] for day in missing if actuals.get(day, {}).get("actual_hours") is not None
    }
    if rows:
        save(rows)
    print(f"[db_pipeline] actual weather saved={len(rows)} pending={len(missing) - len(rows)}")
    return list(rows)


def existing_observations(rows: list[Any]) -> dict[str, bool]:
    """Map stored sunshine rows to whether each already holds an observation."""
    return {str(row["date"]): row["actual_hours"] is not None for row in rows}
