from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from app.operations import actual_weather
from app.operations import firestore as firestore_ops
from app.operations import sqlite as sqlite_ops
from app.operations import workflow
from app.operations.domain import fetch_open_meteo_daily_actuals

OBSERVED = {
    "actual_hours": 5.5, "actual_temp_c": 8.0, "actual_weather_code": 3,
    "actual_precipitation_sum_mm": 0.0, "actual_shortwave_radiation_sum_mj_m2": 9.1,
}


def _refresh(monkeypatch, recorded: dict[str, bool], actuals: dict[str, Any], *, now_iso: str) -> tuple[list, dict]:
    requested: list[tuple[str, str]] = []
    saved: dict[str, Any] = {}

    def fetch(**kwargs):
        requested.append((kwargs["start_date"], kwargs["end_date"]))
        return actuals

    monkeypatch.setattr(actual_weather, "fetch_open_meteo_daily_actuals", fetch)
    actual_weather.refresh_actual_weather(
        load_recorded=lambda _start, _end: recorded, save=saved.update, now_iso=now_iso,
        timezone="Asia/Tokyo", lookback_days=3,
    )
    return requested, saved


def test_utc_clock_requests_completed_jst_days_and_never_today(monkeypatch) -> None:
    # 予測ジョブが動く 16:30 UTC は、日本では翌12月25日の 01:30。
    actuals = {day: OBSERVED for day in ("2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25")}
    requested, saved = _refresh(monkeypatch, {}, actuals, now_iso="2026-12-24T16:30:00Z")
    assert requested == [("2026-12-22", "2026-12-24")]
    assert sorted(saved) == ["2026-12-22", "2026-12-23", "2026-12-24"]


def test_only_missing_days_are_saved_and_complete_history_makes_no_request(monkeypatch) -> None:
    now = "2026-12-24T16:30:00Z"
    actuals = {day: OBSERVED for day in ("2026-12-22", "2026-12-23", "2026-12-24")}
    recorded = {"2026-12-22": True, "2026-12-23": False, "2026-12-24": True}
    requested, saved = _refresh(monkeypatch, recorded, actuals, now_iso=now)
    assert requested == [("2026-12-23", "2026-12-23")] and list(saved) == ["2026-12-23"]
    requested, saved = _refresh(monkeypatch, dict.fromkeys(recorded, True), actuals, now_iso=now)
    assert requested == [] and saved == {}


def test_unpublished_day_stays_pending_instead_of_being_recorded_as_empty(monkeypatch) -> None:
    actuals = {"2026-12-23": OBSERVED, "2026-12-24": dict.fromkeys(OBSERVED)}
    _, saved = _refresh(monkeypatch, {"2026-12-22": True}, actuals, now_iso="2026-12-24T16:30:00Z")
    assert list(saved) == ["2026-12-23"]


def test_provider_failure_is_reported_and_does_not_stop_the_import(monkeypatch, capsys) -> None:
    def fail(**_kwargs):
        raise requests.Timeout("provider")

    monkeypatch.setattr(actual_weather, "fetch_open_meteo_daily_actuals", fail)
    assert actual_weather.refresh_actual_weather(
        load_recorded=lambda *_: {}, save=lambda _: pytest.fail("nothing to save"),
        now_iso="2026-12-24T16:30:00Z", timezone="Asia/Tokyo",
    ) == []
    assert "actual weather unavailable reason=Timeout pending=45" in capsys.readouterr().out


def test_provider_values_are_matched_to_their_own_date(monkeypatch) -> None:
    payload = {"daily": {
        "time": ["2026-12-23", "2026-12-24"], "sunshine_duration": [3600.0, None],
        "temperature_2m_mean": [7.5, 8.5], "weather_code": [1, None],
        "precipitation_sum": [0.0], "shortwave_radiation_sum": [9.0, None],
    }}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr("app.operations.domain.requests.get", lambda *_args, **_kwargs: response)
    actuals = fetch_open_meteo_daily_actuals(
        lat=35.0, lon=139.0, start_date="2026-12-23", end_date="2026-12-24", timezone="Asia/Tokyo",
    )
    assert actuals["2026-12-23"]["actual_hours"] == 1.0 and actuals["2026-12-23"]["actual_weather_code"] == 1
    assert actuals["2026-12-24"] == {**dict.fromkeys(OBSERVED), "actual_temp_c": 8.5}


def test_sqlite_observation_keeps_forecast_values_and_forecast_source(tmp_path: Path) -> None:
    conn = sqlite_ops.open_db(tmp_path / "weather.db")
    try:
        sqlite_ops.ensure_schema(conn)
        conn.execute(
            "INSERT INTO sunshine_daily(date, forecast_hours, source, updated_at) VALUES (?, ?, ?, ?)",
            ("2026-12-23", 6.0, "physical_pv_forecast", "old"),
        )
        assert sqlite_ops.load_actual_weather_dates(conn, "2026-12-22", "2026-12-24") == {"2026-12-23": False}
        sqlite_ops.upsert_actual_weather(conn, {"2026-12-23": OBSERVED, "2026-12-24": OBSERVED}, updated_at="new")
        assert sqlite_ops.load_actual_weather_dates(conn, "2026-12-22", "2026-12-24") == {
            "2026-12-23": True, "2026-12-24": True,
        }
        rows = conn.execute(
            "SELECT forecast_hours, actual_hours, actual_temp_c, source FROM sunshine_daily ORDER BY date"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (6.0, 5.5, 8.0, "physical_pv_forecast"), (None, 5.5, 8.0, "open-meteo-archive"),
        ]
    finally:
        conn.close()


def test_firestore_observation_is_bounded_and_keeps_forecast_source() -> None:
    data = {"2026-12-23": {"date": "2026-12-23", "source": "physical_pv_forecast"}}
    filters: list[tuple[str, str, str]] = []

    class Query:
        def where(self, *condition):
            filters.append(condition)
            return self

        def stream(self):
            return [SimpleNamespace(id=day, to_dict=lambda row=row: row) for day, row in data.items()]

        def document(self, day):
            return day

    writes: dict[str, Any] = {}
    batch = SimpleNamespace(
        set=lambda day, payload, merge: writes.update({day: payload}) if merge else pytest.fail("must merge"),
        commit=lambda: None,
    )
    client = SimpleNamespace(collection=lambda name: Query() if name == "sunshine_daily" else None, batch=lambda: batch)
    firestore_ops.upsert_actual_weather(client, {"2026-12-23": OBSERVED, "2026-12-24": OBSERVED}, updated_at="new")
    assert filters == [("date", ">=", "2026-12-23"), ("date", "<=", "2026-12-24")]
    assert "source" not in writes["2026-12-23"] and writes["2026-12-24"]["source"] == "open-meteo-archive"
    assert writes["2026-12-23"]["actual_hours"] == 5.5


def test_import_without_a_night_plan_still_saves_observations_before_the_hit_rate(monkeypatch, tmp_path) -> None:
    # 2026-08-29 の再発防止: 夜間計画の取り込みでしか実績を保存せず、記録が止まった。
    calls: list[str] = []
    monkeypatch.setattr(workflow, "refresh_actual_weather", lambda **_kwargs: calls.append("weather"))
    monkeypatch.setattr(sqlite_ops, "recalc_model_hit_rates", lambda *_args, **_kwargs: calls.append("hit_rate"))
    monkeypatch.setattr(workflow, "_maybe_weekly_backup", lambda *_args, **_kwargs: None)
    cfg: Any = SimpleNamespace(
        db_path=tmp_path / "import.db", artifacts_dir=tmp_path, site_id="test", slot="manual-csv", timezone="Asia/Tokyo",
    )
    workflow._ingest_sqlite(
        cfg, csv_run_dir=None, settings_run_dir=None, now_iso="2026-12-24T16:30:00Z",
        now_utc=workflow.datetime(2026, 12, 24, 16, 30), include_night_plan=False,
    )
    assert calls == ["weather", "hit_rate"]


def test_default_lookback_recovers_an_interruption_longer_than_a_month(monkeypatch) -> None:
    requested: list[str] = []

    def fetch(**kwargs):
        requested.extend((kwargs["start_date"], kwargs["end_date"]))
        return {}

    monkeypatch.setattr(actual_weather, "fetch_open_meteo_daily_actuals", fetch)
    actual_weather.refresh_actual_weather(
        load_recorded=lambda start, end: {}, save=lambda rows: None,
        now_iso="2026-12-24T16:30:00Z", timezone="Asia/Tokyo",
    )
    assert requested == ["2026-11-10", "2026-12-24"]
