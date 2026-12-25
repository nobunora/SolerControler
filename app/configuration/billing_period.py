"""Contract billing period shared by tariff tiers, projections, and recalculation bounds."""

from __future__ import annotations

import os
from datetime import date, timedelta


def billing_period_for_target(target_day: date) -> tuple[date, date, int]:
    raw = os.getenv("SOC_MONTHLY_TIER_CLOSE_DAY", os.getenv("DASHBOARD_AGGREGATION_CLOSE_DAY", "14")).strip()
    try:
        close_day = max(1, min(28, int(raw)))
    except ValueError:
        close_day = 14
    if target_day.day <= close_day:
        period_end = target_day.replace(day=close_day)
        period_start = (period_end.replace(day=1) - timedelta(days=1)).replace(day=close_day + 1)
    else:
        next_month = (target_day.replace(day=28) + timedelta(days=4)).replace(day=1)
        period_start = target_day.replace(day=close_day + 1)
        period_end = next_month.replace(day=close_day)
    return period_start, period_end, close_day
