from pathlib import Path
import json
from itertools import permutations

import pytest

from app.dashboard.data import (
    DashboardRawData,
    _billing_usage_summary,
    _build_energy_daily,
    _merge_latest_plan_into_schedule,
    _build_dashboard_slice,
    _build_slice_from_query_snapshot,
    _get_global_bounds_firestore,
    _load_firestore_slice,
    _daily_metric_is_complete,
    _empty_dashboard_slice,
    _review_candidate_dates,
    clear_dashboard_cache,
    load_dashboard_slice,
)
from app.dashboard.schedule import _build_latest_schedule_from_events, _default_latest_schedule, _select_schedule_event
from app.dashboard.repositories import DashboardLoadRequest, DashboardQuerySnapshot
from app.runtime.night_soc_time_contract import FORCED_MONITOR_CUTOFF
from app.dashboard.sqlite_repository import load_sqlite_query_snapshot
from app.dashboard.warnings import build_dashboard_warnings as _build_dashboard_warnings
from app.dashboard.service import merge_forecast_hourly_actuals
from app.dashboard.firestore_repository import (
    _firestore_forecast_hourly_between,
    _firestore_monitoring_daily,
)
from app.operations_db import ensure_schema, open_db


@pytest.fixture(autouse=True)
def _use_sqlite_backend_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep SQLite unit tests isolated from the caller's production environment."""
    monkeypatch.setenv("DATA_BACKEND", "sqlite")


def test_default_schedule_uses_current_forced_monitor_cutoff_not_retired_environment_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADJUST03_FORCE_MONITOR_CUTOFF_HHMM", "02:00")

    schedule = _default_latest_schedule()

    assert schedule["charge_end_time"] == FORCED_MONITOR_CUTOFF.strftime("%H:%M")


def test_dashboard_slice_includes_energy_daily(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO sunshine_daily(date, forecast_pv_total_kwh, source, updated_at)
            VALUES ('2026-05-02', 5.7, 'test', '2026-05-02T00:00:00')
            """
        )
        conn.executemany(
            """
            INSERT INTO monitoring_samples(ts, pv_kwh, load_kwh, ingested_at)
            VALUES (?, ?, ?, '2026-05-02T00:00:00')
            """,
            [
                ("2026-05-01T07:00:00", 1.0, 0.8),
                ("2026-05-01T07:30:00", 1.0, 1.2),
                ("2026-05-02T07:00:00", 2.0, 1.5),
                ("2026-05-02T07:30:00", 3.0, 2.5),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-05-02", window_days=2, include_static=True)
    row = next(x for x in sliced.data.energy_daily if x["date"] == "2026-05-02")

    assert row["forecast_pv_kwh"] == pytest.approx(5.7)
    assert row["actual_pv_kwh"] == pytest.approx(5.0)
    assert row["forecast_load_kwh"] == pytest.approx(2.0)
    assert row["actual_load_kwh"] == pytest.approx(4.0)


def test_empty_dashboard_slice_preserves_requested_window_and_global_bounds() -> None:
    sliced = _empty_dashboard_slice(
        window_days=14,
        schedule={"source": "test"},
        global_oldest="2026-06-01",
        global_newest="2026-06-14",
    )

    assert sliced.data.latest_schedule == {"source": "test"}
    assert sliced.data.pv_daily == []
    assert sliced.meta == {
        "window_days": 14,
        "oldest_loaded_date": None,
        "newest_loaded_date": None,
        "global_oldest_date": "2026-06-01",
        "global_newest_date": "2026-06-14",
        "has_more_before": False,
    }


def test_dashboard_query_snapshot_keeps_backend_rows_separate_from_derived_values() -> None:
    snapshot = DashboardQuerySnapshot(
        resolved_end_date="2026-06-02",
        global_oldest_date="2026-06-01",
        global_newest_date="2026-06-02",
        pv_daily=[{"date": "2026-06-02"}],
        cost_daily=[],
        battery_daily=[],
        forecast_hourly=[],
        monitoring_daily=[],
        battery_flow_daily=[],
        all_cost_daily=[],
        model_parameters=[],
        settings_events=[],
        latest_battery=None,
    )

    assert snapshot.resolved_end_date == "2026-06-02"
    assert snapshot.pv_daily == [{"date": "2026-06-02"}]
    assert snapshot.all_cost_daily == []


def test_sqlite_query_snapshot_keeps_backend_rows_before_dashboard_assembly(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT INTO sunshine_daily(date, forecast_pv_total_kwh, source, updated_at)
            VALUES (?, ?, 'test', '2026-06-02T00:00:00')
            """,
            [("2026-06-01", 4.0), ("2026-06-02", 5.0)],
        )
        conn.commit()
    finally:
        conn.close()

    snapshot = load_sqlite_query_snapshot(
        db_path,
        DashboardLoadRequest(end_date="2026-06-02", window_days=1, include_static=False),
    )

    assert snapshot.resolved_end_date == "2026-06-02"
    assert snapshot.pv_daily == [
        {
            "date": "2026-06-02",
            "forecast_temp_c": None,
            "actual_temp_c": None,
            "forecast_pv_total_kwh": 5.0,
            "forecast_pv_morning_kwh": None,
            "forecast_pv_midday_kwh": None,
            "forecast_pv_evening_kwh": None,
            "forecast_pv_calibration_factor": None,
        }
    ]
    assert snapshot.all_cost_daily == []
    assert snapshot.model_parameters == []
    assert snapshot.settings_events == []
    assert snapshot.latest_battery is None


def test_query_snapshot_assembler_matches_characterized_sqlite_slice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.dashboard.data._today_jst_iso", lambda: "2026-06-02")
    monkeypatch.setattr("app.dashboard.data._read_latest_pv_forecast_diagnostics", lambda: {})
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO sunshine_daily(date, forecast_pv_total_kwh, source, updated_at)
            VALUES ('2026-06-02', 5.0, 'test', '2026-06-02T00:00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    request = DashboardLoadRequest(end_date="2026-06-02", window_days=1, include_static=True)
    snapshot = load_sqlite_query_snapshot(db_path, request)
    assembled = _build_slice_from_query_snapshot(
        snapshot,
        window_days=request.window_days,
        include_static=request.include_static,
    )
    existing = load_dashboard_slice(db_path, end_date=request.end_date, window_days=1, include_static=True)

    assert assembled == existing


def test_sqlite_dashboard_slice_contract_keeps_pagination_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Freeze the adapter boundary before moving SQLite queries out of data.py."""
    monkeypatch.setattr("app.dashboard.data._today_jst_iso", lambda: "2026-06-02")
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT INTO sunshine_daily(date, forecast_pv_total_kwh, source, updated_at)
            VALUES (?, ?, 'test', '2026-06-02T00:00:00')
            """,
            [("2026-06-01", 4.0), ("2026-06-02", 5.0)],
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-06-02", window_days=1, include_static=True)

    assert sliced.data.pv_daily == [
        {
            "date": "2026-06-02",
            "forecast_pv_total_kwh": 5.0,
            "forecast_temp_c": None,
            "actual_temp_c": None,
            "forecast_pv_morning_kwh": None,
            "forecast_pv_midday_kwh": None,
            "forecast_pv_evening_kwh": None,
            "forecast_pv_calibration_factor": None,
        }
    ]
    assert sliced.data.cost_daily == []
    assert sliced.data.battery_daily == []
    assert sliced.data.forecast_hourly == []
    assert sliced.data.latest_schedule["plan_date"] == "2026-06-02"
    assert sliced.data.latest_schedule["status"] == "fallback-default"
    assert sliced.data.dashboard_warnings == []
    assert sliced.meta == {
        "window_days": 1,
        "aggregation_close_day": 14,
        "oldest_loaded_date": "2026-06-02",
        "newest_loaded_date": "2026-06-02",
        "global_oldest_date": "2026-06-01",
        "global_newest_date": "2026-06-02",
        "has_more_before": True,
    }


def test_energy_daily_prefers_saved_hourly_load_forecast() -> None:
    rows = _build_energy_daily(
        start_date="2026-05-02",
        end_date_iso="2026-05-02",
        pv_daily=[{"date": "2026-05-02", "forecast_pv_total_kwh": 5.0}],
        monitoring_daily=[
            {"date": "2026-05-01", "actual_load_kwh": 20.0},
            {"date": "2026-05-02", "actual_load_kwh": 30.0},
        ],
        forecast_hourly=[
            {"date": "2026-05-02", "hour": 7, "forecast_load_kwh": 1.2},
            {"date": "2026-05-02", "hour": 8, "forecast_load_kwh": 1.8},
        ],
    )

    assert rows[0]["forecast_load_kwh"] == pytest.approx(3.0)
    assert rows[0]["forecast_load_source"] == "forecast_hourly"


def test_energy_daily_restores_both_forecasts_from_selected_snapshot_rows() -> None:
    rows = _build_energy_daily(
        start_date="2026-05-02",
        end_date_iso="2026-05-02",
        pv_daily=[],
        monitoring_daily=[{"date": "2026-05-02", "actual_pv_kwh": 4.0, "actual_load_kwh": 20.0}],
        forecast_hourly=[
            {
                "date": "2026-05-02",
                "hour": 0,
                "forecast_pv_kwh": 0.4,
                "forecast_load_kwh": 1.2,
                "source": "forecast_hourly_snapshot",
                "forecast_run_id": "historic-run",
                "forecast_issued_at": "2026-05-01T18:00:00+00:00",
            },
            {
                "date": "2026-05-02",
                "hour": 1,
                "forecast_pv_kwh": 0.6,
                "forecast_load_kwh": 1.8,
                "source": "forecast_hourly_snapshot",
                "forecast_run_id": "historic-run",
                "forecast_issued_at": "2026-05-01T18:00:00+00:00",
            },
        ],
    )

    assert rows[0]["forecast_pv_kwh"] == pytest.approx(1.0)
    assert rows[0]["forecast_load_kwh"] == pytest.approx(3.0)
    assert rows[0]["forecast_pv_source"] == "forecast_hourly_snapshot"
    assert rows[0]["forecast_load_source"] == "forecast_hourly_snapshot"
    assert rows[0]["forecast_run_id"] == "historic-run"
    assert rows[0]["forecast_issued_at"] == "2026-05-01T18:00:00+00:00"


def test_energy_daily_keeps_snapshot_pv_and_load_as_one_vintage() -> None:
    rows = _build_energy_daily(
        start_date="2026-05-02",
        end_date_iso="2026-05-02",
        pv_daily=[{"date": "2026-05-02", "forecast_pv_total_kwh": 99.0}],
        monitoring_daily=[],
        forecast_hourly=[
            {
                "date": "2026-05-02",
                "hour": 0,
                "forecast_pv_kwh": 1.0,
                "forecast_load_kwh": 2.0,
                "source": "forecast_hourly_snapshot",
                "forecast_run_id": "historic-run",
                "forecast_issued_at": "2026-05-01T18:00:00+00:00",
            }
        ],
    )

    assert rows[0]["forecast_pv_kwh"] == pytest.approx(1.0)
    assert rows[0]["forecast_load_kwh"] == pytest.approx(2.0)
    assert rows[0]["forecast_pv_source"] == "forecast_hourly_snapshot"
    assert rows[0]["forecast_load_source"] == "forecast_hourly_snapshot"


def test_energy_daily_uses_rolling_average_only_without_hourly_forecast() -> None:
    rows = _build_energy_daily(
        start_date="2026-05-02",
        end_date_iso="2026-05-02",
        pv_daily=[],
        monitoring_daily=[
            {"date": "2026-05-01", "actual_load_kwh": 20.0},
            {"date": "2026-05-02", "actual_load_kwh": 30.0},
        ],
        forecast_hourly=[],
    )

    assert rows[0]["forecast_load_kwh"] == pytest.approx(20.0)
    assert rows[0]["forecast_load_source"] == "legacy_rolling_14d_estimate"


def test_daily_metric_requires_all_48_half_hour_samples() -> None:
    complete = {
        "sample_count": 48,
        "first_sample_at": "2026-05-02T00:00:00",
        "latest_sample_at": "2026-05-02T23:30:00",
    }

    assert _daily_metric_is_complete(complete) is True
    assert _daily_metric_is_complete({**complete, "sample_count": 47}) is False
    assert _daily_metric_is_complete({**complete, "first_sample_at": "2026-05-02T00:30:00"}) is False
    assert _daily_metric_is_complete({**complete, "latest_sample_at": "2026-05-02T23:00:00"}) is False


class _FirestoreDoc:
    def __init__(self, row: dict[str, object]) -> None:
        self._row = row
        self.id = str(row.get("date") or row.get("ts") or "doc")

    def to_dict(self) -> dict[str, object]:
        return dict(self._row)


class _FirestoreQuery:
    def __init__(self, client: "_FirestoreClient", name: str) -> None:
        self._client = client
        self._name = name
        self._rows = client.rows_by_collection.get(name, [])

    def where(self, *args: object) -> "_FirestoreQuery":
        self._client.where_calls.append((self._name, args))
        return self

    def order_by(self, *args: object) -> "_FirestoreQuery":
        del args
        return self

    def stream(self) -> list[_FirestoreDoc]:
        self._client.stream_calls.append(self._name)
        return [_FirestoreDoc(row) for row in self._rows]


class _FirestoreClient:
    def __init__(self, rows_by_collection: dict[str, list[dict[str, object]]]) -> None:
        self.rows_by_collection = rows_by_collection
        self.where_calls: list[tuple[str, tuple[object, ...]]] = []
        self.stream_calls: list[str] = []

    def collection(self, name: str) -> _FirestoreQuery:
        return _FirestoreQuery(self, name)


def test_firestore_actuals_fill_missing_field_only_after_complete_raw_day() -> None:
    samples = [
        {
            "ts": f"2026-05-02T{hour:02d}:{minute:02d}:00",
            "pv_kwh": 1.0,
            "load_kwh": 2.0,
        }
        for hour in range(24)
        for minute in (0, 30)
    ]
    client = _FirestoreClient(
        {
            "dashboard_daily_metrics": [
                {
                    "date": "2026-05-02",
                    "actual_pv_kwh": 99.0,
                    "actual_load_kwh": None,
                    "sample_count": 12,
                }
            ],
            "monitoring_samples": samples,
        }
    )

    row = _firestore_monitoring_daily(client, start_date="2026-05-02", end_date_iso="2026-05-02")[0]

    assert row["actual_pv_kwh"] == pytest.approx(99.0)
    assert row["actual_load_kwh"] == pytest.approx(96.0)


def test_firestore_actuals_do_not_promote_an_incomplete_raw_day() -> None:
    samples = [
        {"ts": f"2026-05-02T{hour:02d}:00:00", "pv_kwh": 1.0, "load_kwh": 2.0}
        for hour in range(23)
    ]
    client = _FirestoreClient({"dashboard_daily_metrics": [], "monitoring_samples": samples})

    row = _firestore_monitoring_daily(client, start_date="2026-05-02", end_date_iso="2026-05-02")[0]

    assert "actual_pv_kwh" not in row
    assert "actual_load_kwh" not in row


def test_firestore_actuals_require_all_unique_field_slots_and_keep_observed_zero() -> None:
    samples = [
        {
            "ts": f"2026-05-02T{hour:02d}:{minute:02d}:00",
            "pv_kwh": 0.0,
            "load_kwh": None if (hour, minute) == (23, 30) else 2.0,
        }
        for hour in range(24)
        for minute in (0, 30)
    ]
    client = _FirestoreClient({"dashboard_daily_metrics": [], "monitoring_samples": samples})

    row = _firestore_monitoring_daily(client, start_date="2026-05-02", end_date_iso="2026-05-02")[0]

    assert row["actual_pv_kwh"] == pytest.approx(0.0)
    assert "actual_load_kwh" not in row


def test_firestore_actuals_reject_duplicate_slot_with_missing_half_hour() -> None:
    samples = [
        {"ts": f"2026-05-02T{hour:02d}:{minute:02d}:00", "pv_kwh": 1.0, "load_kwh": 2.0}
        for hour in range(24)
        for minute in (0, 30)
        if (hour, minute) != (23, 30)
    ]
    samples.append({"ts": "2026-05-02T22:30:00", "pv_kwh": 1.0, "load_kwh": 2.0})
    client = _FirestoreClient({"dashboard_daily_metrics": [], "monitoring_samples": samples})

    row = _firestore_monitoring_daily(client, start_date="2026-05-02", end_date_iso="2026-05-02")[0]

    assert "actual_pv_kwh" not in row
    assert "actual_load_kwh" not in row


def test_firestore_actuals_skip_raw_reads_when_daily_metrics_are_authoritative() -> None:
    client = _FirestoreClient(
        {
            "dashboard_daily_metrics": [
                {"date": "2026-05-02", "actual_pv_kwh": 4.0, "actual_load_kwh": 20.0}
            ],
            "monitoring_samples": [],
        }
    )

    rows = _firestore_monitoring_daily(client, start_date="2026-05-02", end_date_iso="2026-05-02")

    assert rows[0]["actual_pv_kwh"] == pytest.approx(4.0)
    assert "monitoring_samples" not in client.stream_calls


def test_firestore_actuals_bound_raw_read_to_missing_daily_date() -> None:
    client = _FirestoreClient(
        {
            "dashboard_daily_metrics": [
                {"date": "2026-05-02", "actual_pv_kwh": 4.0, "actual_load_kwh": 20.0},
                {"date": "2026-05-03", "actual_pv_kwh": None, "actual_load_kwh": None},
            ],
            "monitoring_samples": [],
        }
    )

    _firestore_monitoring_daily(client, start_date="2026-05-02", end_date_iso="2026-05-03")

    raw_filters = [args for name, args in client.where_calls if name == "monitoring_samples"]
    assert raw_filters == [
        ("ts", ">=", "2026-05-03"),
        ("ts", "<", "2026-05-04"),
    ]


@pytest.mark.parametrize("mutable_count", [1, 23])
def test_firestore_forecast_replaces_partial_mutable_day_with_single_eligible_snapshot(
    mutable_count: int,
) -> None:
    snapshot_rows = [
        {
            "date": "2026-05-02",
            "hour": hour,
            "forecast_pv_kwh": 1.0,
            "forecast_load_kwh": 2.0,
            "forecast_run_id": "eligible",
            "issued_at": "2026-05-01T21:30:00Z",
        }
        for hour in range(24)
    ]
    snapshot_rows.extend(
        {
            "date": "2026-05-02",
            "hour": hour,
            "forecast_pv_kwh": 9.0,
            "forecast_load_kwh": 9.0,
            "forecast_run_id": "hindsight",
            "issued_at": "2026-05-01T22:30:00Z",
        }
        for hour in range(24)
    )
    client = _FirestoreClient(
        {
            "forecast_hourly": [
                {"date": "2026-05-02", "hour": hour, "forecast_pv_kwh": 7.0, "forecast_load_kwh": 7.0}
                for hour in range(mutable_count)
            ],
            "forecast_hourly_snapshots": snapshot_rows,
            "monitoring_samples": [],
        }
    )

    rows = _firestore_forecast_hourly_between(client, start_date="2026-05-02", end_date_iso="2026-05-02")

    assert len(rows) == 24
    assert {row["forecast_run_id"] for row in rows} == {"eligible"}
    assert {row["forecast_pv_kwh"] for row in rows} == {1.0}


def test_firestore_forecast_complete_mutable_day_wins_over_snapshot() -> None:
    mutable_rows = [
        {"date": "2026-05-02", "hour": hour, "forecast_pv_kwh": 7.0, "forecast_load_kwh": 8.0}
        for hour in range(24)
    ]
    snapshot_rows = [
        {
            "date": "2026-05-02",
            "hour": hour,
            "forecast_pv_kwh": 1.0,
            "forecast_load_kwh": 2.0,
            "forecast_run_id": "eligible",
            "issued_at": "2026-05-01T21:30:00Z",
        }
        for hour in range(24)
    ]
    client = _FirestoreClient(
        {
            "forecast_hourly": mutable_rows,
            "forecast_hourly_snapshots": snapshot_rows,
            "monitoring_samples": [],
        }
    )

    rows = _firestore_forecast_hourly_between(client, start_date="2026-05-02", end_date_iso="2026-05-02")

    assert len(rows) == 24
    assert {row["forecast_pv_kwh"] for row in rows} == {7.0}
    assert all("forecast_run_id" not in row for row in rows)


def test_firestore_forecast_omits_partial_mutable_day_without_snapshot() -> None:
    client = _FirestoreClient(
        {
            "forecast_hourly": [
                {"date": "2026-05-02", "hour": 0, "forecast_pv_kwh": 7.0, "forecast_load_kwh": 7.0}
            ],
            "forecast_hourly_snapshots": [],
            "monitoring_samples": [],
        }
    )

    rows = _firestore_forecast_hourly_between(client, start_date="2026-05-02", end_date_iso="2026-05-02")

    assert rows == []


def test_review_candidates_exclude_today_and_respect_historical_end_date() -> None:
    energy = [
        {"date": "2026-07-15", "actual_load_kwh": 30.0},
        {"date": "2026-07-16", "actual_load_kwh": 31.0},
        {"date": "2026-07-17", "actual_load_kwh": 32.0},
        {"date": "2026-07-18", "actual_load_kwh": 1.0},
    ]

    assert _review_candidate_dates(
        energy, end_date_iso="2026-07-18", today_iso="2026-07-18"
    ) == ["2026-07-17", "2026-07-16", "2026-07-15"]
    assert _review_candidate_dates(
        energy, end_date_iso="2026-07-16", today_iso="2026-07-18"
    ) == ["2026-07-16", "2026-07-15"]


def test_billing_usage_summary_projects_cost_and_tier_arrivals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_AGGREGATION_CLOSE_DAY", "14")
    rows = [
        {"date": "2026-07-15", "day_buy_kwh": 50.0, "night_buy_kwh": 10.0},
        {"date": "2026-07-16", "day_buy_kwh": 50.0, "night_buy_kwh": 10.0},
    ]

    result = _billing_usage_summary("2026-07-16", rows)

    assert result["billing_period_start"] == "2026-07-15"
    assert result["billing_period_end"] == "2026-08-14"
    assert result["cumulative_day_buy_kwh"] == pytest.approx(100.0)
    assert result["cumulative_night_buy_kwh"] == pytest.approx(20.0)
    assert result["tier1_arrival"] == {"date": "2026-07-15", "status": "reached"}
    assert result["tier2_arrival"] == {"date": "2026-07-16", "status": "reached"}
    assert result["tier3_arrival"] == {"date": "2026-07-19", "status": "forecast"}
    assert result["projected_day_cost_yen"] > 0
    assert result["projected_night_cost_yen"] > 0
    assert result["projected_energy_cost_yen"] == pytest.approx(
        result["projected_day_cost_yen"] + result["projected_night_cost_yen"]
    )
    assert result["projected_energy_cost_yen"] > 0


def test_dashboard_battery_contract_does_not_leak_legacy_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute("ALTER TABLE battery_daily_metrics ADD COLUMN pv_max_charge_kwh REAL")
        conn.execute(
            """
            INSERT INTO battery_daily_metrics(date, setting_soc_target_percent, pv_max_charge_kwh, updated_at)
            VALUES ('2026-05-02', 80, 4.2, '2026-05-02T00:00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    row = load_dashboard_slice(
        db_path, end_date="2026-05-02", window_days=1, include_static=False
    ).data.battery_daily[0]

    assert row["setting_soc_target_percent"] == pytest.approx(80)
    assert "pv_max_charge_kwh" not in row


def test_dashboard_uses_pv_array_forecast_when_present(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO sunshine_daily(
                date, forecast_pv_total_kwh, source, updated_at
            )
            VALUES ('2026-05-02', 8.4, 'test', '2026-05-02T00:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO monitoring_samples(ts, pv_kwh, load_kwh, ingested_at)
            VALUES ('2026-05-02T07:00:00', 2.0, 1.5, '2026-05-02T00:00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-05-02", window_days=1, include_static=True)
    row = next(x for x in sliced.data.energy_daily if x["date"] == "2026-05-02")

    assert row["forecast_pv_kwh"] == pytest.approx(8.4)


def test_dashboard_slice_includes_hourly_forecast(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT INTO forecast_hourly(
                date, hour, forecast_pv_kwh, forecast_load_kwh, forecast_charge_kwh, source, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'test', '2026-05-02T00:00:00')
            """,
            [
                ("2026-05-02", 7, 1.2, 0.8, 0.4),
                ("2026-05-02", 8, 0.3, 0.9, 0.0),
            ],
        )
        conn.executemany(
            """
            INSERT INTO monitoring_samples(ts, load_kwh, soc_percent, ingested_at)
            VALUES (?, ?, ?, '2026-05-02T00:00:00')
            """,
            [
                ("2026-05-02T07:00:00", 0.4, 54),
                ("2026-05-02T07:30:00", 0.5, 55),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-05-02", window_days=1, include_static=True)

    assert [row["hour"] for row in sliced.data.forecast_hourly] == [7, 8]
    assert sliced.data.forecast_hourly[0]["forecast_charge_kwh"] == pytest.approx(0.4)
    assert sliced.data.forecast_hourly[0]["actual_load_kwh"] == pytest.approx(0.9)
    assert sliced.data.forecast_hourly[0]["actual_soc_percent"] == pytest.approx(55)
    assert sliced.data.forecast_hourly[0]["first_sample_at"] == "2026-05-02T07:00:00"
    assert sliced.data.forecast_hourly[0]["opening_soc_percent"] == pytest.approx(54)
    assert sliced.data.forecast_hourly[0]["latest_sample_at"] == "2026-05-02T07:30:00"
    assert sliced.data.forecast_hourly[1]["actual_load_kwh"] is None


def test_dashboard_slice_includes_battery_flow_daily(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT INTO monitoring_samples(ts, charge_kwh, discharge_kwh, ingested_at)
            VALUES (?, ?, ?, '2026-05-02T00:00:00')
            """,
            [
                ("2026-05-02T01:00:00", 1.2, 0.0),
                ("2026-05-02T07:00:00", 0.4, 0.7),
                ("2026-05-02T18:00:00", 0.0, 1.1),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-05-02", window_days=1, include_static=True)

    assert sliced.data.battery_flow_daily == [
        {"date": "2026-05-02", "charge_kwh": pytest.approx(1.6), "discharge_kwh": pytest.approx(1.8)}
    ]


def test_dashboard_monthly_cost_uses_configurable_close_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_AGGREGATION_CLOSE_DAY", "14")
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT INTO cost_daily(date, self_consumption_kwh, savings_yen, cumulative_kwh, cumulative_yen, updated_at)
            VALUES (?, ?, ?, ?, ?, '2026-05-15T00:00:00')
            """,
            [
                ("2026-04-14", 1.0, 10.0, 1.0, 10.0),
                ("2026-04-15", 2.0, 20.0, 3.0, 30.0),
                ("2026-05-14", 3.0, 30.0, 6.0, 60.0),
                ("2026-05-15", 4.0, 40.0, 10.0, 100.0),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-05-15", window_days=40, include_static=True)
    by_month = {row["month"]: row for row in sliced.data.cost_monthly}

    assert by_month["2026-04"]["self_consumption_kwh"] == pytest.approx(1.0)
    assert by_month["2026-05"]["period_start"] == "2026-04-15"
    assert by_month["2026-05"]["period_end"] == "2026-05-14"
    assert by_month["2026-05"]["self_consumption_kwh"] == pytest.approx(5.0)
    assert by_month["2026-06"]["self_consumption_kwh"] == pytest.approx(4.0)
    assert sliced.meta["aggregation_close_day"] == 14


def test_dashboard_prefers_03_monitor_schedule_over_estimated_start(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO battery_daily_metrics(date, setting_soc_target_percent, night_charge_kwh, updated_at)
            VALUES ('2026-06-03', 79, 7.68, '2026-06-02T14:03:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO settings_events(
                run_id, slot, profile, status, changed_fields_json, detail_json, source_doc_id, recorded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-06-03-03-monitor-schedule",
                "03",
                "forced-monitor",
                "forced-started",
                "[]",
                json.dumps(
                    {
                        "plan_date": "2026-06-03",
                        "charge_start_time": "02:43",
                        "charge_end_time": "07:00",
                        "soc_charge_mode": "79",
                        "battery_operating_mode": "forced",
                        "estimated_charge_power_kw": 1.8,
                        "schedule_source": "03-monitor",
                    },
                    separators=(",", ":"),
                ),
                "2026-06-03-03-monitor-schedule",
                "2026-06-03T00:06:00Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-06-03", window_days=1, include_static=True)
    schedule = sliced.data.latest_schedule

    assert schedule["charge_start_time"] == "02:43"
    assert schedule["charge_end_time"] == "07:00"
    assert schedule["status"] == "forced-started"
    assert schedule["schedule_source"] == "03-monitor"


def test_latest_schedule_does_not_complete_from_different_plan_date() -> None:
    schedule = _build_latest_schedule_from_events(
        event_rows=[
            {
                "run_id": "old-run",
                "slot": "03",
                "profile": "night-green",
                "status": "applied",
                "detail_json": json.dumps({"plan_date": "2026-06-02", "charge_end_time": "06:00"}),
                "source_doc_id": "old-doc",
                "recorded_at": "2026-06-02T03:00:00Z",
            },
            {
                "run_id": "failed-current",
                "slot": "03",
                "profile": "night-green",
                "status": "confirm-failed",
                "detail_json": json.dumps({"plan_date": "2026-06-03", "charge_end_time": "07:00"}),
                "source_doc_id": "failed-doc",
                "recorded_at": "2026-06-03T03:00:00Z",
            },
        ],
        battery_row=None,
        plan_date="2026-06-03",
    )

    assert schedule["charge_end_time"] == "07:00"
    assert schedule["status"] == "confirm-failed"
    assert schedule["settings_completed"] is False
    assert schedule["settings_completed_status"] is None


def test_firestore_global_bounds_combine_sources_and_ignore_failures(monkeypatch) -> None:
    bounds = {
        ("sunshine_daily", "date"): (None, None),
        ("cost_daily", "date"): ("2026-01-01", "2026-05-01"),
        ("battery_daily_metrics", "date"): ("2026-02-01", "2026-07-14"),
        ("forecast_hourly", "date"): ("2026-03-01", "2026-07-15"),
        ("monitoring_samples", "ts"): ("2025-12-01", "2026-07-13"),
    }

    def fake_bounds(_client, collection_name, field_name="date"):
        if collection_name == "forecast_hourly":
            raise RuntimeError("index unavailable")
        return bounds[(collection_name, field_name)]

    monkeypatch.setattr("app.dashboard.data._firestore_bounds", fake_bounds)

    assert _get_global_bounds_firestore(object()) == ("2025-12-01", "2026-07-14")


def test_merge_forecast_hourly_actuals_covers_multiple_days_and_ignores_bad_samples() -> None:
    forecast = [
        {"date": "2026-07-13", "hour": 23, "forecast_load_kwh": 1.0},
        {"date": "2026-07-14", "hour": 0, "forecast_load_kwh": 1.1},
        {"date": "2026-07-14", "hour": 1, "forecast_load_kwh": 1.2},
    ]
    monitoring = [
        {"ts": "2026-07-13T23:00:00", "load_kwh": 0.4, "soc_percent": 35},
        {"ts": "2026-07-13T23:30:00", "load_kwh": 0.6, "soc_percent": 36},
        {"ts": "2026-07-14T00:00:00", "load_kwh": 0.7, "soc_percent": 42},
        {"ts": "2026-07-14T00:30:00", "load_kwh": 0.2, "soc_percent": 43},
        {"ts": "bad", "load_kwh": 99},
        {"ts": "2026-07-14T01:00:00", "load_kwh": float("nan")},
        {"ts": "2026-07-14T01:30:00", "load_kwh": None, "soc_percent": 51},
    ]

    merged = merge_forecast_hourly_actuals(forecast, monitoring)

    assert merged[0]["actual_load_kwh"] == pytest.approx(1.0)
    assert merged[0]["latest_sample_at"] == "2026-07-13T23:30:00"
    assert merged[1]["actual_load_kwh"] == pytest.approx(0.9)
    assert merged[1]["actual_soc_percent"] == pytest.approx(43)
    assert merged[2]["actual_load_kwh"] is None
    assert merged[2]["actual_soc_percent"] == pytest.approx(51)


def test_soc_target_warning_uses_last_pre_green_soc_not_pv_charge_end_soc() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={"status": "fallback-default", "plan_date": "2026-08-29"},
        battery_daily=[
            {
                "date": "2026-08-29",
                "setting_soc_target_percent": 100,
                "pv_charge_end_soc_percent": 56,
            }
        ],
        energy_daily=[],
        forecast_hourly=[
            {
                "date": "2026-08-29",
                "hour": 6,
                "latest_sample_at": "2026-08-29T06:30:00",
                "actual_soc_percent": 100,
            },
            {
                "date": "2026-08-29",
                "hour": 7,
                "first_sample_at": "2026-08-29T07:00:00",
                "opening_soc_percent": 92,
            },
        ],
        end_date_iso="2026-08-29",
        today_jst_iso="2026-09-01",
    )

    assert "soc_target_unreached" not in {row["code"] for row in warnings}


def test_soc_target_warning_fires_when_last_pre_green_soc_is_below_target() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={"status": "fallback-default", "plan_date": "2026-08-29"},
        battery_daily=[
            {
                "date": "2026-08-29",
                "setting_soc_target_percent": 100,
                "pv_charge_end_soc_percent": 100,
            }
        ],
        energy_daily=[],
        forecast_hourly=[
            {
                "date": "2026-08-29",
                "hour": 6,
                "latest_sample_at": "2026-08-29T06:30:00",
                "actual_soc_percent": 93,
            }
        ],
        end_date_iso="2026-08-29",
        today_jst_iso="2026-09-01",
    )

    warning = next(row for row in warnings if row["code"] == "soc_target_unreached")
    assert warning["detail"] == {
        "date": "2026-08-29",
        "target_soc_percent": 100.0,
        "observed_soc_percent": 93.0,
        "observed_at": "2026-08-29T06:30:00",
        "source": "monitoring-sample-pre-07-green",
    }


def test_soc_target_warning_does_not_substitute_0700_after_green_for_missing_pre_green_sample() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={"status": "fallback-default", "plan_date": "2026-08-29"},
        battery_daily=[{"date": "2026-08-29", "setting_soc_target_percent": 100}],
        energy_daily=[],
        forecast_hourly=[
            {
                "date": "2026-08-29",
                "hour": 7,
                "first_sample_at": "2026-08-29T07:00:00",
                "opening_soc_percent": 80,
            }
        ],
        end_date_iso="2026-08-29",
        today_jst_iso="2026-09-01",
    )

    assert "soc_target_unreached" not in {row["code"] for row in warnings}


def test_merge_forecast_hourly_actuals_keeps_opening_and_latest_soc_separate() -> None:
    merged = merge_forecast_hourly_actuals(
        [{"date": "2026-08-29", "hour": 7}],
        [
            {"ts": "2026-08-29T07:00:00", "soc_percent": 100},
            {"ts": "2026-08-29T07:30:00", "soc_percent": 86},
        ],
    )

    assert merged[0]["first_sample_at"] == "2026-08-29T07:00:00"
    assert merged[0]["opening_soc_percent"] == pytest.approx(100)
    assert merged[0]["latest_sample_at"] == "2026-08-29T07:30:00"
    assert merged[0]["actual_soc_percent"] == pytest.approx(86)


def test_settings_completion_warning_is_suppressed_without_plan_specific_event() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={
            "plan_date": "2026-08-29",
            "status": "fallback-default",
            "settings_completed": False,
            "recorded_at": None,
        },
        battery_daily=[],
        energy_daily=[],
        forecast_hourly=[],
        end_date_iso="2026-08-29",
        today_jst_iso="2026-09-01",
    )

    assert "settings_completion_unconfirmed" not in {row["code"] for row in warnings}


def test_settings_completion_warning_remains_for_event_backed_incomplete_run() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={
            "plan_date": "2026-08-29",
            "status": "pending",
            "settings_completed": False,
            "recorded_at": "2026-08-29T03:00:00Z",
            "schedule_source": "03-monitor",
        },
        battery_daily=[],
        energy_daily=[],
        forecast_hourly=[],
        end_date_iso="2026-08-29",
        today_jst_iso="2026-09-01",
    )

    warning = next(row for row in warnings if row["code"] == "settings_completion_unconfirmed")
    assert warning["message"] == "記録された設定イベントに正常完了を確認できません。"


def test_monitor_schedule_missing_is_suppressed_for_standalone_fallback() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={
            "plan_date": "2026-08-29",
            "status": "fallback-default",
            "settings_completed": False,
        },
        battery_daily=[
            {
                "date": "2026-08-29",
                "night_charge_kwh": 2.0,
            }
        ],
        energy_daily=[],
        forecast_hourly=[],
        end_date_iso="2026-08-29",
        today_jst_iso="2026-09-01",
    )

    assert "monitor_schedule_missing" not in {row["code"] for row in warnings}


def test_firestore_slice_requests_hourly_forecast_for_entire_window(monkeypatch) -> None:
    requested: list[tuple[str, str]] = []
    monkeypatch.setattr("app.dashboard.data._open_dashboard_firestore_client", lambda: object())
    monkeypatch.setattr(
        "app.dashboard.data._get_global_bounds_firestore",
        lambda _client: ("2026-01-01", "2026-07-14"),
    )
    monkeypatch.setattr("app.dashboard.data._firestore_rows_between", lambda *args, **kwargs: [])
    monkeypatch.setattr("app.dashboard.data._firestore_monitoring_daily", lambda *args, **kwargs: [])

    def fake_hourly(_client, *, start_date, end_date_iso):
        requested.append((start_date, end_date_iso))
        return []

    monkeypatch.setattr("app.dashboard.data._firestore_forecast_hourly_between", fake_hourly)

    _load_firestore_slice(end_date="2026-07-14", window_days=31, include_static=False)

    assert requested == [("2026-06-14", "2026-07-14")]


def test_firestore_slice_cache_isolated_by_connection_and_clear(monkeypatch, tmp_path) -> None:
    calls: list[str] = []

    def fake_load(**_kwargs):
        value = f"slice-{len(calls)}"
        calls.append(value)
        return value

    monkeypatch.setenv("DATA_BACKEND", "firestore")
    monkeypatch.setenv("FIRESTORE_PROJECT_ID", "project-a")
    monkeypatch.setenv("FIRESTORE_DATABASE_ID", "database-a")
    monkeypatch.setattr("app.dashboard.data._load_firestore_slice", fake_load)
    clear_dashboard_cache()

    first = load_dashboard_slice(tmp_path / "unused", end_date="2026-07-14")
    assert load_dashboard_slice(tmp_path / "unused", end_date="2026-07-14") is first
    monkeypatch.setenv("FIRESTORE_PROJECT_ID", "project-b")
    assert load_dashboard_slice(tmp_path / "unused", end_date="2026-07-14") != first
    monkeypatch.setenv("FIRESTORE_DATABASE_ID", "database-b")
    assert load_dashboard_slice(tmp_path / "unused", end_date="2026-07-14") == "slice-2"
    clear_dashboard_cache()
    assert load_dashboard_slice(tmp_path / "unused", end_date="2026-07-14") == "slice-3"
    assert len(calls) == 4


def test_build_dashboard_slice_preserves_raw_fields() -> None:
    raw = DashboardRawData(
        pv_daily=[{"date": "2026-07-14", "actual_kwh": 4.0}],
        cost_daily=[{"date": "2026-07-14", "savings_yen": 100.0}],
        cost_monthly=[{"month": "2026-07", "savings_yen": 100.0}],
        battery_daily=[{"date": "2026-07-14", "setting_soc_target_percent": 80.0}],
        model_parameters=[],
        battery_flow_daily=[{"date": "2026-07-14", "charge_kwh": 1.0}],
        energy_daily=[{"date": "2026-07-14", "actual_pv_kwh": 4.0}],
        forecast_hourly=[{"date": "2026-07-14", "hour": 12, "forecast_pv_kwh": 1.0}],
        latest_schedule={"plan_date": "2026-07-14", "status": "applied", "settings_completed": True},
        global_oldest="2026-07-14",
        global_newest="2026-07-14",
    )

    sliced = _build_dashboard_slice(raw, end_date_iso="2026-07-14", window_days=31)

    assert sliced.data.energy_daily == raw.energy_daily
    assert sliced.data.latest_schedule == raw.latest_schedule
    assert sliced.data.cost_monthly == raw.cost_monthly
    assert sliced.data.forecast_hourly == [{**raw.forecast_hourly[0],
        "interval_start": "2026-07-14T12:00:00+09:00",
        "interval_end": "2026-07-14T13:00:00+09:00",
        "forecast_soc_at": "2026-07-14T12:00:00+09:00"}]
    assert sliced.meta["global_oldest_date"] == "2026-07-14"


@pytest.mark.parametrize(
    ("backend", "expected"),
    [("sqlite", "sqlite"), ("postgres", "postgres"), ("firestore", "firestore")],
)
def test_load_dashboard_slice_dispatches_to_backend_adapter(monkeypatch, tmp_path, backend, expected) -> None:
    calls: list[str] = []

    monkeypatch.setenv("DATA_BACKEND", backend)
    monkeypatch.setattr(
        "app.dashboard.data._load_sqlite_slice",
        lambda *args, **kwargs: calls.append("sqlite") or "sqlite-slice",
    )
    monkeypatch.setattr(
        "app.dashboard.data._load_postgres_slice",
        lambda *args, **kwargs: calls.append("postgres") or "postgres-slice",
    )
    monkeypatch.setattr(
        "app.dashboard.data._load_firestore_slice",
        lambda *args, **kwargs: calls.append("firestore") or "firestore-slice",
    )
    clear_dashboard_cache()

    result = load_dashboard_slice(tmp_path / "dashboard.db", end_date="2026-07-14")

    assert result == f"{expected}-slice"
    assert calls == [expected]


def test_latest_schedule_keeps_newest_monitor_event_and_same_run_completion() -> None:
    schedule = _build_latest_schedule_from_events(
        event_rows=[
            {
                "run_id": "new-run",
                "slot": "03",
                "profile": "night-green",
                "status": "applied",
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "07:00", "schedule_source": "03-monitor"}
                ),
                "source_doc_id": "new-doc",
                "recorded_at": "2026-06-03T03:10:00Z",
            },
            {
                "run_id": "old-run",
                "slot": "03",
                "profile": "night-green",
                "status": "applied",
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "06:00", "schedule_source": "03-monitor"}
                ),
                "source_doc_id": "old-doc",
                "recorded_at": "2026-06-03T03:00:00Z",
            },
        ],
        battery_row=None,
        plan_date="2026-06-03",
    )

    assert schedule["charge_end_time"] == "07:00"
    assert schedule["recorded_at"] == "2026-06-03T03:10:00Z"
    assert schedule["settings_completed_run_id"] == "new-run"


def test_select_schedule_event_uses_source_precedence_then_newest_event() -> None:
    selected = _select_schedule_event(
        [
            {
                "event_id": "normal-newer",
                "detail_json": json.dumps({"plan_date": "2026-07-14", "schedule_source": "manual"}),
                "recorded_at": "2026-07-14T03:20:00Z",
            },
            {
                "event_id": "monitor-old",
                "detail_json": json.dumps({"plan_date": "2026-07-14", "schedule_source": "03-monitor"}),
                "recorded_at": "2026-07-14T03:00:00Z",
            },
            {
                "event_id": "monitor-new",
                "detail_json": json.dumps({"plan_date": "2026-07-14", "schedule_source": "03-monitor"}),
                "recorded_at": "2026-07-14T03:10:00Z",
            },
        ],
        "2026-07-14",
    )

    assert selected is not None
    assert selected[0]["event_id"] == "monitor-new"


def test_latest_schedule_selection_is_independent_of_event_order() -> None:
    rows = [
        {
            "event_id": "monitor-old",
            "run_id": "monitor-run",
            "status": "forced-started",
            "detail_json": json.dumps(
                {"plan_date": "2026-07-14", "charge_end_time": "06:00", "schedule_source": "03-monitor"}
            ),
            "recorded_at": "2026-07-14T03:00:00Z",
        },
        {
            "event_id": "monitor-new",
            "run_id": "monitor-run",
            "status": "forced-started",
            "detail_json": json.dumps(
                {"plan_date": "2026-07-14", "charge_end_time": "07:00", "schedule_source": "03-monitor"}
            ),
            "recorded_at": "2026-07-14T03:10:00Z",
        },
        {
            "event_id": "normal-newer",
            "run_id": "normal-run",
            "status": "applied",
            "detail_json": json.dumps({"plan_date": "2026-07-14", "charge_end_time": "08:00"}),
            "recorded_at": "2026-07-14T03:20:00Z",
        },
        {
            "event_id": "completion-old",
            "run_id": "monitor-run",
            "status": "skipped-no-change",
            "detail_json": json.dumps({"plan_date": "2026-07-14"}),
            "recorded_at": "2026-07-14T03:11:00Z",
        },
        {
            "event_id": "completion-new",
            "run_id": "monitor-run",
            "status": "applied",
            "detail_json": json.dumps({"plan_date": "2026-07-14"}),
            "recorded_at": "2026-07-14T03:12:00Z",
        },
    ]

    results = [
        _build_latest_schedule_from_events(event_rows=list(order), battery_row=None, plan_date="2026-07-14")
        for order in permutations(rows)
    ]

    assert {result["charge_end_time"] for result in results} == {"07:00"}
    assert {result["recorded_at"] for result in results} == {"2026-07-14T03:10:00Z"}
    assert {result["settings_completed_status"] for result in results} == {"applied"}


def test_latest_schedule_does_not_mix_completion_from_different_run() -> None:
    schedule = _build_latest_schedule_from_events(
        event_rows=[
            {
                "run_id": "new-run",
                "status": "confirm-failed",
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "07:00", "schedule_source": "03-monitor"}
                ),
                "recorded_at": "2026-06-03T03:10:00Z",
            },
            {
                "run_id": "old-run",
                "status": "applied",
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "06:00", "schedule_source": "03-monitor"}
                ),
                "recorded_at": "2026-06-03T03:00:00Z",
            },
        ],
        battery_row=None,
        plan_date="2026-06-03",
    )

    assert schedule["charge_end_time"] == "07:00"
    assert schedule["settings_completed"] is False


def test_latest_schedule_prioritizes_monitor_then_no_charge() -> None:
    base_row = {"run_id": "run", "status": "applied", "recorded_at": "2026-06-03T03:00:00Z"}
    schedule = _build_latest_schedule_from_events(
        event_rows=[
            {**base_row, "detail_json": json.dumps({"plan_date": "2026-06-03", "charge_end_time": "05:00"})},
            {
                **base_row,
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "06:00", "schedule_source": "03-no-charge"}
                ),
            },
            {
                **base_row,
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "07:00", "schedule_source": "03-monitor"}
                ),
            },
        ],
        battery_row=None,
        plan_date="2026-06-03",
    )
    no_monitor_schedule = _build_latest_schedule_from_events(
        event_rows=[
            {**base_row, "detail_json": json.dumps({"plan_date": "2026-06-03", "charge_end_time": "05:00"})},
            {
                **base_row,
                "detail_json": json.dumps(
                    {"plan_date": "2026-06-03", "charge_end_time": "06:00", "schedule_source": "03-no-charge"}
                ),
            },
        ],
        battery_row=None,
        plan_date="2026-06-03",
    )

    assert schedule["charge_end_time"] == "07:00"
    assert no_monitor_schedule["charge_end_time"] == "06:00"


def test_latest_schedule_uses_battery_metric_provenance_for_completion() -> None:
    schedule = _build_latest_schedule_from_events(
        event_rows=[],
        battery_row={
            "date": "2026-06-03",
            "setting_soc_target_percent": 80,
            "night_charge_kwh": 0,
            "source_status": "applied",
            "source_profile": "night-green",
            "settings_run_id": "settings-run",
            "source_doc_id": "settings-run-03-00-night-green",
            "updated_at": "2026-06-03T03:10:00Z",
        },
        plan_date="2026-06-03",
    )

    assert schedule["settings_completed"] is True
    assert schedule["settings_completed_status"] == "applied"
    assert schedule["settings_completed_profile"] == "night-green"
    assert schedule["settings_completed_run_id"] == "settings-run"
    assert schedule["settings_completed_source_doc_id"] == "settings-run-03-00-night-green"


def test_latest_schedule_treats_no_charge_decision_as_completed() -> None:
    schedule = _build_latest_schedule_from_events(
        event_rows=[
            {
                "run_id": "2026-07-09-03-no-charge",
                "slot": "03",
                "profile": "standby",
                "status": "skipped-no-charge",
                "detail_json": json.dumps(
                    {
                        "plan_date": "2026-07-09",
                        "charge_end_time": "07:00",
                        "schedule_source": "03-no-charge",
                    }
                ),
                "source_doc_id": "2026-07-09-03-no-charge",
                "recorded_at": "2026-07-08T19:04:00Z",
            }
        ],
        battery_row=None,
        plan_date="2026-07-09",
    )

    assert schedule["settings_completed"] is True
    assert schedule["settings_completed_status"] == "skipped-no-charge"
    assert schedule["schedule_source"] == "03-no-charge"


def test_latest_plan_is_exposed_without_overwriting_execution_history() -> None:
    schedule = {
        "plan_date": "2026-07-20",
        "soc_charge_mode": "0",
        "status": "skipped-no-charge",
        "recorded_at": "2026-07-19T19:03:21Z",
    }

    merged = _merge_latest_plan_into_schedule(
        schedule,
        {
            "date": "2026-07-20",
            "updated_at": "2026-07-19T23:31:16Z",
            "result": {
                "target_soc_7_percent": 77.0,
                "required_night_charge_kwh": 3.1403,
            },
        },
    )

    assert merged["soc_charge_mode"] == "0"
    assert merged["status"] == "skipped-no-charge"
    assert merged["recorded_at"] == "2026-07-19T19:03:21Z"
    assert merged["planned_target_soc_percent"] == pytest.approx(77.0)
    assert merged["planned_night_charge_kwh"] == pytest.approx(3.1403)
    assert merged["plan_updated_at"] == "2026-07-19T23:31:16Z"


def test_latest_plan_for_different_date_is_not_mixed_into_schedule() -> None:
    schedule = {"plan_date": "2026-07-20", "soc_charge_mode": "0"}

    merged = _merge_latest_plan_into_schedule(
        schedule,
        {
            "date": "2026-07-21",
            "updated_at": "2026-07-20T23:31:16Z",
            "result": {"target_soc_7_percent": 80.0},
        },
    )

    assert "planned_target_soc_percent" not in merged
    assert "plan_updated_at" not in merged


def test_dashboard_warnings_do_not_mix_previous_battery_day_with_latest_plan() -> None:
    warnings = _build_dashboard_warnings(
        latest_schedule={
            "plan_date": "2026-07-09",
            "status": "skipped-no-charge",
            "settings_completed": True,
            "settings_completed_status": "skipped-no-charge",
            "schedule_source": "03-no-charge",
        },
        battery_daily=[
            {
                "date": "2026-07-08",
                "setting_soc_target_percent": 2.0,
                "night_charge_kwh": 0.194,
            }
        ],
        energy_daily=[],
        end_date_iso="2026-07-09",
        today_jst_iso="2026-08-01",
    )

    assert {row["code"] for row in warnings}.isdisjoint(
        {"monitor_schedule_missing", "settings_completion_unconfirmed"}
    )


def test_latest_schedule_ignores_battery_metric_from_different_plan_date() -> None:
    schedule = _build_latest_schedule_from_events(
        event_rows=[
            {
                "run_id": "legacy-run",
                "slot": "03",
                "profile": "night-green",
                "status": "applied",
                "detail_json": json.dumps({"charge_end_time": "06:00"}),
                "source_doc_id": "legacy-doc",
                "recorded_at": "2026-05-03T03:00:00Z",
            },
        ],
        battery_row={
            "date": "2026-05-03",
            "setting_soc_target_percent": 80,
            "night_charge_kwh": 4.2,
            "source_status": "applied",
            "source_profile": "night-green",
            "settings_run_id": "legacy-run",
            "source_doc_id": "legacy-doc",
            "updated_at": "2026-05-03T03:10:00Z",
        },
        plan_date="2026-06-30",
    )

    assert schedule["settings_completed"] is False
    assert schedule["settings_completed_status"] is None
    assert schedule["charge_start_time"] is None
    assert schedule["status"] == "fallback-default"


def test_dashboard_warns_when_soc_target_is_unreached_without_false_schedule_warning(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO battery_daily_metrics(
                date, setting_soc_target_percent, night_charge_kwh, pv_charge_end_soc_percent, pv_charge_end_at, updated_at
            )
            VALUES ('2026-06-03', 80, 4.2, 49, '2026-06-03T15:30:00', '2026-06-03T23:10:00')
            """
        )
        conn.execute(
            """
            INSERT INTO monitoring_samples(ts, pv_kwh, load_kwh, soc_percent, ingested_at)
            VALUES ('2026-06-03T06:30:00', 1.0, 0.8, 70, '2026-06-03T23:10:00')
            """
        )
        conn.execute(
            """
            INSERT INTO forecast_hourly(
                date, hour, forecast_pv_kwh, forecast_load_kwh, forecast_charge_kwh, source, updated_at
            )
            VALUES ('2026-06-03', 6, 1.0, 1.0, 0.0, 'test', '2026-06-03T00:00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-06-03", window_days=1, include_static=True)
    codes = {row["code"] for row in sliced.data.dashboard_warnings}

    assert "soc_target_unreached" in codes
    assert "monitor_schedule_missing" not in codes


def test_dashboard_does_not_warn_stale_csv_for_today_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.dashboard.data._today_jst_iso", lambda: "2026-06-05")
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO sunshine_daily(date, source, updated_at)
            VALUES ('2026-06-05', 'test', '2026-06-04T23:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO monitoring_samples(ts, pv_kwh, load_kwh, ingested_at)
            VALUES ('2026-06-04T07:00:00', 1.0, 0.8, '2026-06-04T23:10:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    sliced = load_dashboard_slice(db_path, end_date="2026-06-05", window_days=2, include_static=True)
    codes = {row["code"] for row in sliced.data.dashboard_warnings}

    assert "csv_actual_stale" not in codes


def test_every_known_weather_class_has_a_dashboard_label() -> None:
    from app.dashboard.firestore_repository import _weather_class_label
    from app.domain.weather import open_meteo_weather_class

    classes = {open_meteo_weather_class(code) for code in range(100)} - {"other"}
    assert "storm" in classes
    assert all(_weather_class_label(weather_class) for weather_class in classes)
