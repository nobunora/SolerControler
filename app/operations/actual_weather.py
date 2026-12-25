"""夜間計画の取り込みとは独立に、終了した日の天気実績を保存する。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from app.configuration.environment import env
from app.operations.domain import fetch_open_meteo_daily_actuals

ACTUAL_WEATHER_SOURCE = "open-meteo-archive"
# 1か月を超える停止も次の実行で自動的に補い、1回の読み取りは最大45件に収める。
ACTUAL_WEATHER_LOOKBACK_DAYS = 45

ActualWeather = dict[str, float | int | None]


def refresh_actual_weather(
    *,
    load_recorded: Callable[[str, str], dict[str, bool]],
    save: Callable[[dict[str, ActualWeather]], None],
    now_iso: str,
    timezone: str,
    lookback_days: int = ACTUAL_WEATHER_LOOKBACK_DAYS,
) -> list[str]:
    """終了した直近の日のうち実績がない日を取得し、保存した日付を返す。

    ``load_recorded`` は、範囲内の保存済み日付ごとに実績の有無を返す。
    当日は値が確定していないため取得しない。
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
        # 天気は補助情報なので、取り込みは続行し、次回に同じ日付を再取得する。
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
    """保存済みの日照行ごとに、実績が入っているかどうかを返す。"""
    return {str(row["date"]): row["actual_hours"] is not None for row in rows}
