"""ほかのバックアップ済みデータから作り直せない復旧用データの保存と復元。

判断の一覧は docs/current/ops/PLAN_SNAPSHOT_RECOVERY_JA.md の「バックアップ範囲」。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

# そのまま保存するもの。いずれも小さく、増えないか、手動の再構成時にだけ増える。
VERBATIM_COLLECTIONS = ("forecast_hourly_reconstructed", "forecast_reconstructions", "night_soc_execution")
CONTROL_VERSIONS = "control_plan_versions"
CONTROL_CURRENT = "control_plan_current"
RECOVERY_COLLECTIONS = (*VERBATIM_COLLECTIONS, CONTROL_VERSIONS, CONTROL_CURRENT)
LEDGER_KEY = "pv_ideal_max_ledger"


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _control_payload(document: Mapping[str, Any], raw_json: str) -> str:
    # FirestorePlanStore.publishと同じ書式。文書IDは、この文字列のSHA-256になる。
    return json.dumps({**document, "raw_json": raw_json}, sort_keys=True, separators=(",", ":"), allow_nan=False)


def compact_control_plans(
    versions: Iterable[tuple[str, dict[str, Any]]],
    current: Iterable[tuple[str, dict[str, Any]]],
    *,
    plan_sha256s: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """計画原本と重複する本文を除き、充電速度などここにしかない値だけを残す。

    元の文字列へ戻せると確かめた文書だけを小さくし、それ以外は全文を保存する。
    """
    version_rows: list[dict[str, Any]] = []
    compacted_ids: set[str] = set()
    for version_id, stored in versions:
        row = {**stored, "_doc_id": version_id}
        try:
            payload = stored["payload"]
            document = json.loads(payload)
            raw_json = document.pop("raw_json")
            plan_sha256 = _sha256(raw_json.encode("utf-8"))
            if (set(stored) == {"payload"} and plan_sha256 in plan_sha256s and _sha256(payload.encode("utf-8")) == version_id
                    and _control_payload(document, raw_json) == payload):
                compacted_ids.add(version_id)
                row = {"_doc_id": version_id, "plan_sha256": plan_sha256, "document_without_raw_json": document}
        except (AttributeError, KeyError, TypeError, ValueError):
            # 想定外の形でもバックアップは止めない。全文が残るので復元できる。
            pass
        version_rows.append(row)
    current_rows: list[dict[str, Any]] = []
    for target_date, stored in current:
        payload = stored.get("payload")
        # 版の文書IDは本文のSHA-256なので、本文が一致する版をそのまま引ける。
        version_id = _sha256(payload.encode("utf-8")) if isinstance(payload, str) else ""
        if version_id in compacted_ids and set(stored) == {"payload"}:
            current_rows.append({"_doc_id": target_date, "control_version_id": version_id})
        else:
            current_rows.append({**stored, "_doc_id": target_date})
    return version_rows, current_rows


def _expand_control_plans(collections: Mapping[str, Any], plans: Mapping[str, str]) -> dict[str, list[dict[str, Any]]]:
    versions: dict[str, dict[str, Any]] = {}
    for row in collections.get(CONTROL_VERSIONS, []):
        version_id = row["_doc_id"]
        if "document_without_raw_json" in row:
            if row["plan_sha256"] not in plans:
                raise ValueError("backup control plan original is missing")
            payload = _control_payload(row["document_without_raw_json"], plans[row["plan_sha256"]])
            if _sha256(payload.encode("utf-8")) != version_id:
                raise ValueError("backup control plan checksum mismatch")
            row = {"payload": payload, "_doc_id": version_id}
        versions[version_id] = row
    current = []
    for row in collections.get(CONTROL_CURRENT, []):
        if "control_version_id" in row:
            if row["control_version_id"] not in versions:
                raise ValueError("backup current control plan version is missing")
            row = {"payload": versions[row["control_version_id"]]["payload"], "_doc_id": row["_doc_id"]}
        current.append(row)
    return {CONTROL_VERSIONS: list(versions.values()), CONTROL_CURRENT: current}


def export_ideal_max_ledger(storage_client: Any | None = None) -> dict[str, Any]:
    """現行の設備のPV上限台帳を、正規の検証を通してから同梱する。

    台帳だけ読めない場合は警告を残して続け、実績や計画のバックアップを止めない。
    """
    try:
        from app.forecasting.pv_ideal_max_cloud import IdealMaxCloudArchive
        from app.operations.pv_ideal_max import configured_ideal_max_geometry, ideal_max_archive_prefix

        prefix = ideal_max_archive_prefix()
        if not prefix:
            return {"status": "uninitialized"}
        if storage_client is None:
            from google.cloud.storage import Client
            storage_client = Client()
        archive = IdealMaxCloudArchive(storage_client, prefix, configured_ideal_max_geometry())
        with tempfile.TemporaryDirectory(prefix="ideal-max-drive-backup-") as temporary:
            store = archive.checkout(Path(temporary))
            if store is None or archive.original is None:
                return {"status": "uninitialized"}
            store.close()
            ledger = store.path.read_bytes()
        if _sha256(ledger) != archive.original["sha256"]:
            raise ValueError("ideal maximum ledger checksum mismatch")
        return {"status": "verified", "pointer": archive.original,
                "sqlite_gzip_base64": base64.b64encode(gzip.compress(ledger, mtime=0)).decode("ascii")}
    except Exception as error:
        print(json.dumps({"event": "drive_backup_ledger_unavailable", "severity": "WARNING",
                          "error_type": type(error).__name__}), flush=True)
        return {"status": "unavailable", "error_type": type(error).__name__}


def _ledger_file(ledger: Mapping[str, Any]) -> tuple[str, bytes]:
    pointer = ledger["pointer"]
    fingerprint = pointer["fingerprint"]
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise ValueError("invalid backup ideal maximum ledger identity")
    content = gzip.decompress(base64.b64decode(ledger["sqlite_gzip_base64"], validate=True))
    if _sha256(content) != pointer["sha256"]:
        raise ValueError("backup ideal maximum ledger checksum mismatch")
    # initialize_pv_ideal_max_cloud.pyの--state-dirへ、そのまま渡せる配置。
    return f"pv_ideal_max/{fingerprint}/ledger.sqlite3", content


def restored_recovery_files(generations: Sequence[tuple[Mapping[str, Any], Mapping[str, str]]]) -> dict[str, bytes]:
    """古い順の(snapshot, SHA別の計画原本)から、復元先の相対パスと内容を作る。

    同じ文書が複数世代にある場合は新しい世代を使う。
    """
    rows: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in RECOVERY_COLLECTIONS}
    files: dict[str, bytes] = {}
    for snapshot, plans in generations:
        collections = snapshot["collections"]
        expanded = {name: collections.get(name, []) for name in VERBATIM_COLLECTIONS} | _expand_control_plans(collections, plans)
        for name, documents in expanded.items():
            rows[name].update({document["_doc_id"]: document for document in documents})
        ledger = snapshot.get(LEDGER_KEY) or {}
        if ledger.get("status") == "verified":
            files = dict([_ledger_file(ledger)])
    for name, by_id in rows.items():
        if by_id:
            text = json.dumps([by_id[key] for key in sorted(by_id)], ensure_ascii=False, separators=(",", ":"))
            files[f"firestore/{name}.json"] = text.encode("utf-8")
    return files
