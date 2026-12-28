"""実績取込みの照合を、全件の読み直しなしで同じ結果にできることを確かめる。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from app.dashboard import incremental_revisions, revision_changes, snapshots
from app.dashboard.incremental_revisions import IncrementalRevisionClient, encode_state
from app.dashboard.revision_full_check import request_full_check, rewriting_old_sources
from firestore_billing_fake import BillingFirestore

NOW = datetime(2026, 12, 28, 3, tzinfo=timezone.utc)  # 日本時間 12:00
DAYS = 60
OLD_DAY = "2026-11-10"


def write(server, name, key, /, *, stamp=None, **value):
    """アプリの通常の書込み。書込み時刻の項目を必ず残す。"""
    field = {"monitoring_samples": "ingested_at", "forecast_hourly_snapshots": "ingested_at", "settings_events": "recorded_at",
             "forecast_hourly_reconstructed": "forecast_reconstructed_at"}.get(name, "updated_at")
    server.put(name, key, {**value, field: stamp or server.clock.isoformat()})


def seed(server, *, dense, days=DAYS):
    """denseは実際と同じ密度。件数を数えないテストは間引いて速くする。"""
    first = date(2026, 12, 29) - timedelta(days=days)
    for offset in range(days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        for name in ("sunshine_daily", "battery_daily_metrics", "forecast_plans", "dashboard_daily_metrics",
                     "night_charge_plans", "cost_daily"):
            write(server, name, day, date=day)
        for hour in range(0, 24, 1 if dense else 12):
            write(server, "forecast_hourly", f"{day}-{hour:02d}", date=day, hour=hour)
            write(server, "forecast_hourly_snapshots", f"run-{day}-{hour:02d}", date=day, hour=hour)
        if day <= "2026-12-28":
            for slot in range(0, 48, 1 if dense else 12):
                ts = f"{day}T{slot // 2:02d}:{slot % 2 * 30:02d}:00"
                write(server, "monitoring_samples", ts, ts=ts, load_kwh=1.0)
    write(server, "night_charge_plans", "latest", date="2026-12-29")
    for index in range(12):
        write(server, "model_parameters", f"p{index}", name=f"p{index}", mean_value=1.0)
    for index in range(45):
        write(server, "settings_events", f"event-{index:02d}", profile="green", stamp=f"2026-12-{index // 2 + 1:02d}T00:00:0{index % 2}Z")


class Bucket:
    """GCSのcheckpointを1つだけ持つ。"""

    def __init__(self):
        self.saved = None

    def blob(self, _name):
        bucket = self

        class Blob:
            generation, size, metadata = 0, 0, None

            def reload(self, **_):
                if bucket.saved is None:
                    from google.api_core.exceptions import NotFound
                    raise NotFound("none")
                self.raw, self.metadata, self.generation = bucket.saved
                self.size = len(self.raw)

            def download_as_bytes(self, **_):
                return self.raw

            def upload_from_string(self, body, *, if_generation_match, **_):
                assert if_generation_match == (bucket.saved[2] if bucket.saved else 0)
                bucket.saved = (body, self.metadata, if_generation_match + 1)
        return Blob()


@pytest.fixture
def world(monkeypatch, request):
    server = BillingFirestore(NOW - timedelta(days=3))
    seed(server, dense=getattr(request, "param", False))
    server.clock = NOW
    bucket = Bucket()
    monkeypatch.setenv("DASHBOARD_SNAPSHOT_GCS_PREFIX", "gs://test-owned/dashboard")
    monkeypatch.setattr("google.cloud.storage.Client", lambda: SimpleNamespace(bucket=lambda _: bucket))
    for module in (revision_changes, incremental_revisions):
        monkeypatch.setattr(module, "age_seconds",
                            lambda value: (server.clock - revision_changes.parse_timestamp(value)).total_seconds())
    first = IncrementalRevisionClient(server)
    first.metadata_view()
    first.save_checkpoint()
    server.billed.clear()
    return server, bucket


def epochs(client):
    return [snapshots._read_dashboard_source_epoch(client, **view) for view in (
        dict(history_scope=True), dict(history_scope=False), dict(history_scope=True, history_compare_before="2026-11-20"),
        dict(history_scope=True, excluded_dates=frozenset({"2026-12-28"})))]


def import_and_compare(server, capsys):
    """次の取込みの照合が、全件照合と同じ結果になることを確かめ、最初の照合の記録を返す。"""
    capsys.readouterr()
    client = IncrementalRevisionClient(server)
    observed = epochs(client)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert observed == epochs(server)
    capsys.readouterr()
    return client, next(event for event in events if event["event"] == "dashboard_source_revisions_read"), events


@pytest.mark.parametrize("world", [True], indirect=True)
def test_unchanged_sources_match_the_full_path_within_the_read_budget(world, capsys):
    server, _ = world
    server.advance(minutes=45)
    client = IncrementalRevisionClient(server)
    for _ in range(8):  # 1回の取込みが行う照合の回数。
        client.metadata_view()
    billed = server.total()
    assert server.total("listen") == 0
    assert billed < 100
    # 見積もりは実際の課金と一致する。
    assert client.billed_reads_total == billed


@pytest.mark.parametrize("world", [True], indirect=True)
def test_six_hourly_reread_stays_within_the_read_budget(world):
    server, _ = world
    server.advance(hours=7)
    client = IncrementalRevisionClient(server)
    for _ in range(8):
        client.metadata_view()
        server.advance(seconds=20)
    # 60日分の全件は約7,000件。最近の範囲と件数の確認だけになる。
    assert server.total() == client.billed_reads_total < 900


def test_estimate_exposes_a_resume_after_thirty_minutes(world):
    server, _ = world
    client = IncrementalRevisionClient(server)
    client._load()
    server.advance(minutes=31)
    before = client.changes.billed_reads
    client.changes.refresh(client.state, incremental_revisions.time.monotonic() + 30)
    documents = sum(map(len, client.state.rows.values()))
    assert client.changes.billed_reads - before == server.total("listen") >= documents


def change_recent(server):
    write(server, "monitoring_samples", "2026-12-28T12:00:00", ts="2026-12-28T12:00:00", load_kwh=2.0)


def change_recent_without_stamp(server):
    server.put("monitoring_samples", "2026-12-27T12:00:00", {"ts": "2026-12-27T12:00:00", "ingested_at": "2026-01-01T00:00:00Z"})


def add_recent(server):
    write(server, "forecast_hourly", "2026-12-30-00", date="2026-12-30", hour=0)


def delete_recent(server):
    server.delete("forecast_hourly", "2026-12-28-12")


def recreate_recent(server):
    server.delete("forecast_hourly", "2026-12-28-12")
    write(server, "forecast_hourly", "2026-12-28-12", date="2026-12-28", hour=12)


def change_first_day_of_window(server):
    server.put("monitoring_samples", "2026-12-25T00:00:00", {"ts": "2026-12-25T00:00:00", "ingested_at": "2026-01-01T00:00:00Z"})


def change_last_day_before_window(server):
    write(server, "monitoring_samples", "2026-12-24T18:00:00", ts="2026-12-24T18:00:00", load_kwh=9.0)


def backfill_old(server):
    write(server, "sunshine_daily", OLD_DAY, date=OLD_DAY, actual_hours=3.0)


def add_old(server):
    write(server, "cost_daily", "2026-10-01", date="2026-10-01")


def new_setting(server):
    write(server, "settings_events", "event-99", profile="standby")


def move_old_into_window(server):
    write(server, "cost_daily", OLD_DAY, date="2026-12-28")


@pytest.mark.parametrize("change", [change_recent, change_recent_without_stamp, add_recent, recreate_recent,
                                    change_first_day_of_window, change_last_day_before_window, backfill_old, add_old,
                                    new_setting, move_old_into_window])
@pytest.mark.parametrize("during_run", [False, True])
def test_changes_are_found_without_a_full_read(world, capsys, change, during_run):
    server, _ = world
    server.advance(hours=7)
    client = IncrementalRevisionClient(server)
    if during_run:
        before = epochs(client)
    change(server)
    after = epochs(client)
    assert after == epochs(server)
    if during_run:
        assert after != before
    modes = {json.loads(line).get("mode") for line in capsys.readouterr().out.splitlines()}
    assert "recent_window" in modes and not modes & {"rebuild", "bootstrap"}


@pytest.mark.parametrize("minutes,found", [(45, False), (6 * 60 + 1, True)])
def test_silent_recent_rewrite_is_found_by_the_six_hour_reread(world, minutes, found):
    server, _ = world
    change_recent_without_stamp(server)
    server.advance(minutes=minutes)
    client = IncrementalRevisionClient(server)
    assert (epochs(client) == epochs(server)) is found
    if not found:
        # 食い違いを見つけた呼出し元は、同じ処理の中で全件照合へ切り替えられる。
        assert client.require_full_verification("test") and epochs(client) == epochs(server)
        assert not client.require_full_verification("test")


@pytest.mark.parametrize("hours,mode", [(1, "bootstrap"), (7, "recent_window")])
@pytest.mark.parametrize("during_run", [False, True])
def test_recent_deletion_never_survives(world, capsys, hours, mode, during_run):
    server, _ = world
    server.advance(hours=hours)
    client = IncrementalRevisionClient(server)
    if during_run:
        epochs(client)
        mode = "recent_window"
        capsys.readouterr()
    delete_recent(server)
    assert epochs(client) == epochs(server)
    assert mode in {json.loads(line).get("mode") for line in capsys.readouterr().out.splitlines()}


def delete_old(server):
    server.delete("monitoring_samples", f"{OLD_DAY}T00:00:00")


def add_old_without_stamp(server):
    server.put("cost_daily", "2026-10-01", {"date": "2026-10-01"})


def delete_old_setting_tail(server):
    server.delete("settings_events", "event-44")


@pytest.mark.parametrize("change", [delete_old, add_old_without_stamp])
@pytest.mark.parametrize("during_run", [False, True])
def test_count_change_outside_the_window_falls_back_to_the_full_read(world, capsys, change, during_run):
    server, _ = world
    server.advance(minutes=45)
    client = IncrementalRevisionClient(server)
    if during_run:
        epochs(client)
    change(server)
    server.advance(seconds=61)
    assert epochs(client) == epochs(server)
    out = capsys.readouterr().out
    assert "document count changed outside the window" in out and "dashboard_revision_full_fallback" not in out


def test_deleted_newest_setting_is_refilled(world, capsys):
    server, _ = world
    server.advance(minutes=45)
    client = IncrementalRevisionClient(server)
    epochs(client)
    delete_old_setting_tail(server)
    assert epochs(client) == epochs(server)


def silent_rewrite(server):
    """時刻も件数も変わらない、古い日付の書換え。"""
    server.put("cost_daily", OLD_DAY, {"date": OLD_DAY, "savings_yen": 999, "updated_at": "2026-01-01T00:00:00Z"})


def test_repair_request_forces_one_full_verification(world, capsys):
    server, _ = world
    with rewriting_old_sources(server, "test_repair"):
        silent_rewrite(server)
    server.advance(minutes=45)
    client, event, events = import_and_compare(server, capsys)
    assert event["mode"] == "bootstrap"
    assert [row["reason"] for row in events if row["event"] == "dashboard_revision_full_verification"] == ["full verification was requested"]
    client.save_checkpoint()
    server.advance(minutes=45)
    assert import_and_compare(server, capsys)[1]["mode"] == "recent_window"


def test_silent_old_rewrite_is_found_by_the_periodic_full_verification(world, capsys):
    server, _ = world
    server.advance(minutes=45)
    silent_rewrite(server)
    client = IncrementalRevisionClient(server)
    assert epochs(client) != epochs(server)
    client.save_checkpoint()
    server.advance(hours=71, minutes=30)
    _, event, events = import_and_compare(server, capsys)
    assert event["mode"] == "bootstrap"
    assert any(row.get("reason") == "verification_expired" for row in events)


def test_failed_request_never_stops_the_repair(capsys):
    broken = SimpleNamespace(collection=lambda _: (_ for _ in ()).throw(TimeoutError()))
    request_full_check(broken, "test")
    captured = capsys.readouterr()
    assert captured.out == "" and "full_check_request_failed" in captured.err


@pytest.mark.parametrize("moment", ["2026-12-28T14:59:50+00:00", "2026-12-28T15:00:10+00:00",
                                    "2026-12-31T14:59:50+00:00", "2026-12-31T15:00:10+00:00"])
def test_day_rollover_and_month_start(world, capsys, moment):
    server, _ = world
    server.clock = datetime.fromisoformat(moment)
    client = IncrementalRevisionClient(server)
    expired = server.clock - NOW > timedelta(hours=72)
    epochs(client)
    server.advance(seconds=30)
    write(server, "monitoring_samples", "2027-01-01T00:00:00", ts="2027-01-01T00:00:00")
    assert epochs(client) == epochs(server)
    modes = {json.loads(line).get("mode") for line in capsys.readouterr().out.splitlines()}
    assert ("bootstrap" in modes) is expired


@pytest.mark.parametrize("damage", ["absent", "old_schema", "checksum"])
def test_unusable_checkpoint_uses_the_full_path_once(world, capsys, damage):
    server, bucket = world
    server.advance(minutes=45)
    if damage == "absent":
        bucket.saved = None
    elif damage == "checksum":
        bucket.saved = (bucket.saved[0], {"sha256": "wrong"}, bucket.saved[2])
    else:
        import gzip
        import hashlib
        old = json.loads(gzip.decompress(bucket.saved[0]))
        raw = json.dumps({**old, "schema": 1}).encode()
        bucket.saved = (gzip.compress(raw), {"sha256": hashlib.sha256(raw).hexdigest()}, bucket.saved[2])
    client, event, _ = import_and_compare(server, capsys)
    assert event["mode"] == "bootstrap"
    client.save_checkpoint()
    server.advance(minutes=45)
    assert import_and_compare(server, capsys)[1]["mode"] == "recent_window"


@pytest.mark.parametrize("broken", ["count", "query"])
def test_failed_narrow_path_falls_back_in_the_same_run(world, capsys, broken):
    server, _ = world
    server.advance(minutes=45)

    def fail(value):
        if broken == "count" or any(row[0] == "updated_at" for row in value.filters):
            raise ValueError("unavailable")
    setattr(server, "before_" + broken, fail)
    client = IncrementalRevisionClient(server)
    observed = epochs(client)
    server.before_count = server.before_query = lambda _: None
    assert observed == epochs(server)
    out = capsys.readouterr().out
    assert '"reason": "window_failed"' in out and "dashboard_revision_full_fallback" not in out


def test_recent_checkpoint_resumes_every_collection_without_rereading(world, capsys):
    server, _ = world
    server.advance(minutes=10)
    silent_rewrite(server)
    client = IncrementalRevisionClient(server)
    client.metadata_view()
    assert server.listens[-1] == 12 and server.total() < 60
    assert epochs(client) == epochs(server)


def test_saved_window_keeps_only_forty_settings_and_the_verification_time(world):
    server, _ = world
    server.advance(minutes=45)
    client = IncrementalRevisionClient(server)
    client.metadata_view()
    new_setting(server)
    client.metadata_view()
    saved = json.loads(encode_state(client.state, "owned"))
    assert len(saved["rows"]["settings_events"]) == 40 and "event-99" in saved["rows"]["settings_events"]
    assert saved["resume_token"] == "" and saved["full_read_time"].startswith("2026-12-28T03:00")
