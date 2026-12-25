"""請求計算・充電計画・ダッシュボードで共有する、適用日付きの電気料金単価。"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

# 親プロセスが、より新しい単価表を子プロセスへ渡すための変数。
TARIFF_SCHEDULE_ENV = "ELECTRICITY_TARIFF_SCHEDULE"
RATE_FIELDS = ("day_tier1_yen", "day_tier2_yen", "day_tier3_yen", "night_yen")


@dataclass(frozen=True)
class ElectricityRates:
    """``effective_from`` から次の改定までの税込単価（円/kWh）。"""

    effective_from: str
    day_tier1_yen: float
    day_tier2_yen: float
    day_tier3_yen: float
    night_yen: float
    # 改定後の請求書にまだ印字がなく、前の単価を引き継いでいる項目。
    unconfirmed: tuple[str, ...] = ()


TariffSchedule = tuple[ElectricityRates, ...]

# 出典: TEPCO 請求明細。先頭の単価は、それより前の日付にも使う。
BUNDLED_TARIFF_SCHEDULE: TariffSchedule = (
    ElectricityRates("2024-11-15", 31.80, 39.10, 43.62, 28.85),
    # 2026年11月請求は3段目に達しておらず、改定後の3段単価はまだ確認できていない。
    ElectricityRates("2026-11-01", 31.85, 39.15, 43.62, 28.90, unconfirmed=("day_tier3_yen",)),
)


def validate_schedule(schedule: TariffSchedule) -> TariffSchedule:
    """誤った料金計算につながる単価表を、黙って使わずに拒否する。"""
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
    """指定日（ISO形式）に有効な単価を返す。最初の適用日より前は先頭の単価を使う。"""
    entries = current_tariff_schedule() if schedule is None else schedule
    applicable = [rates for rates in entries if rates.effective_from <= day]
    return applicable[-1] if applicable else entries[0]
