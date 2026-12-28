"""照合済みの内容からの読取りが、Firestoreを直接読んだ結果と同じで、件数が少ないことを確かめる。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
from types import SimpleNamespace

import pytest
from google.cloud.firestore_v1.base_query import FieldFilter

from app.backup import drive
from app.dashboard import snapshots
from app.dashboard.incremental_revisions import IncrementalRevisionClient, open_verified_reads
from app.dashboard.verified_reads import VerifiedReadClient
from app.operations import firestore as firestore_ops
from app.operations import dashboard_validation_projection as projection
from app.operations import sync
from app.operations.cost_daily import DailyCostPolicy
from revision_world import OLD_DAY, world as world, write

QUERIES = {
    "billing_period": lambda c: c.collection("monitoring_samples").where(filter=FieldFilter("ts", ">=", "2026-11-20T00:00:00"))
    .where(filter=FieldFilter("ts", "<", "2026-12-28T00:00:00")).order_by("ts"),
    "older_page": lambda c: c.collection("monitoring_samples").where("ts", "<", "2026-11-20T00:00:00")
    .order_by("ts", direction="DESCENDING").limit(7),
    "unordered_range": lambda c: c.collection("forecast_hourly_snapshots").where("date", ">=", "2026-12-01").where("date", "<=", "2026-12-20").limit(9),
    "listed_days": lambda c: c.collection("forecast_hourly_snapshots").where("date", "in", ["2026-12-03", "2026-11-11"]),
    "one_day": lambda c: c.collection("forecast_hourly").where("date", "==", "2026-12-03"),
    "whole": lambda c: c.collection("cost_daily"),
    "ordered_whole": lambda c: c.collection("model_parameters").order_by("name"),
    "newest": lambda c: c.collection("battery_daily_metrics").order_by("date").limit_to_last(1),
    "settings_tail": lambda c: c.collection("settings_events").order_by("recorded_at").limit_to_last(40),
    "selected": lambda c: c.collection("monitoring_samples").where("ts", "<", "2026-11-05").order_by("ts").select(["ts", "missing"]),
    # 照合済みの内容では答えない形。直接読んで同じ結果になる。
    "settings_all": lambda c: c.collection("settings_events").order_by("recorded_at"),
    "number": lambda c: c.collection("forecast_hourly").where("hour", ">=", 12).order_by("hour").limit(5),
    "plans": lambda c: c.collection("night_charge_plans").where("date", ">=", "2026-12-20"),
}


def read(query):
    return [(row.id, row.to_dict(), str(row.update_time)) for row in query.get()]


@pytest.mark.parametrize("name", QUERIES)
def test_each_production_query_matches_firestore(world, name):
    server, _ = world
    reads = open_verified_reads(server, "test")
    assert isinstance(reads, VerifiedReadClient)
    expected = read(QUERIES[name](server))
    if name == "selected":
        expected = [(key, {"ts": value["ts"]}, stamp) for key, value, stamp in expected]
    server.billed.clear()
    assert expected and read(QUERIES[name](reads)) == expected
    assert (server.total() == 0) is (name not in ("settings_all", "number", "plans"))


def test_own_write_is_visible_and_readers_cannot_change_the_saved_value(world):
    server, _ = world
    reads = open_verified_reads(server, "first")
    row = next(iter(reads.collection("cost_daily").where("date", "==", OLD_DAY).stream()))
    row.to_dict()["date"] = "broken"
    row.reference.set({"savings_yen": 5}, merge=True)
    again = read(open_verified_reads(server, "second").collection("cost_daily").where("date", "==", OLD_DAY))
    assert again[0][1]["savings_yen"] == 5 and again[0][1]["date"] == OLD_DAY


def test_collection_with_a_value_json_cannot_restore_is_read_directly(world):
    server, _ = world
    write(server, "cost_daily", "2026-12-28", date="2026-12-28", measured=datetime(2026, 12, 28, tzinfo=timezone.utc))
    client = IncrementalRevisionClient(server)
    reads = client.verified_reads("test")
    assert read(reads.collection("cost_daily")) == read(server.collection("cost_daily"))
    client.save_checkpoint()
    assert read(IncrementalRevisionClient(server).verified_reads("next").collection("cost_daily")) == read(server.collection("cost_daily"))


@pytest.mark.parametrize("damage", ["absent", "expired", "count"])
def test_reader_without_a_usable_checkpoint_reads_directly_instead_of_everything(world, capsys, damage):
    server, bucket = world
    if damage == "absent":
        bucket.saved = None
    elif damage == "expired":
        server.advance(days=30, hours=1)
    else:
        server.advance(minutes=45)
        server.delete("cost_daily", OLD_DAY)
    server.billed.clear()
    assert open_verified_reads(server, "test") is server
    assert server.total() < 100
    assert "dashboard_verified_reads_fallback" in capsys.readouterr().out


def test_environment_without_a_checkpoint_location_is_unchanged(world, monkeypatch):
    server, _ = world
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_GCS_PREFIX")
    monkeypatch.delenv("NIGHT_PLAN_ARCHIVE_GCS_PREFIX", raising=False)
    server.billed.clear()
    assert open_verified_reads(server, "test") is server and server.billed == []


@pytest.mark.parametrize("world", [True], indirect=True)
def test_backup_contains_the_same_documents_without_rereading_history(world, monkeypatch):
    server, bucket = world
    monkeypatch.setattr(drive, "open_firestore", lambda: server)
    monkeypatch.setattr(drive, "embed_plan_detail", lambda row, **_: row)
    monkeypatch.setattr(drive, "export_ideal_max_ledger", lambda _: None)
    captured_at = datetime(2026, 12, 28, tzinfo=timezone.utc)
    server.advance(hours=7)
    server.billed.clear()
    expected = drive.build_firestore_snapshot(server, captured_at=captured_at)
    direct = server.total()
    server.billed.clear()
    generation = bucket.saved[2]
    assert drive.build_firestore_snapshot(captured_at=captured_at) == expected
    assert server.total() < direct / 5 and bucket.saved[2] == generation + 1


def test_validation_sync_builds_the_same_sqlite_copy(world, monkeypatch, tmp_path):
    server, bucket = world
    monkeypatch.setattr(sync, "_open_firestore_client", lambda **_: server)
    monkeypatch.setattr(projection, "_open_firestore_client", lambda **_: server)
    server.advance(minutes=45)
    generation = bucket.saved[2]

    def copy(name):
        path = tmp_path / name
        server.billed.clear()
        counts = sync.sync_firestore_to_sqlite(sqlite_path=path)
        # 同じ全期間を使う後段の補完も、直接読み直さない。
        projection.project_forecast_plan_battery_rows(sqlite_path=path)
        with sqlite3.connect(path) as connection:
            return counts, list(connection.iterdump()), server.total()
    verified = copy("verified.db")
    monkeypatch.delenv("DASHBOARD_SNAPSHOT_GCS_PREFIX")
    direct = copy("direct.db")
    assert verified[:2] == direct[:2] and verified[2] < direct[2] / 4
    # 検証は読取り専用で、本番の照合結果を書き換えない。
    assert bucket.saved[2] == generation


@pytest.mark.parametrize("world", [True], indirect=True)
def test_cost_recalculation_writes_the_same_result_from_verified_rows(world):
    server, _ = world
    policy = DailyCostPolicy.__new__(DailyCostPolicy)
    saved = {}

    def recalculate(client):
        writes = []
        batch = SimpleNamespace(set=lambda ref, value, merge: writes.append((ref.id, value)), commit=lambda **_: [])
        proxy = SimpleNamespace(collection=client.collection, batch=lambda: batch)
        firestore_ops.recalc_cost_daily_from(proxy, start_date="2026-12-01", end_ts="2026-12-29T00:00:00", policy=policy,
                                            updated_at="now", write_dates={"2026-12-28"})
        return writes
    original = firestore_ops.calculate_daily_costs
    try:
        def capture(intervals, _policy):
            saved.setdefault("intervals", []).append(list(intervals))
            return []
        firestore_ops.calculate_daily_costs = capture
        recalculate(server)
        write(server, "monitoring_samples", "2026-12-28T11:30:00", ts="2026-12-28T11:30:00", load_kwh=7.0)
        client = IncrementalRevisionClient(server)
        client.metadata_view()
        reads = client.verified_reads("cost_recalculation")
        server.billed.clear()
        recalculate(reads)
        assert server.total() == 0
        recalculate(server)
    finally:
        firestore_ops.calculate_daily_costs = original
    before, verified, direct = saved["intervals"]
    assert verified == direct != before and len(direct) == 28 * 48




@pytest.fixture
def publication(world, monkeypatch):
    server, bucket = world
    server.advance(minutes=45)
    server.billed.clear()
    monkeypatch.setenv("DATA_BACKEND", "firestore")
    monkeypatch.setattr("app.dashboard.firestore_repository._open_dashboard_firestore_client", lambda: server)
    return server, bucket


def test_forecast_publication_shares_one_verification(publication, monkeypatch):
    server, bucket = publication
    epochs = []

    def once(_db, *, source_client, **_):
        for _ in range(4):
            epochs.append(snapshots._read_dashboard_source_epoch(source_client, history_scope=False))
        return {"bootstrap": {}}
    monkeypatch.setattr(snapshots, "_write_dashboard_snapshots_once", once)
    assert snapshots.write_dashboard_snapshots("unused", published_plan=object()) == {"bootstrap": {}}
    assert server.total() < 150 and bucket.saved[2] == 2
    assert epochs == [snapshots._read_dashboard_source_epoch(server, history_scope=False)] * 4


def test_forecast_publication_rejection_is_rechecked_once_against_everything(publication, monkeypatch, capsys):
    server, bucket = publication
    states = []

    def once(_db, *, source_client, **_):
        _, stats = source_client.metadata_view()
        states.append(stats["mode"])
        raise ValueError("dashboard actuals source epoch cannot regress")
    monkeypatch.setattr(snapshots, "_write_dashboard_snapshots_once", once)
    with pytest.raises(ValueError, match="cannot regress"):
        snapshots.write_dashboard_snapshots("unused", published_plan=object())
    assert states == ["recent_window", "bootstrap"] and bucket.saved[2] == 1
    assert any(json.loads(line).get("reason") == "publication_rejected" for line in capsys.readouterr().out.splitlines())
