"""30日より前の元データが変わっても、実績の取り込みを止めずに履歴を1回だけ作り直す。"""
from __future__ import annotations

import base64
import copy
import gzip
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.dashboard import date_snapshots, snapshots
from app.dashboard.incremental_revisions import IncrementalRevisionClient
from test_dashboard_publication_generation import PublicationBlob, RevisionClient, RevisionDocument, adopted_payload

STAMP = datetime(2026, 10, 11, 3, tzinfo=timezone.utc)


class _StoredBlob(PublicationBlob):
    def download_as_bytes(self, *, if_generation_match, **_kwargs):
        assert int(self.previous[0]) == if_generation_match
        return self.uploads[-1][0]


@pytest.fixture
def published(monkeypatch):
    """画面用データを公開し終えた直後の状態。"""
    monkeypatch.setenv("DATA_BACKEND", "firestore")
    monkeypatch.setenv("DASHBOARD_SNAPSHOT_GCS_PREFIX", "gs://test/dashboard")
    client = RevisionClient()
    plan, bootstrap = adopted_payload()
    client.rows["control_plan_current"] = [RevisionDocument(plan.target_date, {"payload": json.dumps(plan.to_document())}, STAMP)]
    client.rows["sunshine_daily"] = [
        RevisionDocument(day, {"date": day, "weather": "晴れ"}, STAMP) for day in ("2026-08-01", "2026-10-10")]
    blobs = {kind: _StoredBlob() for kind in ("bootstrap", "history")}
    storage = SimpleNamespace(bucket=lambda _: SimpleNamespace(
        blob=lambda name: blobs["history" if "history" in name else "bootstrap"]))
    monkeypatch.setattr(date_snapshots.storage, "Client", lambda: storage)
    builds = []

    def build(db_path):
        builds.append(db_path)
        weather = {row.id: row.value["weather"] for row in client.rows["sunshine_daily"]}
        return {"bootstrap": copy.deepcopy(bootstrap), "history": {"meta": {"snapshot_kind": "history"}, "pv_daily": [
            {"date": day, "weather": weather[day]} for day in sorted(weather)]}}

    monkeypatch.setattr(snapshots, "build_dashboard_snapshot_payloads", build)
    identity = {"target_date": plan.target_date, "generated_at": json.loads(plan.raw_json)["generated_at"],
                "control_version_id": plan.version_id, "raw_plan_sha256": plan.sha256}
    for kind, payload in build(None).items():
        snapshots._upload_artifact(
            snapshots.artifact_from_payload(kind, payload), storage_client=storage, publication_identity=identity,
            source_epoch=snapshots._read_dashboard_source_epoch(client, history_scope=kind == "history"),
            source_client=client, history_scope=kind == "history")
    builds.clear()
    return client, blobs, builds


def _backfill_old_weather(client) -> None:
    client.rows["sunshine_daily"].append(
        RevisionDocument("2026-08-02", {"date": "2026-08-02", "weather": "くもり"}, STAMP + timedelta(hours=1)))


def test_old_weather_backfill_rebuilds_history_once_and_continues(published, capsys):
    client, blobs, builds = published
    _backfill_old_weather(client)
    captured = date_snapshots.capture_date_refresh(client, "2026-10-11")

    # 新しい履歴を基準に取り込みを続け、補充した天気も画面用データに入る。
    assert captured["payloads"]["history"]["pv_daily"] == [
        {"date": "2026-08-01", "weather": "晴れ"}, {"date": "2026-08-02", "weather": "くもり"},
        {"date": "2026-10-10", "weather": "晴れ"}]
    assert len(builds) == 1 and len(blobs["history"].uploads) == 2
    assert len(blobs["bootstrap"].uploads) == 1, "初期表示のデータは作り直さない"
    epoch = json.loads(gzip.decompress(base64.b64decode(blobs["history"].metadata["source_epoch"])))
    assert epoch["retained/sunshine_daily"].split("|")[1] == "2"
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    required = next(event for event in events if event["event"] == "dashboard_history_rebuild_required")
    assert required["changed_sources"] == ["sunshine_daily"]

    # 次の取り込みでは差がないので、作り直しは起きない。
    date_snapshots.capture_date_refresh(client, "2026-10-11")
    assert len(builds) == 1 and len(blobs["history"].uploads) == 2


def test_unchanged_history_is_never_rebuilt(published):
    client, blobs, builds = published
    date_snapshots.capture_date_refresh(client, "2026-10-11")
    assert builds == [] and len(blobs["history"].uploads) == 1


def test_history_is_not_rebuilt_repeatedly_within_one_import(published):
    client, blobs, builds = published
    _backfill_old_weather(client)
    with pytest.raises(ValueError, match="no repeated rebuild"):
        date_snapshots.capture_date_refresh(client, "2026-10-11", history_rebuilt=True)
    assert builds == [] and len(blobs["history"].uploads) == 1


def test_recent_unpublished_change_still_stops_before_any_rebuild(published):
    client, blobs, builds = published
    _backfill_old_weather(client)
    client.rows["forecast_hourly"][0].update_time += timedelta(seconds=1)
    with pytest.raises(ValueError, match="bootstrap is stale"):
        date_snapshots.capture_date_refresh(client, "2026-10-11")
    assert builds == [] and len(blobs["history"].uploads) == 1


class _RequestedCheck(IncrementalRevisionClient):
    """修復ツールの依頼で全件を照合し終えた取込みの状態。"""

    def __init__(self, native):
        super().__init__(native)
        self.full_check_honored = True

    def read_epoch(self, **scope):
        return snapshots._read_dashboard_source_epoch(self.native, **scope)

    def verified_reads(self, purpose, *, seconds=60.0):
        return self.native


@pytest.mark.parametrize("still_changing", [False, True])
def test_requested_repair_rebuilds_both_views_once_instead_of_failing(published, monkeypatch, capsys, still_changing):
    client, blobs, builds = published
    _backfill_old_weather(client)
    client.rows["sunshine_daily"][1].update_time += timedelta(seconds=1)
    _, bootstrap = adopted_payload()
    monkeypatch.setattr(snapshots, "load_dashboard_slice", lambda *_, **__: object())
    monkeypatch.setattr(snapshots, "build_bootstrap_payload", lambda _: copy.deepcopy(bootstrap))
    if still_changing:
        original = date_snapshots.write_dashboard_snapshots

        def publish_then_change(*args, **kwargs):
            original(*args, **kwargs)
            client.rows["sunshine_daily"][1].update_time += timedelta(seconds=1)

        monkeypatch.setattr(date_snapshots, "write_dashboard_snapshots", publish_then_change)
        with pytest.raises(ValueError, match="bootstrap is stale"):
            date_snapshots.capture_date_refresh(_RequestedCheck(client), "2026-10-11")
        assert len(blobs["bootstrap"].uploads) == 2 and builds == []
        return
    captured = date_snapshots.capture_date_refresh(_RequestedCheck(client), "2026-10-11")
    assert len(blobs["bootstrap"].uploads) == 2 and len(blobs["history"].uploads) == 2 and len(builds) == 1
    assert [row["date"] for row in captured["payloads"]["history"]["pv_daily"]] == ["2026-08-01", "2026-08-02", "2026-10-10"]
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [event["changed_sources"] for event in events if event["event"] == "dashboard_bootstrap_rebuild_required"] == [["bounds_sunshine_daily", "sunshine_daily"]]
