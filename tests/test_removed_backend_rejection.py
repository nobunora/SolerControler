"""廃止した保存先を指定した場合、SQLiteへ黙って切り替えず全入口で停止する。"""

from types import SimpleNamespace

import pytest

from app.configuration.data_backend import reject_removed_backend

_MESSAGE = "DATA_BACKEND=postgres is no longer supported"


@pytest.fixture
def removed_backend(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_BACKEND", " Postgres ")
    monkeypatch.setenv("DATA_DB_PATH", str(tmp_path / "local.db"))


@pytest.mark.parametrize("backend", ["sqlite", "firestore", "", "unknown", "postgresql"])
def test_other_values_keep_their_behaviour(backend) -> None:
    reject_removed_backend(backend)


def test_ingest_rejects(removed_backend, monkeypatch) -> None:
    from app.operations import workflow

    monkeypatch.setattr(workflow.sqlite_ops, "find_latest_csv_and_settings_runs", lambda _: pytest.fail("no work"))
    with pytest.raises(RuntimeError, match=_MESSAGE):
        workflow.main()


def test_dashboard_data_rejects(removed_backend, tmp_path) -> None:
    from app.dashboard.data import load_dashboard_data, load_dashboard_slice

    with pytest.raises(RuntimeError, match=_MESSAGE):
        load_dashboard_slice(tmp_path / "local.db", end_date=None)
    with pytest.raises(RuntimeError, match=_MESSAGE):
        load_dashboard_data(tmp_path / "local.db")


def test_sheets_export_rejects_before_touching_google(removed_backend, monkeypatch) -> None:
    from app.exports import sheets

    monkeypatch.setenv("SHEETS_EXPORT_ENABLED", "true")
    monkeypatch.setattr(sheets, "_google_services", lambda: pytest.fail("Google must not be called"))
    with pytest.raises(RuntimeError, match=_MESSAGE):
        sheets.run_export(slot="23")
    with pytest.raises(RuntimeError, match=_MESSAGE):
        sheets._load_tables(sheets.SheetsExportConfig.from_env())


def test_forecast_snapshot_rejects(tmp_path) -> None:
    from app.operations.forecast_snapshot import persist_forecast_snapshots

    with pytest.raises(RuntimeError, match=_MESSAGE):
        persist_forecast_snapshots(
            None, backend="postgres", night_plan_path=tmp_path / "missing.json",
            timezone="Asia/Tokyo", ingested_at="2026-07-16T00:00:00Z",
        )


def test_forecast_monitoring_history_rejects(removed_backend) -> None:
    from app.energy_plan.monitoring_history import load_monitoring_history

    with pytest.raises(RuntimeError, match=_MESSAGE):
        load_monitoring_history(target_date="2026-07-16")


def test_pv_bias_snapshots_reject(removed_backend) -> None:
    from app.energy_plan.hourly_pv_bias import load_pv_bias_snapshots

    with pytest.raises(RuntimeError, match=_MESSAGE):
        load_pv_bias_snapshots(target_date="2026-07-16")


def test_pv_actual_history_rejects(removed_backend) -> None:
    from app.operations.pv_bias_history import _earlier_actuals

    with pytest.raises(RuntimeError, match=_MESSAGE):
        _earlier_actuals("2026-07-16", [])


def test_clear_ghi_bootstrap_rejects(removed_backend) -> None:
    from app.energy_plan.clear_ghi_update import _bootstrap_actual_rows

    with pytest.raises(RuntimeError, match=_MESSAGE):
        _bootstrap_actual_rows(SimpleNamespace(target_date="2026-07-16", billing_rows=[], rows=[]))
