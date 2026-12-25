"""Dated unit prices of the electricity contract, shared by billing, planning, and the dashboard."""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

# A parent process hands a newer schedule to its children through this variable.
TARIFF_SCHEDULE_ENV = "ELECTRICITY_TARIFF_SCHEDULE"
RATE_FIELDS = ("day_tier1_yen", "day_tier2_yen", "day_tier3_yen", "night_yen")


@dataclass(frozen=True)
class ElectricityRates:
    """Tax-included yen per kWh from ``effective_from`` until the next entry."""

    effective_from: str
    day_tier1_yen: float
    day_tier2_yen: float
    day_tier3_yen: float
    night_yen: float
    # Prices carried over because no bill has printed them since the revision.
    unconfirmed: tuple[str, ...] = ()


TariffSchedule = tuple[ElectricityRates, ...]

# Source: TEPCO bill details. The first entry also covers every earlier date.
BUNDLED_TARIFF_SCHEDULE: TariffSchedule = (
    ElectricityRates("2024-11-15", 31.80, 39.10, 43.62, 28.85),
    # The November 2026 bill never reached tier 3, so its revised price is not known yet.
    ElectricityRates("2026-11-01", 31.85, 39.15, 43.62, 28.90, unconfirmed=("day_tier3_yen",)),
)


def validate_schedule(schedule: TariffSchedule) -> TariffSchedule:
    """Reject schedules that could misprice energy instead of silently using them."""
    if not schedule:
        raise ValueError("electricity tariff schedule is empty")
    starts = [date.fromisoformat(rates.effective_from) for rates in schedule]
    if starts != sorted(set(starts)):
        raise ValueError("electricity tariff dates must be unique and increasing")
    for rates in schedule:
        values = [getattr(rates, name) for name in RATE_FIELDS]
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0
               for value in values):
            raise ValueError("electricity prices must be positive finite numbers")
        if not values[0] <= values[1] <= values[2]:
            raise ValueError("daytime tier prices must not decrease")
        if not set(rates.unconfirmed) <= set(RATE_FIELDS):
            raise ValueError("unknown unconfirmed electricity price")
    return schedule


def schedule_to_rows(schedule: TariffSchedule) -> list[dict[str, Any]]:
    return [{**asdict(rates), "unconfirmed": list(rates.unconfirmed)} for rates in schedule]


def schedule_from_rows(rows: list[dict[str, Any]]) -> TariffSchedule:
    return validate_schedule(tuple(
        ElectricityRates(**{**row, "unconfirmed": tuple(row.get("unconfirmed", ()))}) for row in rows
    ))


def current_tariff_schedule() -> TariffSchedule:
    raw = os.getenv(TARIFF_SCHEDULE_ENV, "").strip()
    return schedule_from_rows(json.loads(raw)) if raw else BUNDLED_TARIFF_SCHEDULE


def rates_on(day: str, schedule: TariffSchedule | None = None) -> ElectricityRates:
    """Return the prices in force on an ISO date; dates before the first entry use the first entry."""
    entries = current_tariff_schedule() if schedule is None else schedule
    applicable = [rates for rates in entries if rates.effective_from <= day]
    return applicable[-1] if applicable else entries[0]
