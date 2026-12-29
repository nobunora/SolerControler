"""気温の近い夜の実績から、計画に使う夜間充電の速さを推定する。"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

from app.parsing.numbers import to_float

LOOKBACK_DAYS = 90
MIN_NIGHTS = 5
MIN_INTERVALS = 3
# 30分で0.9kWh以上なら、低温時の遅い充電(約1.04kWh)も含めて連続充電中とみなす。
MIN_INTERVAL_CHARGE_KWH = 0.9
# 満充電の手前では自然に遅くなるため、速さの実績に含めない。
TAPER_SOC_PERCENT = 95.0
TEMPERATURE_WIDTH_C = 1.5
RECENCY_DAYS = 30.0
SOURCE = "temperature-matched-night-charge-rate"


def _nightly_rates(rows: Iterable[Mapping[str, Any]], *, target: date) -> tuple[dict[date, float], int]:
    """夜ごとの平均の速さ(%/時)と、使った30分区間の数を返す。"""
    ordered = sorted((row for row in rows if isinstance(row.get("dt"), datetime)), key=lambda row: row["dt"])
    samples: dict[date, list[float]] = {}
    for previous, row in zip(ordered, ordered[1:]):
        stamp = row["dt"]
        if stamp - previous["dt"] != timedelta(minutes=30):
            continue
        if not 2 <= previous["dt"].hour < 7 or not 0 < (target - stamp.date()).days <= LOOKBACK_DAYS:
            continue
        before, after, charge = (to_float(value) for value in (previous.get("soc"), row.get("soc"), row.get("charge")))
        if before is None or after is None or charge is None or not all(map(math.isfinite, (before, after, charge))):
            continue
        if charge >= MIN_INTERVAL_CHARGE_KWH and before < after <= TAPER_SOC_PERCENT:
            samples.setdefault(stamp.date(), []).append((after - before) * 2.0)
    used = {day: values for day, values in samples.items() if len(values) >= MIN_INTERVALS}
    return {day: sum(values) / len(values) for day, values in used.items()}, sum(map(len, used.values()))


def estimate_night_charge_rate(
    *, rows: Iterable[Mapping[str, Any]], weather_rows: Iterable[Mapping[str, Any]],
    forecast: Mapping[str, Any], target_date: str,
) -> dict[str, float | int | str] | None:
    """電池は冷えると遅く充電する。前日と当日の平均気温が近い夜を重くみる。

    気温か実績が足りなければNoneを返し、呼び出し側は従来の推定を使う。
    """
    target = date.fromisoformat(target_date)
    observed: dict[date, float] = {}
    for weather in weather_rows:
        temperature = to_float(weather.get("temp"))
        try:
            day = date.fromisoformat(str(weather.get("date"))[:10])
        except ValueError:
            continue
        if temperature is not None and math.isfinite(temperature) and day < target:
            observed[day] = temperature
    today = to_float(forecast.get("temp_c"))
    if today is None or not math.isfinite(today):
        return None
    # 前日の観測がまだ届いていなければ、当日の予報だけで比べる。
    expected = (today + observed.get(target - timedelta(days=1), today)) / 2
    rates, interval_count = _nightly_rates(rows, target=target)
    scored: list[tuple[float, float]] = []
    for day, rate in rates.items():
        previous, current = observed.get(day - timedelta(days=1)), observed.get(day)
        if previous is None or current is None:
            continue
        distance = ((previous + current) / 2 - expected) / TEMPERATURE_WIDTH_C
        scored.append((-distance * distance / 2 - (target - day).days / RECENCY_DAYS, rate))
    if len(scored) < MIN_NIGHTS:
        return None
    # 経験のない寒さでも重みが0にならないよう、最も近い夜を1として比べる。
    best = max(score for score, _ in scored)
    weights = [math.exp(score - best) for score, _ in scored]
    value = sum(weight * rate for weight, (_, rate) in zip(weights, scored)) / sum(weights)
    return {
        "percent_per_hour": value, "raw_percent_per_hour": value,
        "sample_count": len(scored), "interval_sample_count": interval_count,
        "lookback_days": LOOKBACK_DAYS, "sample_min_charge_kwh": MIN_INTERVAL_CHARGE_KWH,
        "temperature_c": expected, "source": SOURCE,
    }
