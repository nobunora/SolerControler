from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from app.dashboard.incremental_revisions import open_verified_reads
from app.dashboard.revision_full_check import rewriting_old_sources
from app.operations import sqlite as sqlite_ops
from app.operations.firestore import open_firestore


TABLE_SPECS: dict[str, dict[str, Any]] = {
    "monitoring_samples": {
        "key_cols": ("ts",),
        "columns": (
            "ts",
            "pv_kwh",
            "load_kwh",
            "sell_kwh",
            "buy_kwh",
            "charge_kwh",
            "discharge_kwh",
            "soc_percent",
            "source_csv",
            "ingested_at",
        ),
    },
    "sunshine_daily": {
        "key_cols": ("date",),
        "columns": (
            "date",
            "forecast_hours",
            "actual_hours",
            "forecast_temp_c",
            "actual_temp_c",
            "forecast_weather_code",
            "actual_weather_code",
            "forecast_precipitation_sum_mm",
            "forecast_precipitation_probability_mean",
            "actual_precipitation_sum_mm",
            "forecast_shortwave_radiation_sum_mj_m2",
            "actual_shortwave_radiation_sum_mj_m2",
            "forecast_pv_total_kwh",
            "forecast_pv_morning_kwh",
            "forecast_pv_midday_kwh",
            "forecast_pv_evening_kwh",
            "forecast_pv_calibration_factor",
            "source",
            "updated_at",
        ),
    },
    "settings_events": {
        "key_cols": ("event_id",),
        "columns": (
            "event_id",
            "run_id",
            "slot",
            "profile",
            "status",
            "changed_fields_json",
            "detail_json",
            "source_doc_id",
            "recorded_at",
        ),
    },
    "cost_daily": {
        "key_cols": ("date",),
        "columns": ("date", "self_consumption_kwh", "savings_yen", "cumulative_kwh", "cumulative_yen", "updated_at"),
    },
    "battery_daily_metrics": {
        "key_cols": ("date",),
        "columns": (
            "date",
            "setting_soc_target_percent",
            "night_charge_kwh",
            "pv_charge_end_soc_percent",
            "pv_charge_end_at",
            "end_of_day_soc_percent",
            "settings_run_id",
            "source_doc_id",
            "source_status",
            "source_profile",
            "plan_quality_status",
            "plan_should_apply",
            "updated_at",
        ),
    },
    "dashboard_daily_metrics": {
        "key_cols": ("date",),
        "columns": (
            "date",
            "actual_pv_kwh",
            "actual_load_kwh",
            "buy_kwh",
            "sell_kwh",
            "charge_kwh",
            "discharge_kwh",
            "day_buy_kwh",
            "night_buy_kwh",
            "review_night_charge_kwh",
            "morning_soc_percent",
            "soc_min_percent",
            "soc_max_percent",
            "day_soc_max_percent",
            "sample_count",
            "first_sample_at",
            "latest_sample_at",
            "updated_at",
        ),
    },
    "model_parameters": {
        "key_cols": ("name",),
        "columns": ("name", "mean_value", "variance", "sample_count", "hit_rate", "updated_at"),
    },
    "pipeline_runs": {
        "key_cols": ("run_key",),
        "columns": ("run_key", "slot", "csv_run_id", "settings_run_id", "csv_rows_upserted", "recorded_at"),
    },
    "forecast_hourly": {
        # HISTORICAL_FAILURE_LOCK: synchronize original run identity with values;
        # validation/storage replicas must not lose the selected forecast vintage.
        "key_cols": ("date", "hour"),
        "columns": (
            "date",
            "hour",
            "forecast_pv_kwh",
            "forecast_load_kwh",
            "forecast_charge_kwh",
            "forecast_soc_percent",
            "forecast_grid_charge_kwh",
            "forecast_weather_code",
            "forecast_precipitation_mm",
            "forecast_precipitation_probability",
            "forecast_cloud_cover",
            "forecast_shortwave_radiation_w_m2",
            "forecast_temp_c",
            "forecast_relative_humidity_percent",
            "forecast_dew_point_c",
            "forecast_wind_speed_10m",
            "forecast_run_id",
            "forecast_issued_at",
            "source",
            "is_reconstructed",
            "forecast_reconstruction_id",
            "forecast_reconstructed_at",
            "forecast_reconstruction_model_version",
            "forecast_reconstruction_basis",
            "updated_at",
        ),
    },
}

JSON_TEXT_COLUMNS = {
    "settings_events": {"changed_fields_json", "detail_json"},
}


class _SyncDocument:
    """Small adapter for normalized dashboard-read rows during Firestore sync."""

    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row
        self.id = f"{row.get('date', '')}-{row.get('hour', '')}"

    def to_dict(self) -> dict[str, Any]:
        return dict(self._row)


def _json_text(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def _parse_json_text(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    text = str(value).strip()
    if not text:
        return text
    if text[0] not in "[{":
        return text
    try:
        return json.loads(text)
    except Exception:
        return text


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _row_value(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    if key in {"hour"}:
        return _as_int(value)
    if (
        key.endswith("_kwh")
        or key.endswith("_percent")
        or key.endswith("_yen")
        or key.endswith("_hours")
        or key.endswith("_temp_c")
        or key.endswith("_mm")
        or key.endswith("_probability")
        or key.endswith("_cover")
        or key.endswith("_w_m2")
    ):
        return _as_float(value)
    if key in {"sample_count", "csv_rows_upserted", "forecast_weather_code", "actual_weather_code"}:
        return _as_int(value)
    if key in JSON_TEXT_COLUMNS.get("settings_events", set()):
        return _json_text(value)
    return value


def _sqlite_path(sqlite_path: Path | None) -> Path:
    if sqlite_path is not None:
        return sqlite_path
    return Path(os.getenv("DATA_DB_PATH", "artifacts/solar_monitor.db"))


def _open_firestore_client(*, project_id: str | None, database_id: str) -> Any:
    if project_id:
        from google.cloud import firestore

        return firestore.Client(project=project_id, database=database_id)
    return open_firestore()


def _clear_tables(conn: sqlite3.Connection, table_names: list[str]) -> None:
    for table in table_names:
        conn.execute(f"DELETE FROM {table}")


def _storage_row(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """元データ1件をSQLiteの列へ変換する。追加と更新の両方で使う。"""
    values = {column: _row_value(row, column) for column in TABLE_SPECS[table]["columns"] if column != "event_id"}
    if table == "settings_events":
        values["source_doc_id"] = row.get("source_doc_id") or row.get("event_id")
    if table == "forecast_hourly":
        for column in ("forecast_dew_point_c", "forecast_wind_speed_10m"):
            values[column] = _as_float(row.get(column))
        reconstructed = row.get("is_reconstructed")
        values["is_reconstructed"] = int(reconstructed) if isinstance(reconstructed, bool) else None
        values["updated_at"] = (
            row.get("updated_at") or row.get("forecast_reconstructed_at") or row.get("forecast_issued_at")
        )
    return values


def _insert_sqlite_row(
    conn: sqlite3.Connection, table: str, row: dict[str, Any], *, conflict_clause: str = "",
) -> None:
    values = _storage_row(table, row)
    placeholders = ", ".join(["?"] * len(values))
    conn.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({placeholders}) {conflict_clause}",
        list(values.values()),
    )


def _sqlite_upsert_row(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    if table == "settings_events":
        # event_id はSQLiteが採番するため、ここではイベントを追加するだけにする。
        doc_id = str(row.get("source_doc_id") or row.get("event_id") or "").strip()
        if doc_id:
            _insert_sqlite_row(conn, table, {**row, "source_doc_id": doc_id})
        return
    key_cols = TABLE_SPECS[table]["key_cols"]
    updates = ", ".join(f"{column}=excluded.{column}" for column in TABLE_SPECS[table]["columns"] if column not in key_cols)
    _insert_sqlite_row(
        conn, table, row, conflict_clause=f"ON CONFLICT({', '.join(key_cols)}) DO UPDATE SET {updates}",
    )


def sync_firestore_to_sqlite(*, sqlite_path: Path | None = None, project_id: str | None = None, database_id: str = "(default)") -> dict[str, int]:
    path = _sqlite_path(sqlite_path)
    # 検証用の写し。過去の全件を毎回読み直さず、本番の照合結果へ差分だけを加える(保存はしない)。
    client = open_verified_reads(_open_firestore_client(project_id=project_id, database_id=database_id),
                                 "validation_sync", allow_full_read=True, seconds=180.0)
    conn = sqlite_ops.open_db(path)
    sqlite_ops.ensure_schema(conn)
    counts: dict[str, int] = {}
    try:
        with conn:
            # Local validation read model only; deliberately absent from
            # TABLE_SPECS so it can never be written back as a primary forecast.
            conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_retained_night_forecasts (
                date TEXT NOT NULL, hour INTEGER NOT NULL, detail_json TEXT NOT NULL,
                PRIMARY KEY(date, hour))""")
            conn.execute("DELETE FROM dashboard_retained_night_forecasts")
            _clear_tables(conn, list(TABLE_SPECS.keys()))
            for table_name in TABLE_SPECS:
                if table_name == "settings_events":
                    docs = client.collection(table_name).order_by("recorded_at").stream()
                elif table_name == "forecast_hourly":
                    from app.dashboard.history_reconstruction import (
                        firestore_forecast_hourly_with_reconstruction,
                    )

                    rows = firestore_forecast_hourly_with_reconstruction(
                        client,
                        start_date="0001-01-01",
                        end_date_iso="9998-12-31",
                    )
                    # The dashboard also returns actual-only hours. Their saved
                    # monitoring evidence belongs in monitoring_samples, not in
                    # forecast storage with a fabricated generation timestamp.
                    docs = (_SyncDocument(row) for row in rows if
                            row.get("source") or row.get("forecast_run_id")
                            or row.get("forecast_reconstruction_id") or row.get("updated_at")
                            or any(row.get(field) is not None for field in
                                   ("forecast_pv_kwh", "forecast_load_kwh", "forecast_charge_kwh")))
                else:
                    docs = client.collection(table_name).stream()
                count = 0
                for doc in docs:
                    row = dict(doc.to_dict() or {})
                    if table_name == "settings_events":
                        row.setdefault("event_id", doc.id)
                        row.setdefault("source_doc_id", doc.id)
                    elif table_name == "forecast_hourly":
                        row.setdefault("date", row.get("date") or doc.id[:10])
                        if row.get("hour") is None and isinstance(doc.id, str) and "-" in doc.id:
                            try:
                                row["hour"] = int(doc.id.rsplit("-", 1)[-1])
                            except ValueError:
                                pass
                    else:
                        key_cols = TABLE_SPECS[table_name]["key_cols"]
                        if len(key_cols) == 1:
                            row.setdefault(key_cols[0], doc.id)
                    _insert_sqlite_row(conn, table_name, row)
                    if table_name == "forecast_hourly":
                        retained = {key: value for key, value in row.items() if key.startswith("retained_forecast_")}
                        if retained:
                            conn.execute("INSERT INTO dashboard_retained_night_forecasts VALUES (?, ?, ?)",
                                         (row["date"], row["hour"], json.dumps(retained, allow_nan=False)))
                    count += 1
                counts[table_name] = count
    finally:
        conn.close()
    return counts


def sync_sqlite_to_firestore(*, sqlite_path: Path | None = None, project_id: str | None = None, database_id: str = "(default)") -> dict[str, int]:
    path = _sqlite_path(sqlite_path)
    if not path.exists():
        raise FileNotFoundError(f"sqlite not found: {path}")
    client = _open_firestore_client(project_id=project_id, database_id=database_id)
    conn = sqlite_ops.open_db(path)
    sqlite_ops.ensure_schema(conn)
    counts: dict[str, int] = {}
    try:
        # 保存済みの古い更新時刻のまま書き戻すため、差分では見つけられない。
        with conn, rewriting_old_sources(client, "sync_sqlite_to_firestore"):
            for table_name, spec in TABLE_SPECS.items():
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table_name}").fetchall()]
                batch = client.batch()
                batch_count = 0
                count = 0
                for row in rows:
                    if table_name == "forecast_hourly" and row.get("is_reconstructed"):
                        continue
                    if table_name == "settings_events":
                        doc_id = str(row.get("source_doc_id") or row.get("event_id") or "").strip()
                        if not doc_id:
                            continue
                        payload = {
                            "event_id": doc_id,
                            "run_id": row.get("run_id"),
                            "slot": row.get("slot"),
                            "profile": row.get("profile"),
                            "status": row.get("status"),
                            "changed_fields_json": _parse_json_text(row.get("changed_fields_json")),
                            "detail_json": _parse_json_text(row.get("detail_json")),
                            "source_doc_id": doc_id,
                            "recorded_at": row.get("recorded_at"),
                        }
                    else:
                        doc_id = str(row.get(spec["key_cols"][0]) if len(spec["key_cols"]) == 1 else "-".join(str(row.get(k)) for k in spec["key_cols"]))
                        payload = {}
                        for col in spec["columns"]:
                            if col == "event_id":
                                continue
                            if col in {"changed_fields_json", "detail_json"}:
                                payload[col] = _parse_json_text(row.get(col))
                            else:
                                payload[col] = row.get(col)
                    ref = client.collection(table_name).document(doc_id)
                    batch.set(ref, payload, merge=True)
                    batch_count += 1
                    count += 1
                    if batch_count >= 450:
                        batch.commit()
                        batch = client.batch()
                        batch_count = 0
                if batch_count > 0:
                    batch.commit()
                counts[table_name] = count
    finally:
        conn.close()
    return counts
