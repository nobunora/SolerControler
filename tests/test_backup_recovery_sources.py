"""計画原本以外の、作り直せないデータのバックアップと復元。"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
from types import SimpleNamespace

import pytest

from app.backup.drive import build_firestore_snapshot
from app.backup.plan_snapshot import archive_plan_snapshot, restore_snapshot_payload
from app.forecasting.pv_ideal_max_store import IdealMaxStore
from app.operations import pv_ideal_max
from app.separated_runtime.plan import PublishedPlan
from app.separated_runtime.plan_store import FirestorePlanStore
from tests.test_plan_snapshot_recovery import Firestore, Storage, plan_file
from tests.test_pv_ideal_max_cloud import FakeStorage, geometry, seed  # noqa: F401

DAY = "2026-10-03"


@pytest.fixture(autouse=True)
def _no_archive_prefix(monkeypatch):
    for name in ("PV_IDEAL_MAX_GCS_PREFIX", "NIGHT_PLAN_ARCHIVE_GCS_PREFIX", "DATA_GCS_DAILY_PREFIX"):
        monkeypatch.delenv(name, raising=False)


def _payload(plan: PublishedPlan) -> str:
    # app.separated_runtime.plan_store.FirestorePlanStore.publish と同じ書式。
    return json.dumps(plan.to_document(), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _database(tmp_path):
    """原本2版と、それを指す制御計画を持つFirestoreを作る。"""
    storage, db = Storage(), Firestore()
    plans = []
    for target in (45, 60):
        path = plan_file(tmp_path, target)
        body = json.loads(path.read_bytes())
        body["result"].update(required_night_charge_kwh=7.2, effective_capacity_kwh=10)
        body["note"] = "晴れ 😀"
        path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        archive_plan_snapshot(path, storage=storage, firestore=db, source="planner-generated", prefix="gs://test/plans")
        plans.append(PublishedPlan.from_bytes(path.read_bytes(), target_date=DAY, producer_source_revision="a" * 40,
                                              charge_rate_info={"percent_per_hour": 34.5, "samples": target}, inputs_verified=True))
        db.collection("control_plan_versions").records[plans[-1].version_id] = {"payload": _payload(plans[-1])}
    db.collection("control_plan_current").records[DAY] = {"payload": _payload(plans[-1])}
    return storage, db, plans


def _restored(snapshot, destination, name):
    restore_snapshot_payload(snapshot, destination)
    path = destination / "firestore" / f"{name}.json"
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    return {row.pop("_doc_id"): row for row in rows}


def test_control_plans_drop_the_duplicated_original_and_restore_exactly(tmp_path):
    storage, db, plans = _database(tmp_path)
    snapshot = json.loads(json.dumps(build_firestore_snapshot(db, storage_client=storage)))
    rows = snapshot["collections"]["control_plan_versions"]
    assert snapshot["counts"]["control_plan_versions"] == 2 and snapshot["counts"]["control_plan_current"] == 1
    assert all(row["document_without_raw_json"]["charge_rate_info"]["percent_per_hour"] == 34.5 for row in rows)
    assert all("raw_json" not in row["document_without_raw_json"] and "payload" not in row for row in rows)
    assert snapshot["collections"]["control_plan_current"] == [{"_doc_id": DAY, "control_version_id": plans[-1].version_id}]

    for name in ("control_plan_versions", "control_plan_current"):
        assert _restored(snapshot, tmp_path / name, name) == db.collection(name).records
    # 復元した文書は、制御側の検証もそのまま通る。
    text = _restored(snapshot, tmp_path / "control", "control_plan_current")[DAY]["payload"]
    assert PublishedPlan.from_document(json.loads(text), target_date=DAY) == plans[-1]


@pytest.mark.parametrize("change", ["no_original", "other_field", "other_format", "not_json", "no_payload"])
def test_control_plan_that_cannot_be_rebuilt_is_kept_in_full(tmp_path, change):
    storage, db, plans = _database(tmp_path)
    records = db.collection("control_plan_versions").records
    stored = records[plans[0].version_id]
    if change == "no_original":
        document = json.loads(stored["payload"])
        document["raw_json"] += " "
        stored["payload"] = json.dumps(document)
    elif change == "other_field":
        stored["memo"] = "手動の記録"
    elif change == "other_format":
        stored["payload"] = json.dumps(json.loads(stored["payload"]), indent=1)
    elif change == "not_json":
        stored["payload"] = "broken"
    else:
        records[plans[0].version_id] = {"memo": 1}
    snapshot = build_firestore_snapshot(db, storage_client=storage)
    assert _restored(snapshot, tmp_path / "out", "control_plan_versions") == records


@pytest.mark.parametrize("damage", ["rate", "original", "version"])
def test_damaged_control_plan_backup_is_rejected_before_writing(tmp_path, damage):
    storage, db, _ = _database(tmp_path)
    snapshot = build_firestore_snapshot(db, storage_client=storage)
    collections = snapshot["collections"]
    if damage == "rate":
        collections["control_plan_versions"][0]["document_without_raw_json"]["charge_rate_info"]["percent_per_hour"] = 1
    elif damage == "original":
        collections["control_plan_versions"][0]["plan_sha256"] = "0" * 64
    else:
        collections["control_plan_current"][0]["control_version_id"] = "0" * 64
    with pytest.raises(ValueError, match="backup (current )?control plan"):
        restore_snapshot_payload(snapshot, tmp_path / "out")
    assert not [path for path in (tmp_path / "out").rglob("*") if path.is_file()]


def test_small_collections_are_saved_and_the_newest_generation_wins(tmp_path):
    storage, db, _ = _database(tmp_path)
    db.collection("forecast_hourly_reconstructed").records["r-01"] = {"date": "2026-09-01", "hour": 1, "forecast_pv_kwh": 0.5}
    db.collection("forecast_reconstructions").records["r"] = {"source_plan_sha256": "s"}
    db.collection("night_soc_execution").records["2026-08-28"] = {"status": "running"}
    old = build_firestore_snapshot(db, storage_client=storage)
    db.collection("night_soc_execution").records["2026-08-28"] = {"status": "done"}
    new = build_firestore_snapshot(db, storage_client=storage)
    cumulative = {"backup_type": "data_generations", "generations": [{"snapshot": old}, {"snapshot": new}]}
    for name in ("forecast_hourly_reconstructed", "forecast_reconstructions", "night_soc_execution"):
        assert old["counts"][name] == 1
        assert _restored(cumulative, tmp_path / name, name) == db.collection(name).records


def test_archive_written_before_these_collections_still_restores(tmp_path):
    storage, db, _ = _database(tmp_path)
    snapshot = build_firestore_snapshot(db, storage_client=storage)
    for name in ("forecast_hourly_reconstructed", "forecast_reconstructions", "night_soc_execution",
                 "control_plan_versions", "control_plan_current"):
        del snapshot["collections"][name]
    del snapshot["pv_ideal_max_ledger"]
    assert len(restore_snapshot_payload(snapshot, tmp_path / "out")) == 2


def test_ideal_max_ledger_round_trip(monkeypatch, tmp_path, geometry):  # noqa: F811
    cloud = FakeStorage()
    archive = seed(tmp_path, geometry, cloud)
    monkeypatch.setenv("PV_IDEAL_MAX_GCS_PREFIX", "gs://test/old-archive")
    monkeypatch.setattr(pv_ideal_max, "configured_ideal_max_geometry", lambda: geometry)
    plan_storage, db, _ = _database(tmp_path)
    # 計画原本と台帳は同じclientから読む。両方の偽物を1つにまとめる。
    plan_storage.blobs.update({name: cloud.blob(name) for name in cloud.objects})
    before = dict(cloud.objects)
    snapshot = json.loads(json.dumps(build_firestore_snapshot(db, storage_client=plan_storage)))
    assert snapshot["pv_ideal_max_ledger"]["status"] == "verified"
    assert snapshot["pv_ideal_max_ledger"]["pointer"] == archive.original
    assert cloud.objects == before

    restore_snapshot_payload(snapshot, tmp_path / "out")
    # 初期化スクリプトの--state-dirとして、そのまま開ける。
    with IdealMaxStore(tmp_path / "out", geometry) as store:
        assert store.connection.execute("SELECT count(*) FROM predictions").fetchone() == (24,)
        assert store.read_current().coefficient == archive.original["coefficient"]

    ledger = snapshot["pv_ideal_max_ledger"]
    ledger["sqlite_gzip_base64"] = base64.b64encode(gzip.compress(b"changed")).decode()
    with pytest.raises(ValueError, match="ledger checksum mismatch"):
        restore_snapshot_payload(snapshot, tmp_path / "bad")
    ledger["pointer"]["fingerprint"] = "../outside"
    with pytest.raises(ValueError, match="ledger identity"):
        restore_snapshot_payload(snapshot, tmp_path / "bad")


def test_unreadable_ledger_does_not_stop_the_backup(monkeypatch, tmp_path, geometry, capsys):  # noqa: F811
    cloud = FakeStorage()
    seed(tmp_path, geometry, cloud)
    name = next(name for name in cloud.objects if "/snapshots/" in name)
    cloud.objects[name] = (cloud.objects[name][0], gzip.compress(b"broken"))
    monkeypatch.setenv("PV_IDEAL_MAX_GCS_PREFIX", "gs://test/old-archive")
    monkeypatch.setattr(pv_ideal_max, "configured_ideal_max_geometry", lambda: geometry)
    plan_storage, db, _ = _database(tmp_path)
    plan_storage.blobs.update({key: cloud.blob(key) for key in cloud.objects})
    snapshot = build_firestore_snapshot(db, storage_client=plan_storage)
    assert snapshot["pv_ideal_max_ledger"] == {"status": "unavailable", "error_type": "ValueError"}
    assert snapshot["counts"]["night_plan_decisions"] == 2
    assert json.loads(capsys.readouterr().out)["event"] == "drive_backup_ledger_unavailable"
    assert len([p for p in restore_snapshot_payload(snapshot, tmp_path / "out") if p.parent == tmp_path / "out"]) == 2


def test_publisher_stores_the_payload_format_that_restore_rebuilds(monkeypatch, tmp_path):
    # 復元は「文書ID＝本文のSHA-256」と公開側の書式に依存する。どちらかが変わったらここで気付く。
    class Session:
        def get(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=404)

        def post(self, _url, *, json, **_kwargs):
            self.writes = json["writes"]
            return SimpleNamespace(status_code=200)

    monkeypatch.setenv("FIRESTORE_PROJECT_ID", "test")
    _, _, plans = _database(tmp_path)
    session = Session()
    FirestorePlanStore(session=session).publish(plans[0])
    update = session.writes[0]["update"]
    payload = update["fields"]["payload"]["stringValue"]
    assert payload == _payload(plans[0])
    assert update["name"].rsplit("/", 1)[-1] == hashlib.sha256(payload.encode()).hexdigest()
