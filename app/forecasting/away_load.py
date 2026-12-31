"""Select observed hourly minima for an away forecast."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

from app.forecasting.occupancy import OccupancyScheduleEvent

AWAY_MIN_WINDOW_DAYS = 30
AWAY_STATUSES = frozenset({"away", "travel", "business_trip", "absent"})


def away_hourly_minimum(
    rows: list[dict[str, Any]], *, target_date: str, event: OccupancyScheduleEvent | None,
) -> tuple[dict[int, float] | None, dict[str, object]]:
    """Use complete observed days in the preceding 30 calendar days."""
    if event is None or event.status not in AWAY_STATUSES:
        return None, {"selected": False, "reason": "not_away"}
    target = date.fromisoformat(target_date)
    start = target - timedelta(days=AWAY_MIN_WINDOW_DAYS)
    samples: dict[date, dict[int, float]] = {}
    for row in rows:
        stamp = row.get("dt")
        raw = row.get("load")
        if (not isinstance(stamp, datetime) or not start <= stamp.date() < target
                or stamp.minute not in (0, 30) or stamp.second or stamp.microsecond
                or isinstance(raw, bool) or not isinstance(raw, (int, float))
                or not math.isfinite(raw) or raw < 0):
            continue
        samples.setdefault(stamp.date(), {})[stamp.hour * 2 + stamp.minute // 30] = float(raw)
    complete = {day: values for day, values in samples.items() if len(values) == 48}
    if not complete:
        return None, {"selected": False, "reason": "no_complete_days", "window_days": AWAY_MIN_WINDOW_DAYS}
    hourly = {hour: min(values[2 * hour] + values[2 * hour + 1] for values in complete.values())
              for hour in range(24)}

    # Explicit sheet values and floors retain their existing aggregate meaning.
    def scale(hours: range, total: float) -> None:
        original = sum(hourly[h] for h in hours)
        for h in hours:
            hourly[h] = total * hourly[h] / original if original > 0 else total / len(hours)

    morning = sum(hourly[h] for h in range(7, 10))
    desired_morning = (event.morning_load_override_kwh if event.morning_load_override_kwh is not None
                       else max(morning, event.standby_floor_morning_kwh or 0.0))
    scale(range(7, 10), max(0.0, desired_morning))
    daytime = sum(hourly[h] for h in range(7, 23))
    desired_daytime = (event.daytime_load_override_kwh if event.daytime_load_override_kwh is not None
                       else max(daytime, event.standby_floor_daytime_kwh or 0.0))
    scale(range(10, 23), max(0.0, desired_daytime - max(0.0, desired_morning)))
    return hourly, {"selected": True, "reason": "away_hourly_minimum", "window_days": AWAY_MIN_WINDOW_DAYS,
                    "start_date": start.isoformat(), "end_date": (target - timedelta(days=1)).isoformat(),
                    "complete_days": len(complete), "total_kwh": sum(hourly.values())}
