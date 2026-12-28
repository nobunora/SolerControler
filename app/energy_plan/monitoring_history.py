"""Observed forecast days and billing history, independent of CSV month boundaries."""
from __future__ import annotations

import math
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.configuration.data_backend import reject_removed_backend
from app.configuration.billing_period import billing_period_for_target
from app.energy_plan.env_values import _env_float
from app.energy_plan.monthly_projection import (
    _clock_minutes,
    _is_within_window,
    _parse_hhmm,
    previous_billing_period_for_target,
)
from app.parsing.numbers import to_float

FORECAST_HISTORY_DAYS = 7
HISTORY_PAGE_SAMPLES = 48 * 8
MAX_HISTORY_SAMPLES = 48 * 180
MONITORING_FIELDS = {
    "pv": "pv_kwh", "load": "load_kwh", "buy": "buy_kwh", "sell": "sell_kwh",
    "charge": "charge_kwh", "discharge": "discharge_kwh", "soc": "soc_percent",
}
MONITORING_METADATA_FIELDS = (
    "available_at", "ingested_at", "updated_at", "temperature_c", "temperature_source",
    "battery_temperature_c",
)


def night_grid_calibration_evidence(
    rows: list[dict[str, Any]], *, target_date: str, factor: float,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Keep original rows intact and audit a complete previous billing period."""
    if not math.isfinite(factor) or factor <= 0:
        raise ValueError("night-grid meter factor must be finite and positive")
    start, end, _ = previous_billing_period_for_target(date.fromisoformat(target_date))
    period_not_closed = as_of is not None and end >= as_of.date()
    if period_not_closed:
        start, end, _ = previous_billing_period_for_target(start)
    expected_days = (end - start).days + 1
    samples: dict[tuple[date, int, int], float] = {}
    invalid = False
    for row in rows:
        timestamp = row.get("dt")
        if not isinstance(timestamp, datetime) or not start <= timestamp.date() <= end:
            continue
        if not (timestamp.hour < 7 or timestamp.hour == 23):
            continue
        key = (timestamp.date(), timestamp.hour, timestamp.minute)
        value = to_float(row.get("buy"))
        if timestamp.minute not in (0, 30) or key in samples or value is None or not math.isfinite(value) or value < 0:
            invalid = True
            continue
        samples[key] = value
    expected = expected_days * 16
    evidence: dict[str, Any] = {
        "period_start": start.isoformat(), "period_end": end.isoformat(),
        "factor": factor, "sample_count": len(samples), "expected_sample_count": expected,
        "basis": "original_night_grid_import", "raw_kwh": None, "calibrated_kwh": None,
        "previous_period_not_closed": period_not_closed,
        "status": "unavailable",
    }
    if invalid or len(samples) != expected:
        return evidence
    raw = sum(samples.values())
    return {**evidence, "status": "ready", "raw_kwh": raw, "calibrated_kwh": raw * factor}


def recent_forecast_rows(
    rows: list[dict[str, Any]], *, target_date: str, day_count: int = FORECAST_HISTORY_DAYS,
) -> list[dict[str, Any]]:
    # HISTORICAL_FAILURE_LOCK: forecast history is seven observed complete days,
    # not seven calendar days or the newest CSV month. Missing telemetry is not zero.
    # Load training explicitly requests its own bounded window; PV keeps the default.
    if not 1 <= day_count <= MAX_HISTORY_SAMPLES // 48:
        raise ValueError("observed history day count must be between 1 and 180")
    target = date.fromisoformat(target_date)
    by_day: dict[date, dict[datetime, dict[str, Any]]] = {}
    for row in rows:
        timestamp = row.get("dt")
        if isinstance(timestamp, datetime) and timestamp.date() < target:
            by_day.setdefault(timestamp.date(), {})[timestamp] = row
    selected: list[date] = []
    for day in sorted(by_day, reverse=True):
        samples = by_day[day]
        expected = {datetime.combine(day, datetime.min.time()) + timedelta(minutes=30 * slot) for slot in range(48)}
        if set(samples) != expected:
            continue
        if any(to_float(row.get(key)) is None or float(row[key]) < 0 for row in samples.values() for key in ("pv", "load")):
            continue
        selected.append(day)
        if len(selected) == day_count:
            break
    return [by_day[day][timestamp] for day in sorted(selected) for timestamp in sorted(by_day[day])]


def _monitoring_row(raw: dict[str, Any]) -> dict[str, Any]:
    timestamp = datetime.fromisoformat(str(raw["ts"]))
    return {
        "dt": timestamp,
        **{key: to_float(raw.get(field)) for key, field in MONITORING_FIELDS.items()},
        **{key: raw[key] for key in MONITORING_METADATA_FIELDS if raw.get(key) is not None},
    }


def merge_monitoring_rows(stored: list[dict[str, Any]], fresh: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_timestamp = {row["dt"]: row for row in stored}
    for row in fresh:
        previous = by_timestamp.get(row["dt"], {})
        merged = dict(row)
        if previous and all(previous.get(key) == row.get(key) for key in MONITORING_FIELDS):
            for key in MONITORING_METADATA_FIELDS:
                if key in ("temperature_c", "temperature_source", "battery_temperature_c") and any(
                    row.get(field) not in (None, "")
                    for field in ("temperature_c", "temperature_source", "battery_temperature_c")
                ):
                    continue
                if merged.get(key) in (None, "") and previous.get(key) is not None:
                    merged[key] = previous[key]
        # Changed AC/SOC values require a new receipt and temperature provenance.
        # Starting from the fresh row prevents retaining obsolete stored metadata.
        by_timestamp[row["dt"]] = merged
    return [by_timestamp[timestamp] for timestamp in sorted(by_timestamp)]


def load_monitoring_history(*, target_date: str, minimum_complete_days: int = FORECAST_HISTORY_DAYS) -> list[dict[str, Any]]:
    """Read billing periods and bounded older pages for the requested training window."""
    if not FORECAST_HISTORY_DAYS <= minimum_complete_days <= MAX_HISTORY_SAMPLES // 48:
        raise ValueError("monitoring history requires between 7 and 180 complete days")
    reject_removed_backend(os.getenv("DATA_BACKEND", ""))
    target = date.fromisoformat(target_date)
    previous_start, _, _ = previous_billing_period_for_target(target)
    start_ts, end_ts = f"{previous_start}T00:00:00", f"{target_date}T00:00:00"
    rows: list[dict[str, Any]] = []
    if os.getenv("DATA_BACKEND", "").strip().lower() == "firestore":
        from google.cloud import firestore
        from google.cloud.firestore_v1.base_query import FieldFilter
        from app.dashboard.incremental_revisions import open_verified_reads

        client = open_verified_reads(firestore.Client(
            project=os.getenv("FIRESTORE_PROJECT_ID") or None,
            database=os.getenv("FIRESTORE_DATABASE_ID", "(default)"),
        ), "monitoring_history")
        collection = client.collection("monitoring_samples")
        billing_query = collection.where(filter=FieldFilter("ts", ">=", start_ts)).where(filter=FieldFilter("ts", "<", end_ts)).order_by("ts")
        rows = [_monitoring_row(doc.to_dict() or {}) for doc in billing_query.stream()]
        before = start_ts
        scanned = 0
        while len(recent_forecast_rows(rows, target_date=target_date, day_count=minimum_complete_days)) < 48 * minimum_complete_days and scanned < MAX_HISTORY_SAMPLES:
            query = collection.where(filter=FieldFilter("ts", "<", before)).order_by("ts", direction=firestore.Query.DESCENDING).limit(HISTORY_PAGE_SAMPLES)
            page = [_monitoring_row(doc.to_dict() or {}) for doc in query.stream()]
            if not page:
                break
            rows.extend(page)
            scanned += len(page)
            before = min(row["dt"] for row in page).isoformat()
        print(f"[forecast_history] stored_rows={len(rows)} older_samples={scanned}", flush=True)
        return sorted(rows, key=lambda row: row["dt"])
    db_path = Path(os.getenv("DATA_DB_PATH", "artifacts/solar_monitor.db"))
    if not db_path.exists():
        return []
    with sqlite3.connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        table_exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='monitoring_samples'").fetchone()
        if not table_exists:
            return []
        raw_rows = connection.execute("SELECT * FROM monitoring_samples WHERE ts >= ? AND ts < ? ORDER BY ts", (start_ts, end_ts)).fetchall()
        rows = [_monitoring_row(dict(row)) for row in raw_rows]
        if len(recent_forecast_rows(rows, target_date=target_date, day_count=minimum_complete_days)) < 48 * minimum_complete_days:
            older = connection.execute("SELECT * FROM monitoring_samples WHERE ts < ? ORDER BY ts DESC LIMIT ?", (start_ts, MAX_HISTORY_SAMPLES)).fetchall()
            rows.extend(_monitoring_row(dict(row)) for row in older)
    return sorted(rows, key=lambda row: row["dt"])


def validate_current_billing_history(rows: list[dict[str, Any]], *, target_date: str) -> list[str]:
    """Return the current-period days that have no observed daytime purchase."""
    # HISTORICAL_FAILURE_LOCK: a new CSV month must not reset billing-period buy.
    # Missing prior-month days must stop the plan instead of inventing cheap tariffs.
    # 2026-12-26 user-approved: missing days are reported and the plan continues, because
    # they only affect the tariff estimate; cheap tier-1 pricing from an incomplete total
    # is still prevented by missing_billing_days_projection. No saved data depends on this check.
    target = date.fromisoformat(target_date)
    start, _, _ = billing_period_for_target(target)
    day_start = _clock_minutes(_parse_hhmm(os.getenv("NIGHT8_DAY_START_HHMM", "07:00"), default="07:00"))
    day_end = _clock_minutes(_parse_hhmm(os.getenv("NIGHT8_DAY_END_HHMM", "23:00"), default="23:00"))
    observed = set()
    for row in rows:
        timestamp = row.get("dt")
        if isinstance(timestamp, datetime) and start <= timestamp.date() < target and _is_within_window(
            timestamp.hour * 60 + timestamp.minute, start_minute=day_start, end_minute=day_end,
        ):
            buy = to_float(row.get("buy"))
            if buy is not None and buy >= 0:
                observed.add(timestamp.date())
    return [(start + timedelta(days=offset)).isoformat() for offset in range((target - start).days) if start + timedelta(days=offset) not in observed]


def missing_billing_days_projection(
    projection: dict[str, object], *, observed_kwh: object, missing_days: object,
) -> dict[str, object]:
    """欠損日がある請求期間の累積を、安い第1段階として扱わないようにする。

    前の請求期間がそろっていれば、既存の見込み(前期間の実績)が欠けた分を補うので変更しない。
    それもない場合だけ、段階を判定しないときの既定単価と同じ第2段階から計算する。
    欠けた日の買電量は推測しない。
    """
    if not missing_days or projection.get("source") != "previous_billing_period_incomplete":
        return projection
    tier1_upper_kwh = _env_float("NIGHT8_DAY_TIER1_UPPER_KWH", 90.0)
    return {**projection, "kwh": round(max(0.0, tier1_upper_kwh - (to_float(observed_kwh) or 0.0)), 4),
            "source": "tier2_floor_for_missing_billing_days"}
