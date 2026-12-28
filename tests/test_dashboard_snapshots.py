from __future__ import annotations

import gzip
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.dashboard import snapshots as dashboard_snapshots
from app.dashboard.models import DashboardData, DashboardSlice
from app.dashboard.snapshots import (
    BOOTSTRAP_KIND,
    HISTORY_KIND,
    artifact_from_payload,
    build_bootstrap_payload,
    clear_snapshot_cache,
    _full_history_rebuild_requested,
    load_precomputed_snapshot,
)


def _slice() -> DashboardSlice:
    return DashboardSlice(
        data=DashboardData(
            pv_daily=[{"date": "2026-09-19"}, {"date": "2026-09-20"}],
            cost_daily=[],
            cost_monthly=[],
            battery_daily=[],
            model_parameters=[],
            energy_daily=[],
            battery_flow_daily=[],
            forecast_hourly=[
                {"date": "2026-09-19", "hour": 23, "forecast_load_kwh": 0.2},
                {"date": "2026-09-20", "hour": 0, "forecast_load_kwh": 0.3},
                {"date": "2026-09-20", "hour": 1, "forecast_load_kwh": 0.4},
            ],
            latest_schedule={"plan_date": "2026-09-20"},
        ),
        meta={
            "window_days": 31,
            "oldest_loaded_date": "2026-08-21",
            "newest_loaded_date": "2026-09-20",
            "global_oldest_date": "2026-04-01",
            "global_newest_date": "2026-09-20",
            "has_more_before": True,
        },
    )


def test_bootstrap_snapshot_keeps_only_latest_plan_hourly_rows() -> None:
    payload = build_bootstrap_payload(_slice())

    assert [row["date"] for row in payload["forecast_hourly"]] == [
        "2026-09-20",
        "2026-09-20",
    ]
    assert payload["meta"]["snapshot_kind"] == BOOTSTRAP_KIND
    assert payload["meta"]["snapshot_schema_version"] == 1


def test_bootstrap_keeps_calendar_day_and_midnight_prefetch_without_bulk_history(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 19, 23, 59, tzinfo=ZoneInfo("Asia/Tokyo"))
    monkeypatch.setattr(dashboard_snapshots, "datetime", Clock)
    value = _slice()
    value.data.forecast_hourly.extend([
        {"date": "2026-09-18", "hour": 23},
        {"date": "2026-09-21", "hour": 0},
    ])
    payload = build_bootstrap_payload(value)
    assert [row["date"] for row in payload["forecast_hourly"]] == [
        "2026-09-19", "2026-09-20", "2026-09-20",
    ]
    assert value.data.forecast_hourly[-1]["date"] == "2026-09-21", "source slice remains unchanged"


def test_snapshot_artifact_is_deterministic_and_gzipped() -> None:
    payload = {
        "meta": {"snapshot_kind": BOOTSTRAP_KIND},
        "pv_daily": [{"date": f"2026-09-{(index % 20) + 1:02d}", "forecast_pv_kwh": 12.345} for index in range(100)],
    }

    first = artifact_from_payload(BOOTSTRAP_KIND, payload)
    second = artifact_from_payload(BOOTSTRAP_KIND, payload)

    assert first.gzip_bytes == second.gzip_bytes
    assert first.etag == second.etag
    assert first.etag.startswith('W/"')
    assert json.loads(gzip.decompress(first.gzip_bytes).decode("utf-8")) == payload
    assert len(first.gzip_bytes) < len(first.raw)


def test_local_precomputed_snapshot_roundtrip(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_GCS_PREFIX", raising=False)
    monkeypatch.delenv("NIGHT_PLAN_ARCHIVE_GCS_PREFIX", raising=False)
    monkeypatch.setenv("DASHBOARD_SNAPSHOT_LOCAL_DIR", str(tmp_path))
    clear_snapshot_cache()

    payload = {"meta": {"snapshot_kind": HISTORY_KIND}, "energy_daily": [{"date": "2026-09-20"}]}
    artifact = artifact_from_payload(HISTORY_KIND, payload)
    (tmp_path / "history.json.gz").write_bytes(artifact.gzip_bytes)

    loaded = load_precomputed_snapshot(HISTORY_KIND)

    assert loaded is not None
    assert loaded.etag == artifact.etag
    assert loaded.raw == artifact.raw
    assert loaded.gzip_bytes == artifact.gzip_bytes


def test_full_history_rebuild_flag_is_explicit(monkeypatch) -> None:
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_FULL_HISTORY_REBUILD", raising=False)
    assert _full_history_rebuild_requested() is False

    monkeypatch.setenv("DASHBOARD_SNAPSHOT_FULL_HISTORY_REBUILD", "true")
    assert _full_history_rebuild_requested() is True

    monkeypatch.setenv("DASHBOARD_SNAPSHOT_FULL_HISTORY_REBUILD", "0")
    assert _full_history_rebuild_requested() is False


def test_slot_23_is_the_only_automatic_full_history_rebuild_path() -> None:
    source = (Path(__file__).parents[1] / "app" / "operations" / "workflow.py").read_text(encoding="utf-8")

    assert 'update_history=cfg.slot == "23"' in source
    assert 'full_history_rebuild=cfg.slot == "23"' in source


def test_first_run_outside_slot_23_builds_bootstrap_only(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "sqlite")
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_GCS_PREFIX", raising=False)
    monkeypatch.delenv("NIGHT_PLAN_ARCHIVE_GCS_PREFIX", raising=False)
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_FULL_HISTORY_REBUILD", raising=False)
    monkeypatch.setenv("DASHBOARD_SNAPSHOT_LOCAL_DIR", str(tmp_path))
    clear_snapshot_cache()

    monkeypatch.setattr(dashboard_snapshots, "load_dashboard_slice", lambda *_args, **_kwargs: _slice())

    def _unexpected_firestore_client():
        raise AssertionError("local bootstrap fixture attempted to open Firestore")

    monkeypatch.setattr("app.dashboard.firestore_repository._open_dashboard_firestore_client", _unexpected_firestore_client)

    def _unexpected_full_history(*_args, **_kwargs):
        raise AssertionError("non-23 first run attempted a full history rebuild")

    monkeypatch.setattr(
        dashboard_snapshots,
        "build_dashboard_snapshot_payloads",
        _unexpected_full_history,
    )

    result = dashboard_snapshots.write_dashboard_snapshots(
        tmp_path / "unused.db",
        full_history_rebuild=False,
    )

    assert set(result) == {BOOTSTRAP_KIND}
    assert (tmp_path / "bootstrap.json.gz").exists()
    assert not (tmp_path / "history.json.gz").exists()



def _flow(day: str, **values: float) -> dict[str, object]:
    return {"date": day, "charge_kwh": 9.0, "discharge_kwh": 8.3, **values}


def test_battery_health_uses_all_history_and_prefers_recent_rows() -> None:
    history = {"battery_flow_daily": [_flow("2026-04-17"), _flow("2026-09-19", full_discharge_kwh=1.0)], "pv_daily": []}
    bootstrap = {"battery_flow_daily": [_flow("2026-09-19", full_discharge_kwh=8.0), _flow("2026-09-20")], "pv_daily": []}
    health = dashboard_snapshots._battery_health(history, bootstrap)
    assert health["observed_from"] == "2026-04-17" and health["equivalent_cycles"] == 3
    assert health["months"][-1] == {"month": "2026-09", "samples": 1, "capacity_kwh": 8.0}
    # 履歴がなければ、最近の行だけで「使い始めから」とは言わない。
    assert dashboard_snapshots._battery_health(None, bootstrap) == {}


def test_bootstrap_only_publication_reads_the_published_history_once_and_survives_its_failure(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_GCS_PREFIX", raising=False)
    monkeypatch.delenv("NIGHT_PLAN_ARCHIVE_GCS_PREFIX", raising=False)
    monkeypatch.setenv("DATA_BACKEND", "sqlite")
    monkeypatch.setenv("DASHBOARD_SNAPSHOT_LOCAL_DIR", str(tmp_path))
    loads: list[int] = []
    monkeypatch.setattr(dashboard_snapshots, "load_dashboard_slice", lambda *_, **options: loads.append(options["window_days"]) or _slice())
    history = {"meta": {"snapshot_kind": HISTORY_KIND, "snapshot_schema_version": 1}, "battery_flow_daily": [_flow("2026-04-17")]}
    (tmp_path / "history.json.gz").write_bytes(artifact_from_payload(HISTORY_KIND, history).gzip_bytes)

    def published() -> dict[str, object]:
        clear_snapshot_cache()
        dashboard_snapshots.write_dashboard_snapshots(tmp_path / "unused.db")
        artifact = load_precomputed_snapshot(BOOTSTRAP_KIND, use_cache=False)
        assert artifact is not None
        return json.loads(artifact.raw)["battery_health"]

    assert published()["equivalent_cycles"] == 1
    assert loads == [31]  # データベースからは31日分だけ。
    (tmp_path / "history.json.gz").write_bytes(b"broken")
    assert published() == {}
    assert "dashboard_battery_health_unavailable" in capsys.readouterr().out
