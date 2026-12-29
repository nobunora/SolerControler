"""Explicit date-only refresh of existing materialized views.

Untouched dates are copied, not regenerated. Baseline source epochs and outside-
date revisions must remain proven. Only a change older than the retained history
boundary republishes the history view once, before any actual is saved.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import gzip
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from google.cloud import storage

from app.dashboard.aggregation import _build_cost_monthly
from app.dashboard.data import clear_dashboard_cache, load_dashboard_slice
from app.dashboard.incremental_revisions import IncrementalRevisionClient
from app.dashboard.revision_reader import RevisionSnapshot
from app.dashboard.snapshots import (
    BOOTSTRAP_KIND, HISTORY_KIND, _DAILY_SERIES, _battery_health, _parse_gs_uri,
    _payload_from_slice, _read_dashboard_source_epoch, _upload_artifact,
    _validate_publication_payload, _verified_slice_source, artifact_from_payload, snapshot_gcs_uri, write_dashboard_history_snapshot,
    write_dashboard_snapshots,
)
from app.separated_runtime.plan import PublishedPlan

_DB_PATH = Path("artifacts/solar_monitor.db")
# 取り込みジョブ全体の制限600秒のうち、履歴の作り直しに使える上限。
_HISTORY_REBUILD_SECONDS = 150.0


def _outside_epoch(client: Any, target_date: str, *, revision_snapshot: RevisionSnapshot | None = None) -> dict[str, str]:
    epoch = _read_dashboard_source_epoch(client, history_scope=True, excluded_dates=frozenset({target_date}),
                                         revision_snapshot=revision_snapshot)
    # The full battery_daily_metrics group above proves every unselected row.
    # A latest-row selector changes naturally when a new target day is inserted.
    return {key: value for key, value in epoch.items()
            if key != "latest_battery" and not key.startswith(("bounds_", "scope/", "history_", "retained/", "compare_retained/"))}


def _assert_current_plan(client: Any, identity: dict[str, str]) -> PublishedPlan:
    saved = client.collection("control_plan_current").document(identity["target_date"]).get(timeout=4, retry=None).to_dict() or {}
    plan = PublishedPlan.from_document(json.loads(saved["payload"]), target_date=identity["target_date"])
    if plan.version_id != identity["control_version_id"] or plan.sha256 != identity["raw_plan_sha256"]:
        raise ValueError("adopted plan changed; no publication from an obsolete import baseline")
    return plan


def _target_plan_version(client: Any, target_date: str) -> str | None:
    snapshot = client.collection("control_plan_current").document(target_date).get(timeout=4, retry=None)
    if not snapshot.exists:
        return None
    saved = snapshot.to_dict() or {}
    return PublishedPlan.from_document(json.loads(saved["payload"]), target_date=target_date).version_id


def _capture_refresh_plans(client: Any, target_date: str, identity: dict[str, str]) -> str | None:
    _assert_current_plan(client, identity)
    version = identity["control_version_id"] if target_date == identity["target_date"] else _target_plan_version(client, target_date)
    if target_date > identity["target_date"] and version is not None:
        raise ValueError("new-day plan was adopted before its display; wait for its publication")
    return version


def _assert_refresh_plans(client: Any, target_date: str, captured: dict[str, Any]) -> None:
    _assert_current_plan(client, captured["identity"])
    if target_date != captured["identity"]["target_date"] and _target_plan_version(client, target_date) != captured["target_plan_version"]:
        raise ValueError("target-day plan changed during import; no mixed plan publication")


def capture_date_refresh(client: Any, target_date: str, *, history_rebuilt: bool = False,
                         bootstrap_rebuilt: bool = False) -> dict[str, Any]:
    remote = storage.Client()
    payloads = {}
    epochs = {}
    identity = {}
    for kind in (BOOTSTRAP_KIND, HISTORY_KIND):
        bucket, name = _parse_gs_uri(snapshot_gcs_uri(kind))
        blob = remote.bucket(bucket).blob(name)
        blob.reload(timeout=4, retry=None)
        raw = gzip.decompress(blob.download_as_bytes(raw_download=True, if_generation_match=int(blob.generation), timeout=4, retry=None))
        metadata = blob.metadata or {}
        if hashlib.sha256(raw).hexdigest() != metadata.get("sha256"):
            raise ValueError("date refresh baseline checksum mismatch")
        payloads[kind] = json.loads(raw)
        epochs[kind] = json.loads(gzip.decompress(base64.b64decode(metadata["source_epoch"])))
        if kind == BOOTSTRAP_KIND:
            identity = {key: metadata[key] for key in ("target_date", "generated_at", "control_version_id", "raw_plan_sha256")}
    target_plan_version = _capture_refresh_plans(client, target_date, identity)
    history = epochs[HISTORY_KIND]
    boundary = history.get("history_retained_before")
    if not boundary:
        raise ValueError("history provenance is missing; explicit history repair required")
    # These three views describe one baseline, not three points in time. Read
    # the widest ranges first; discard this snapshot before any import writes.
    revision_snapshot = RevisionSnapshot()
    full = _read_dashboard_source_epoch(client, history_scope=True, history_compare_before=boundary,
                                         revision_snapshot=revision_snapshot)
    baseline = epochs[BOOTSTRAP_KIND]
    observed = _read_dashboard_source_epoch(client, history_scope=bool(baseline.get("history_retained_before")),
                                            history_compare_before=baseline.get("history_compare_before"),
                                            revision_snapshot=revision_snapshot)
    old = {key.removeprefix("retained/"): value for key, value in history.items() if key.startswith("retained/")}
    current = {key.removeprefix("compare_retained/"): value for key, value in full.items() if key.startswith("compare_retained/")}
    if ((observed != baseline or old != current) and isinstance(client, IncrementalRevisionClient)
            and client.require_full_verification("published_baseline_differs")):
        # 公開側だけが古い日付の書換えを先に見た場合がある。全件照合の結果で判断し直す。
        return capture_date_refresh(client, target_date, history_rebuilt=history_rebuilt, bootstrap_rebuilt=bootstrap_rebuilt)
    if observed != baseline and isinstance(client, IncrementalRevisionClient) and client.full_check_honored and not bootstrap_rebuilt:
        # 修復ツールの依頼を取込みが先に受けた場合。止めると次の計画の公開まで失敗が続くため、
        # 採用中の計画のまま初期表示を1回だけ作り直す。依頼のない食い違いは従来どおり止める。
        print(json.dumps({"event": "dashboard_bootstrap_rebuild_required", "stage": "actual_import_baseline",
                          "reason_code": "repair_requested",
                          "changed_sources": sorted(key for key in observed.keys() | baseline.keys() if observed.get(key) != baseline.get(key))}),
              flush=True)
        write_dashboard_snapshots(_DB_PATH, published_plan=_assert_current_plan(client, identity),
                                  storage_client=remote, source_client=client)
        return capture_date_refresh(client, target_date, history_rebuilt=history_rebuilt, bootstrap_rebuilt=True)
    if observed != baseline:
        raise ValueError("existing bootstrap is stale; reconcile dates explicitly before import")
    if old != current:
        if history_rebuilt:
            raise ValueError("history changed again after its rebuild; no repeated rebuild")
        # 45日前まで遡る天気の自動補充などで、履歴に写した古い日付の元データが変わった場合。
        # 実績を保存する前に履歴だけを1回作り直し、新しい履歴を基準に確認をやり直す。
        print(json.dumps({"event": "dashboard_history_rebuild_required", "stage": "actual_import_baseline",
                          "reason_code": "retained_source_changed",
                          "changed_sources": sorted(key for key in old.keys() | current.keys() if old.get(key) != current.get(key))}),
              flush=True)
        result = write_dashboard_history_snapshot(
            _DB_PATH, published_plan=_assert_current_plan(client, identity), storage_client=remote,
            source_client=client, deadline=time.monotonic() + _HISTORY_REBUILD_SECONDS)
        print(json.dumps({"event": "dashboard_history_rebuilt", "stage": "actual_import_baseline",
                          "status": result["status"], "gzip_bytes": result["gzip_bytes"]}), flush=True)
        return capture_date_refresh(client, target_date, history_rebuilt=True, bootstrap_rebuilt=bootstrap_rebuilt)
    # Recent history may legitimately lag the bootstrap (the client keeps the
    # bootstrap copy). Retained older source revisions above must still match.
    # Never rebuild those unselected recent rows as a side effect of this import.
    return {"storage": remote, "payloads": payloads, "identity": identity,
            "target_plan_version": target_plan_version,
            "outside_epoch": _outside_epoch(client, target_date, revision_snapshot=revision_snapshot)}


def merge_date_payload(previous: dict[str, Any], fresh: dict[str, Any], target_date: str) -> dict[str, Any]:
    result = deepcopy(previous)
    for field in (*_DAILY_SERIES, "forecast_hourly", "daily_reviews"):
        if field == "forecast_hourly" and previous.get("meta", {}).get("snapshot_kind") == HISTORY_KIND:
            # History intentionally does not carry hourly bulk data.
            continue
        old = [row for row in previous.get(field, []) if row.get("date") != target_date]
        updated = [row for row in fresh.get(field, []) if row.get("date") == target_date]
        if updated:
            originals = {(str(row.get("date")), row.get("hour")): row for row in previous.get(field, [])}
            updated = [dict(row) for row in updated]
            for row in updated:
                for key, value in originals.get((str(row.get("date")), row.get("hour")), {}).items():
                    if key.startswith(("forecast_", "retained_forecast_", "planned_")) and row.get(key) is None:
                        row[key] = value
            result[field] = sorted([*old, *updated], key=lambda row: (str(row.get("date")), int(row.get("hour") or 0)))
    meta = result.setdefault("meta", {})
    meta["snapshot_updated_dates"] = [target_date]
    for key in ("global_newest_date", "newest_loaded_date"):
        fresh_bound = fresh.get("meta", {}).get(key)
        if fresh_bound:
            meta[key] = max(str(meta.get(key) or ""), str(fresh_bound))
    reviews = result.get("daily_reviews", [])
    if reviews and target_date >= str(result.get("daily_review", {}).get("date") or ""):
        result["daily_review"] = max(reviews, key=lambda row: str(row.get("date") or ""))
    return result


def publish_date_refresh(client: Any, target_date: str, captured: dict[str, Any]) -> None:
    _assert_refresh_plans(client, target_date, captured)
    if _outside_epoch(client, target_date) != captured["outside_epoch"]:
        raise ValueError("another source date changed; no automatic multi-date regeneration")
    clear_dashboard_cache()
    fresh = _payload_from_slice(load_dashboard_slice(_DB_PATH, end_date=target_date,
                                                    window_days=1, include_static=True, **_verified_slice_source(client)))
    payloads = {kind: merge_date_payload(previous, fresh, target_date)
                for kind, previous in captured["payloads"].items()}
    # Keep every unselected history row byte-for-byte equivalent to its prior value.
    history = payloads[HISTORY_KIND]
    costs = {row["date"]: row for row in history.get("cost_daily", [])}
    # Match the browser's recent-bootstrap precedence. Older history must not
    # roll back monthly totals after the scheduled job refreshed recent days.
    costs.update({row["date"]: row for row in payloads[BOOTSTRAP_KIND].get("cost_daily", [])})
    payloads[BOOTSTRAP_KIND]["cost_monthly"] = _build_cost_monthly([costs[day] for day in sorted(costs)])
    payloads[BOOTSTRAP_KIND]["battery_health"] = _battery_health(history, payloads[BOOTSTRAP_KIND])
    identity = captured["identity"]
    saved = client.collection("control_plan_versions").document(identity["control_version_id"]).get(timeout=4, retry=None).to_dict() or {}
    plan = PublishedPlan.from_document(json.loads(saved["payload"]), target_date=identity["target_date"])
    if plan.sha256 != identity["raw_plan_sha256"]:
        raise ValueError("date refresh original mismatch")
    _validate_publication_payload(payloads[BOOTSTRAP_KIND], plan)
    # Bootstrap and history have different native query scopes. Keep each one
    # stable so unchanged forecast revisions are not mistaken for a rollback.
    # New read_time after materialization. Never reuse the pre-save baseline or
    # these rows in the upload's fresh pre/post checks (including CAS retries).
    revision_snapshot = RevisionSnapshot()
    epochs = {kind: _read_dashboard_source_epoch(client, history_scope=kind == HISTORY_KIND,
                                                 revision_snapshot=revision_snapshot)
              for kind in (HISTORY_KIND, BOOTSTRAP_KIND)}
    if _outside_epoch(client, target_date, revision_snapshot=revision_snapshot) != captured["outside_epoch"]:
        raise ValueError("another source date changed during date materialization")
    for kind, payload in payloads.items():
        _assert_refresh_plans(client, target_date, captured)
        _upload_artifact(artifact_from_payload(kind, payload), storage_client=captured["storage"],
                         publication_identity=identity, source_epoch=epochs[kind], source_client=client,
                         history_scope=kind == HISTORY_KIND)
        _assert_refresh_plans(client, target_date, captured)
