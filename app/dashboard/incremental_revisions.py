"""Actual-import revision checkpoint owner; ordinary database calls stay native."""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import math
import time
from typing import Any

from google.api_core.exceptions import NotFound

from app.dashboard.revision_changes import NativeRevisionChanges, RevisionResetRequired, RevisionState, SETTINGS_TAIL, SOURCES, age_seconds
from app.dashboard.revision_manifest import ManifestClient, timestamp_key
from app.dashboard.revision_reader import RevisionReader, RevisionSnapshot
from app.dashboard.revision_window import FULL_VERIFICATION_SECONDS, RESUME_SECONDS, RecentRevisionWindow
from app.dashboard.verified_reads import VerifiedReadClient

MAX_COMPRESSED_BYTES = 16 * 1024 * 1024
MAX_RAW_BYTES = 128 * 1024 * 1024


CHECKPOINT_SCHEMA = 3


def encode_state(state: RevisionState, identity: str) -> bytes:
    rows, token = state.rows, state.resume_token
    if state.watch:
        # 範囲だけを監視したtokenは全体の再開に使えない。設定は全件照合と同じ最新40件に絞る。
        settings = sorted(rows["settings_events"].items(), key=lambda item: (str(item[1]["fields"].get("recorded_at", "")), item[0]))
        rows, token = {**rows, "settings_events": dict(settings[-SETTINGS_TAIL:])}, b""
    return json.dumps({"schema": CHECKPOINT_SCHEMA, "identity": identity, "read_time": state.read_time,
                       "full_read_time": state.full_read_time, "window_read_time": state.window_read_time,
                       "resume_token": base64.b64encode(token).decode("ascii"), "rows": rows},
                      sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def decode_state(raw: bytes, identity: str) -> RevisionState:
    if len(raw) > MAX_RAW_BYTES:
        raise ValueError("revision checkpoint is too large")
    value = json.loads(raw)
    if value.get("schema") != CHECKPOINT_SCHEMA or value.get("identity") != identity or set(value["rows"]) != set(SOURCES):
        raise ValueError("revision checkpoint identity or schema mismatch")
    read_time = timestamp_key(value["read_time"])
    full_read_time = value["full_read_time"]
    if full_read_time and timestamp_key(full_read_time) > read_time:
        raise ValueError("revision checkpoint verification is newer than its cursor")
    for name, rows in value["rows"].items():
        if not isinstance(rows, dict) or len(rows) > SOURCES[name][1]:
            raise ValueError("revision checkpoint source limit exceeded")
        for key, row in rows.items():
            if not isinstance(key, str) or not key or "/" in key or not isinstance(row["fields"], dict):
                raise ValueError("invalid revision checkpoint document")
            if "value" in row and not isinstance(row["value"], dict):
                raise ValueError("invalid revision checkpoint document value")
            if timestamp_key(row["updated"]) > read_time:
                raise ValueError("revision checkpoint document is newer than its cursor")
    return RevisionState(value["rows"], value["read_time"], base64.b64decode(value["resume_token"], validate=True),
                         full_read_time, value["window_read_time"])


class IncrementalRevisionClient:
    """Explicit worker-only adapter. No persistent listener or writer interception.

    Each fresh verification advances to a global consistent native Listen point.
    Only the worker's known successful terminal receipt permits save_checkpoint.
    """

    def __init__(self, native: Any, *, allow_full_read: bool = True):
        # Falseなら、保存済みの照合結果を進められないとき全件を読まずに例外で知らせる。
        self.allow_full_read = allow_full_read
        self.native = native
        self.changes = NativeRevisionChanges(native)
        self.state: RevisionState | None = None
        self.loaded = False
        self.blob: Any = None
        self.generation = 0
        self.identity = ""
        self.checkpoint_attempted = False
        # 修復ツールの依頼で全件を照合したか。取込みが画面用データを作り直してよいかの判断に使う。
        self.full_check_honored = False
        self.billed_reads_total = 0
        self.counted_at = (0, 0)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.native, name)

    def _load(self) -> str:
        from google.cloud import storage
        from app.dashboard.snapshots import _parse_gs_uri, dashboard_snapshot_prefix

        self.loaded = True
        self.identity = hashlib.sha256(self.native._database_string.encode()).hexdigest()
        bucket, name = _parse_gs_uri(dashboard_snapshot_prefix().rstrip("/") + "/revision-checkpoint.json.gz")
        self.blob = storage.Client().bucket(bucket).blob(name)
        try:
            self.blob.reload(timeout=4, retry=None)
        except NotFound:
            return "missing_checkpoint"
        self.generation = int(self.blob.generation)
        if self.blob.size > MAX_COMPRESSED_BYTES:
            raise ValueError("compressed revision checkpoint is too large")
        compressed = self.blob.download_as_bytes(raw_download=True, if_generation_match=self.generation, timeout=4, retry=None)
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            raw = stream.read(MAX_RAW_BYTES + 1)
        if hashlib.sha256(raw).hexdigest() != (self.blob.metadata or {}).get("sha256"):
            raise ValueError("revision checkpoint checksum mismatch")
        self.state = decode_state(raw, self.identity)
        return "last_success"

    def metadata_view(self, deadline: float | None = None) -> tuple[ManifestClient, dict[str, Any]]:
        deadline = time.monotonic() + 60 if deadline is None else deadline
        if not math.isfinite(deadline):
            raise ValueError("incremental revision requires a finite deadline")
        origin = "in_process"
        if not self.loaded:
            try:
                origin = self._load()
            except Exception as error:
                origin = "invalid_checkpoint"
                print(json.dumps({"event": "dashboard_revision_checkpoint_rebuild", "reason": origin,
                                  "error_type": type(error).__name__}), flush=True)
        window = RecentRevisionWindow(self.native, lambda: self.changes.timeout(deadline))
        window.counted_at = self.counted_at
        billed_before = self.changes.billed_reads
        reads = 0
        mode = "delta"
        try:
            if origin == "last_success" and self.state is not None:
                self.state, mode = self._advance_checkpoint(self.state, window)
                reads = window.document_reads
            if self.state is None:
                self._require_full_read_allowed()
                self.state, bootstrap_reads = self.changes.bootstrap(deadline)
                reads += bootstrap_reads
                mode = "bootstrap"
            try:
                state, stats = self.changes.refresh(self.state, deadline)
                if state.watch:
                    window.verify_counts(state)
                    mode = "recent_window"
            except Exception as error:
                if not isinstance(error, RevisionResetRequired) and not self.state.watch:
                    raise
                # Existence mismatches/expired positions never certify a partial map.
                print(json.dumps({"event": "dashboard_revision_checkpoint_rebuild", "reason": str(error)[:300],
                                  "error_type": type(error).__name__}), flush=True)
                self._require_full_read_allowed()
                self.state, bootstrap_reads = self.changes.bootstrap(deadline)
                reads += bootstrap_reads
                state, stats = self.changes.refresh(self.state, deadline)
                mode = "rebuild"
        finally:
            # 受信件数が少なくても課金される読取りがあるため、失敗した試行も含めて累計する。
            billed = self.changes.billed_reads - billed_before + window.billed_reads
            self.billed_reads_total += billed
            self.counted_at = window.counted_at
        self.state = state
        stats["document_reads"] += reads
        if stats["reset_targets"]:
            mode = "reset"
        return ManifestClient(state.rows, state.read_time), {
            **stats, "mode": mode, "checkpoint_origin": origin, "full_verified_at": state.verified_at,
            "estimated_billed_reads": billed, "estimated_billed_reads_total": self.billed_reads_total}

    def _require_full_read_allowed(self) -> None:
        if not self.allow_full_read:
            raise RevisionResetRequired("full verification is not allowed for this reader")

    def verified_reads(self, purpose: str, *, seconds: float = 60.0) -> Any:
        """今の時点まで照合した内容を返す読取り口。用意できなければFirestoreへ直接読むclientを返す。"""
        try:
            deadline = time.monotonic() + seconds
            before = self.billed_reads_total
            # 直前に自分が保存した内容まで必ず含めるため、保存より後の時刻を先に確定する。
            anchor = RevisionReader(self.native, lambda: self.changes.timeout(deadline)).read_time
            for _ in range(3):
                view, stats = self.metadata_view(deadline)
                if view.read_time >= anchor:
                    break
            else:
                raise ValueError("verified reads are older than the last write")
            assert self.state is not None
            print(json.dumps({"event": "dashboard_verified_reads", "purpose": purpose, "mode": stats["mode"],
                              "documents": sum(map(len, self.state.rows.values())), "full_verified_at": stats["full_verified_at"],
                              "estimated_billed_reads": self.billed_reads_total - before + 1}), flush=True)
            return VerifiedReadClient(self.native, self.state.rows)
        except Exception as error:
            print(json.dumps({"event": "dashboard_verified_reads_fallback", "purpose": purpose,
                              "error_type": type(error).__name__}), flush=True)
            return self.native

    def _advance_checkpoint(self, state: RevisionState, window: RecentRevisionWindow) -> tuple[RevisionState | None, str]:
        """保存済みの照合結果を安く進める。進められなければNoneを返し、全件照合に任せる。"""
        reason = "verification_expired"
        error_type = None
        if age_seconds(state.verified_at) < FULL_VERIFICATION_SECONDS:
            if window.full_check_requested(state):
                reason, self.full_check_honored = "full verification was requested", True
            elif age_seconds(state.read_time) < RESUME_SECONDS:
                return state, "delta"
            else:
                try:
                    return window.start(state), "recent_window"
                except Exception as error:
                    reason, error_type = str(error)[:300] if isinstance(error, RevisionResetRequired) else "window_failed", type(error).__name__
        print(json.dumps({"event": "dashboard_revision_full_verification", "reason": reason, "error_type": error_type,
                          "full_verified_at": state.verified_at}), flush=True)
        return None, "bootstrap"

    def require_full_verification(self, reason: str) -> bool:
        """範囲だけの照合に基づく食い違いなら、次の照合を全件にしてTrueを返す。全件照合済みならFalse。"""
        if self.state is None or not self.state.full_read_time:
            return False
        print(json.dumps({"event": "dashboard_revision_full_verification", "reason": reason,
                          "full_verified_at": self.state.verified_at}), flush=True)
        self.state = None
        return True

    def read_epoch(self, *, history_scope: bool, deadline: float | None, history_compare_before: str | None,
                   excluded_dates: frozenset[str], revision_snapshot: RevisionSnapshot | None) -> dict[str, str]:
        from app.dashboard.snapshots import _read_dashboard_source_epoch

        deadline = time.monotonic() + 60 if deadline is None else deadline
        try:
            view = revision_snapshot.source_client if revision_snapshot is not None else None
            if view is None:
                view, stats = self.metadata_view(deadline)
                if revision_snapshot is not None:
                    revision_snapshot.source_client = view
            else:
                stats = {"document_reads": 0, "mode": "same_snapshot", "listen_targets": 0,
                         "deleted_documents": 0, "removed_documents": 0, "reset_targets": 0,
                         "bounded_reset_targets": 0, "settings_document_reads": 0,
                         "checkpoint_origin": "in_process"}
            before = view.documents_read
            epoch = _read_dashboard_source_epoch(view, history_scope=history_scope, deadline=deadline,
                history_compare_before=history_compare_before, excluded_dates=excluded_dates, emit_metrics=False)
            logical = view.documents_read - before
            print(json.dumps({"event": "dashboard_source_revisions_read", "stage": "snapshot_producer",
                              "history_scope": history_scope, "components": len(epoch),
                              "cached_documents": max(0, logical - stats["document_reads"]),
                              "logical_document_reads": logical, **stats}), flush=True)
            return epoch
        except Exception as error:
            self.state = None
            if revision_snapshot is not None:
                revision_snapshot.source_client = None
            print(json.dumps({"event": "dashboard_revision_full_fallback", "error_type": type(error).__name__}), flush=True)
            return _read_dashboard_source_epoch(self.native, history_scope=history_scope, deadline=deadline,
                history_compare_before=history_compare_before, excluded_dates=excluded_dates,
                revision_snapshot=revision_snapshot)

    def save_checkpoint(self) -> None:
        if self.state is None or self.blob is None or self.checkpoint_attempted:
            return
        self.checkpoint_attempted = True
        try:
            raw = encode_state(self.state, self.identity)
            if len(raw) > MAX_RAW_BYTES:
                raise ValueError("revision checkpoint exceeds its raw size budget")
            compressed = gzip.compress(raw, mtime=0)
            if len(compressed) > MAX_COMPRESSED_BYTES:
                raise ValueError("revision checkpoint exceeds its compressed size budget")
            self.blob.metadata = {"sha256": hashlib.sha256(raw).hexdigest(), "revision_schema": str(CHECKPOINT_SCHEMA)}
            self.blob.content_encoding = "gzip"
            self.blob.cache_control = "private, no-store"
            self.blob.upload_from_string(compressed, content_type="application/json", if_generation_match=self.generation,
                                         timeout=4, retry=None)
            print(json.dumps({"event": "dashboard_revision_checkpoint_saved", "read_time": self.state.read_time,
                              "full_verified_at": self.state.verified_at,
                              "documents": sum(map(len, self.state.rows.values())), "compressed_bytes": len(compressed)}), flush=True)
        except Exception as error:
            # A cache/CAS/unknown acknowledgement never undoes a known successful
            # import. Do not retry this write; next time load its native generation.
            print(json.dumps({"event": "dashboard_revision_checkpoint_save_failed", "error_type": type(error).__name__}), flush=True)

    def metadata_for_review(self) -> Any:
        try:
            view, stats = self.metadata_view(time.monotonic() + 4)
            print(json.dumps({"event": "dashboard_revision_delta_review", **stats}), flush=True)
            return view
        except Exception as error:
            print(json.dumps({"event": "dashboard_revision_missing_review_fallback", "error_type": type(error).__name__}), flush=True)
            return self.native


_SHARED_READERS: dict[str, IncrementalRevisionClient] = {}


def open_verified_reads(native: Any, purpose: str, *, allow_full_read: bool = False, seconds: float = 60.0) -> Any:
    """保存済みの照合結果がある環境では、過去の行を読み直さない読取り口を返す。

    同じ処理の中では1つの照合結果を使い回し、呼ぶたびに今の時点まで進める。
    """
    from app.dashboard.snapshots import dashboard_snapshot_prefix

    if not dashboard_snapshot_prefix():
        return native
    key = f"{native._database_string}|{allow_full_read}"
    reader = _SHARED_READERS.get(key)
    if reader is None:
        reader = _SHARED_READERS[key] = IncrementalRevisionClient(native, allow_full_read=allow_full_read)
    return reader.verified_reads(purpose, seconds=seconds)
