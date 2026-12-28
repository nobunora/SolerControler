"""蓄電池の容量を、満充電から空まで実際に取り出せた電力量で測る。

2026-12-28の実測分析に基づく。計画に使う容量(直近7日の充放電から推定)は毎日動くため、
劣化の判定には使わない。係数で計算した劣化を、すでに劣化した実測容量から引くこともしない。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from app.parsing.numbers import to_float

# 使い始め(2026-04)の実測8.30kWhと、同容量機のカタログの初期実効容量8.3kWhが一致した。
INITIAL_CAPACITY_KWH = 8.3
# 外気温1℃あたりの変化。季節の差を劣化と読まないよう、月ごとの値を20℃にそろえる。
CAPACITY_CHANGE_PER_DEG = 0.0009
REFERENCE_TEMPERATURE_C = 20.0

FULL_SOC_PERCENT = 100.0
EMPTY_SOC_PERCENT = 1.0
# 途中で充電が混ざると取り出した量が分からなくなる。少量なら、残る割合を掛けて差し引く。
MAX_CHARGE_DURING_DISCHARGE_KWH = 0.25
STORED_SHARE_OF_CHARGE = 0.9
# 空と表示された後も少し放電が続く。止まるまで、または4時間分を足す。
IDLE_KWH = 0.03
TAIL_SLOTS = 8
SLOT = timedelta(minutes=30)

CURRENT_SAMPLES = 10
MIN_CURRENT_SAMPLES = 3
MIN_CYCLE_DAYS = 7
DAYS_PER_MONTH = 365.25 / 12
END_OF_LIFE_RATIO = 0.8


# 記録時刻、充電量、放電量、残量(%)。
Reading = tuple[datetime, float, float, float]


def _reading(row: Mapping[str, Any]) -> Reading | None:
    values = [None if isinstance(row.get(key), bool) else to_float(row.get(key))
              for key in ("charge_kwh", "discharge_kwh", "soc_percent")]
    charge, discharge, soc = values
    if charge is None or discharge is None or soc is None or charge < 0 or discharge < 0:
        return None
    try:
        return datetime.fromisoformat(str(row.get("ts"))).replace(tzinfo=None), charge, discharge, soc
    except ValueError:
        return None


def _readings_by_day(rows: Iterable[Mapping[str, Any]]) -> dict[date, list[Reading]]:
    by_day: dict[date, list[Reading]] = {}
    for reading in sorted(reading for row in rows if (reading := _reading(row)) is not None):
        by_day.setdefault(reading[0].date(), []).append(reading)
    return by_day


def full_discharge_by_date(rows: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """30分値から、満充電から空まで使い切った回を探し、空になった日ごとに取り出せた量を返す。

    値の欠けや時刻の飛びをまたぐ回、放電が止まる前に記録が終わる回は、少なく測るので数えない。
    どの日の値も前日と当日の記録だけで決める。渡した期間の長さで値が変わらない。
    """
    by_day = _readings_by_day(rows)
    result: dict[str, float] = {}
    for day, readings in by_day.items():
        value = _full_discharge(day, [*by_day.get(day - timedelta(days=1), []), *readings])
        if value is not None:
            result[day.isoformat()] = value
    return result


def discharge_began_previous_day(rows: Iterable[Mapping[str, Any]], day: str) -> bool:
    """この日に空になった放電が、前日から続いているか。渡した記録より前を読む必要があるかの判定に使う。"""
    readings = [reading for items in _readings_by_day(rows).values() for reading in items
                if reading[0].date() <= date.fromisoformat(day)]
    for previous, current in zip(readings, readings[1:]):
        if previous[3] >= FULL_SOC_PERCENT:
            return False
        if current[0].date().isoformat() == day and previous[3] > EMPTY_SOC_PERCENT >= current[3]:
            return True
    return False


def _full_discharge(day: date, readings: list[Reading]) -> float | None:
    result: float | None = None
    for start in range(len(readings) - 1):
        if readings[start][3] < FULL_SOC_PERCENT or readings[start + 1][3] >= FULL_SOC_PERCENT:
            continue
        discharged = charged = 0.0
        emptied: int | None = None
        for index in range(start + 1, len(readings)):
            at, charge, discharge, soc = readings[index]
            if at - readings[index - 1][0] != SLOT or soc >= FULL_SOC_PERCENT:
                break
            if emptied is None:
                if soc > EMPTY_SOC_PERCENT:
                    discharged += discharge
                    charged += charge
                    if charged > MAX_CHARGE_DURING_DISCHARGE_KWH:
                        break
                    continue
                emptied = index
            if charge < IDLE_KWH:
                discharged += discharge
            if charge >= IDLE_KWH or discharge < IDLE_KWH or index - emptied == TAIL_SLOTS - 1:
                if readings[emptied][0].date() == day:
                    result = discharged - charged * STORED_SHARE_OF_CHARGE
                break
    return result


def _at_reference_temperature(kwh: float, temperature_c: float | None) -> float:
    if temperature_c is None:
        return kwh
    return kwh - INITIAL_CAPACITY_KWH * CAPACITY_CHANGE_PER_DEG * (temperature_c - REFERENCE_TEMPERATURE_C)


def _eighty_percent_year(capacity_kwh: float, measured_on: date, since: date) -> int | None:
    lost = INITIAL_CAPACITY_KWH - capacity_kwh
    elapsed = (measured_on - since).days
    if lost <= 0 or elapsed <= 0:
        return None
    remaining = max(0.0, capacity_kwh - INITIAL_CAPACITY_KWH * END_OF_LIFE_RATIO)
    days = remaining / (lost / elapsed)
    return (measured_on + timedelta(days=days)).year if days < 365 * 100 else None


def battery_health(flow_rows: Iterable[Mapping[str, Any]], temperatures_c: Mapping[str, float]) -> dict[str, Any]:
    """使い始めからの日別値をまとめる。全履歴を渡す。表示期間には依存しない。"""
    rows = sorted((row for row in flow_rows if row.get("date")), key=lambda row: str(row["date"]))
    charge = {str(row["date"]): value for row in rows if (value := to_float(row.get("charge_kwh"))) is not None}
    discharge = {str(row["date"]): value for row in rows if (value := to_float(row.get("discharge_kwh"))) is not None}
    observed = sorted(charge.keys() | discharge.keys())
    if not observed:
        return {}
    first, last = date.fromisoformat(observed[0]), date.fromisoformat(observed[-1])
    days = (last - first).days + 1
    cycles = sum(discharge.values()) / INITIAL_CAPACITY_KWH
    samples = [(str(row["date"]), _at_reference_temperature(value, temperatures_c.get(str(row["date"]))))
               for row in rows if (value := to_float(row.get("full_discharge_kwh"))) is not None and value > 0]
    by_month: dict[str, list[float]] = {}
    for day, value in samples:
        by_month.setdefault(day[:7], []).append(value)
    months = []
    cursor = first.replace(day=1)
    while cursor <= last:
        values = by_month.get(cursor.isoformat()[:7], [])
        months.append({"month": cursor.isoformat()[:7], "samples": len(values),
                       "capacity_kwh": round(median(values), 3) if values else None})
        cursor = (cursor + timedelta(days=32)).replace(day=1)
    health: dict[str, Any] = {
        "initial_capacity_kwh": INITIAL_CAPACITY_KWH,
        "capacity_change_per_deg": CAPACITY_CHANGE_PER_DEG,
        "observed_from": observed[0], "observed_to": observed[-1], "total_days": days,
        "charge_kwh": round(sum(charge.values()), 1) if charge else None, "charge_days": len(charge),
        "discharge_kwh": round(sum(discharge.values()), 1) if discharge else None, "discharge_days": len(discharge),
        "equivalent_cycles": round(cycles, 1) if discharge else None,
        "monthly_cycles": round(cycles / (days / DAYS_PER_MONTH), 1) if discharge and days >= MIN_CYCLE_DAYS else None,
        "capacity_kwh": None, "capacity_samples": 0, "fade_per_cycle": None, "eighty_percent_year": None,
        "months": months,
    }
    current = samples[-CURRENT_SAMPLES:]
    if len(current) >= MIN_CURRENT_SAMPLES:
        capacity = median(value for _, value in current)
        health.update(
            capacity_kwh=round(capacity, 3), capacity_samples=len(current),
            capacity_from=current[0][0], capacity_to=current[-1][0],
            fade_per_cycle=max(0.0, 1 - capacity / INITIAL_CAPACITY_KWH) / cycles if cycles > 0 else None,
            eighty_percent_year=_eighty_percent_year(capacity, date.fromisoformat(current[len(current) // 2][0]), first))
    return health
