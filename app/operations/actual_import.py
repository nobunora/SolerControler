"""One-shot actual-only worker. Never generate, adopt or rewrite a forecast."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from time import sleep
from typing import Any
from zoneinfo import ZoneInfo

from google.api_core.exceptions import DeadlineExceeded, ServiceUnavailable, TooManyRequests
from google.cloud import firestore
from dataclasses import replace

from app.configuration.billing_period import billing_period_for_target
from app.dashboard.date_snapshots import capture_date_refresh, publish_date_refresh
from app.dashboard.incremental_revisions import IncrementalRevisionClient
from app.kpnet.csv_direct import MONTH_NOT_LISTED_YET
from app.kpnet.monitoring_history import find_latest_kpnet_csv_paths
from app.operations.cost_daily import daily_cost_policy
from app.operations import firestore as source
from app.operations.tariff_refresh import activate_electricity_tariff
from app.operations.monitoring_csv import missing_financial_columns
from app.operations.monitoring_sync import MonitoringChangeSet, monitoring_sync_window, prepare_monitoring_csvs
from app.operations.sqlite import PipelineConfig
from app.runtime.command_adapter import _run
from app.operations.actual_publication_resume import decode_checkpoint, encode_checkpoint

# 取込みジョブの制限600秒に余裕300秒を足した、未解決ロックの有効時間。
_UNRESOLVED_LOCK_SECONDS = 900


class NoActualMeasurementsError(ValueError):
    """The import has no source measurements and has not written actuals."""

    def __init__(self, message: str, *, not_yet_available: bool = False) -> None:
        super().__init__(message)
        # Trueは「まだ実績がないだけ」で、失敗にしない。
        self.not_yet_available = not_yet_available


def _is_today_jst(target_date: str) -> bool:
    return target_date == datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()


def _day_not_yet_measured(target_date: str, paths: list[Path], changes: MonitoringChangeSet) -> bool:
    """今日の分がまだ1行もないだけか。過去日や壊れたCSVは失敗のまま扱う。"""
    if not _is_today_jst(target_date) or changes.rows_in_window:
        return False
    if any(missing_financial_columns(path) for path in paths):
        return False
    # 月初日は月のCSVが空でもよい。2日以降は前日までの行が読めなければ解析異常とみなす。
    return changes.rows_seen > 0 or target_date.endswith("-01")


def _month_not_yet_listed(target_date: str, directory: Path) -> bool:
    """月初日の当日に、当月がKP-NETの一覧へまだ出ていないだけか。"""
    if not (_is_today_jst(target_date) and target_date.endswith("-01")):
        return False
    summaries = sorted(directory.glob("*/kpnet_summary.json"), key=lambda path: path.parent.name)
    if not summaries:
        return False
    # やり直しがあった場合は最後の試行の理由で判断する。
    summary = json.loads(summaries[-1].read_text(encoding="utf-8"))
    return bool(summary.get("reason_code") == MONTH_NOT_LISTED_YET)


def _write_record(document: Any, value: dict[str, Any]) -> None:
    """実行記録を書く。同じ内容の上書きなので、一時的な障害だけ1秒・2秒待って再試行する。

    2026-12-28 03:07、実績の保存前に503が1回返っただけで取込み全体が失敗した。
    同日13:44には書込み帯域の一時的な超過(RESOURCE_EXHAUSTED)でも失敗した。
    実績の保存や表示の公開は、ここでは再試行しない。
    """
    for wait_seconds in (1, 2, None):
        try:
            document.set(value, timeout=4, retry=None)
            return
        except (DeadlineExceeded, ServiceUnavailable, TooManyRequests) as error:
            if wait_seconds is None:
                raise
            print(json.dumps({"event": "actual_import_record_retry", "severity": "WARNING",
                              "error_type": type(error).__name__, "wait_seconds": wait_seconds}), flush=True)
            sleep(wait_seconds)


def _claim(client: Any, execution: str) -> bool | str:
    lock = client.collection("dashboard_actual_import_runs").document("active")

    @firestore.transactional
    def claim(transaction: Any) -> bool | str:
        snapshot = lock.get(transaction=transaction, timeout=4, retry=None)
        current = snapshot.to_dict() or {}
        if current.get("status") == "running" or ("actuals_saved" in current and current["actuals_saved"] is None):
            # Cloud Runは600秒で実行を止めるため、900秒後に前の処理は残っていない。
            # 保存はtsごとの上書きで再実行でき、csvモードは機器設定を書き込まない。
            read_time = getattr(snapshot, "read_time", None)
            update_time = getattr(snapshot, "update_time", None)
            if read_time is None or update_time is None:
                return False
            age_seconds = (read_time - update_time).total_seconds()
            if age_seconds < _UNRESOLVED_LOCK_SECONDS:
                return False
            print(json.dumps({"event": "actual_import_lock_taken_over", "severity": "WARNING",
                              "previous_execution": current.get("execution"), "previous_status": current.get("status"),
                              "previous_target_date": current.get("target_date"), "age_seconds": int(age_seconds)}), flush=True)
        resume_from = None
        target_date = os.environ.get("ACTUAL_IMPORT_TARGET_DATE")
        if (target_date and current.get("target_date") == target_date and current.get("actuals_saved") is True
                and current.get("stage") == "display_publication" and current.get("status") == "failed"):
            parent_id = current.get("resume_from") or current["execution"]
            parent = client.collection("dashboard_actual_import_runs").document(parent_id)
            saved = parent.get(transaction=transaction, timeout=4, retry=None).to_dict() or {}
            if saved.get("publication_resume") and saved.get("actuals_saved") is True and saved.get("target_date") == target_date:
                resume_from = parent_id
        transaction.set(lock, {"execution": execution, "status": "running", "target_date": target_date})
        return resume_from or True

    result = claim(client.transaction(max_attempts=1))
    return result if isinstance(result, str) else bool(result)


def main() -> int:
    execution = os.environ["CLOUD_RUN_EXECUTION"]
    # This absolute JST date is fixed in the authenticated request. Never replace
    # it with the worker's date when queueing/download crosses midnight.
    target_date = date.fromisoformat(os.environ["ACTUAL_IMPORT_TARGET_DATE"]).isoformat()
    if target_date > datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat():
        raise ValueError("future actual import is forbidden")
    client = IncrementalRevisionClient(source.open_firestore())
    receipt = client.collection("dashboard_actual_import_runs").document(execution)
    claimed = _claim(client, execution)
    if not claimed:
        _write_record(receipt, {"status": "busy", "reason": "another_import_is_unresolved"})
        return 1
    _write_record(receipt, {"status": "running", "target_date": target_date})
    status = "failed"
    stage = "baseline_verification"
    actuals_saved: bool | None = False
    pending_dates: list[str] = []
    missing_review: dict[str, Any] = {"status": "not_run"}
    checkpoint: dict[str, str] | None = None
    try:
        if isinstance(claimed, str):
            # A successful actual commit remains successful even if checkpoint
            # verification or the subsequent publication cannot finish.
            actuals_saved = True
            stage = "display_publication"
            previous = client.collection("dashboard_actual_import_runs").document(claimed).get(timeout=4, retry=None).to_dict() or {}
            checkpoint = previous["publication_resume"]
            captured = decode_checkpoint(checkpoint, target_date)
            from google.cloud import storage
            captured["storage"] = storage.Client()
            pending_dates = previous.get("pending_dates", [])
            missing_review = previous.get("missing_review", {"status": "not_run"})
            _write_record(receipt, {"status": "running", "target_date": target_date, "stage": stage,
                                    "actuals_saved": True, "publication_resume": checkpoint})
            publish_date_refresh(client, target_date, captured)
            status = "partial" if pending_dates else "succeeded"
            return 0
        captured = capture_date_refresh(client, target_date)
        checkpoint = encode_checkpoint(captured, target_date)
        _write_record(receipt, {"status": "running", "target_date": target_date, "publication_resume": checkpoint})
        stage = "actual_download"
        root = Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="actual-import-", dir=root) as directory:
            overrides = {
                "ARTIFACTS_DIR": directory,
                "KP_WORKFLOW_MODE": "csv", "KP_CSV_PLOT_ENABLED": "false",
                "KP_DOWNLOAD_LATEST_MONTH": "false", "KP_CSV_TARGET_MONTHS": target_date[:7],
            }
            try:
                _run([sys.executable, "kpnet_main.py"], overrides, timeout_seconds=240)
            except RuntimeError as error:
                if not _month_not_yet_listed(target_date, Path(directory)):
                    raise
                raise NoActualMeasurementsError("target month is not listed yet", not_yet_available=True) from error
            try:
                missing_review = review_missing_actuals(client, target_date, Path(directory))
            except Exception:
                # Detection is advisory; never turn an incomplete scan into
                # evidence that no dates are missing or block today's import.
                missing_review = {"status": "unavailable"}
            stage = "actual_save"
            actuals_saved = None
            _write_record(receipt, {"status": "running", "stage": stage, "actuals_saved": None})
            pending_dates = save_date_actuals(client, target_date, Path(directory))
            actuals_saved = True
        stage = "display_publication"
        _write_record(receipt, {"status": "running", "stage": stage, "actuals_saved": True})
        publish_date_refresh(client, target_date, captured)
        status = "partial" if pending_dates else "succeeded"
        return 0
    except NoActualMeasurementsError as error:
        actuals_saved = False
        if not error.not_yet_available:
            raise
        # 実績がまだないだけなので正常終了にする。何も保存・公開していない。
        status = "no_data"
        print(json.dumps({"event": "actual_import_no_data", "target_date": target_date, "stage": stage}), flush=True)
        return 0
    finally:
        result = {"status": status, "stage": stage, "actuals_saved": actuals_saved,
                  "target_date": target_date, "pending_dates": pending_dates, "missing_review": missing_review,
                  "completed_at": datetime.now(timezone.utc).isoformat()}
        if isinstance(claimed, str):
            result["resume_from"] = claimed
        # 約60KBの控えは、保存済みで表示の公開だけが失敗した実行の再開にしか使わない。
        # それ以外は残さない(1日約20件ずつ増え続けていた)。
        resumable = status == "failed" and stage == "display_publication" and actuals_saved is True
        _write_record(receipt, {**result, **({"publication_resume": checkpoint} if resumable and checkpoint is not None else {})})
        _write_record(client.collection("dashboard_actual_import_runs").document("active"),
                      {"execution": execution, **result})
        if status in ("succeeded", "partial"):
            client.save_checkpoint()


def review_missing_actuals(client: Any, target_date: str, directory: Path) -> dict[str, Any]:
    """Review the preceding 30 days without downloading or changing older months."""
    target = date.fromisoformat(target_date)
    paths = find_latest_kpnet_csv_paths(directory)
    if not paths:
        raise ValueError("no actual CSV was downloaded")
    midnight = datetime.combine(target, time.min, tzinfo=ZoneInfo("Asia/Tokyo"))
    window = monitoring_sync_window(midnight, days=31)
    window = replace(window, end_ts=target.isoformat() + "T00:00:00")
    prepared = prepare_monitoring_csvs(paths, window=window)
    if prepared.duplicate_conflict:
        raise ValueError("conflicting CSV records prevent missing-date review")
    review_client = client.metadata_for_review() if isinstance(client, IncrementalRevisionClient) else client
    query = (review_client.collection("monitoring_samples").where("ts", ">=", window.start_ts)
             .where("ts", "<", window.end_ts).select(["ts"]).limit(1489))
    snapshots = list(query.stream(timeout=4, retry=None))
    if len(snapshots) > 1488:
        raise ValueError("missing-date review exceeded its monthly read budget")
    stored = {str((snapshot.to_dict() or {}).get("ts") or "") for snapshot in snapshots}
    expected = {(datetime.combine(window.start_date, time.min) + timedelta(minutes=30*i)).isoformat()
                for i in range((target - window.start_date).days * 48)}
    if not stored <= expected:
        raise ValueError("missing-date review received invalid timestamps")
    csv_present = {str(row["ts"]) for row in prepared.rows
                   if any(isinstance(row.get(key), (int, float)) and not isinstance(row[key], bool)
                          and math.isfinite(row[key]) and row[key] >= 0
                          for key in ("pv_kwh", "load_kwh", "sell_kwh", "buy_kwh", "charge_kwh", "discharge_kwh", "soc_percent"))}
    missing = expected - stored
    return {"status": "checked",
            "recoverable_dates": sorted({ts[:10] for ts in missing if ts in csv_present}),
            "unavailable_dates": sorted({ts[:10] for ts in missing if ts[:7] == target_date[:7] and ts not in csv_present}),
            "unverified_dates": sorted({ts[:10] for ts in missing if ts[:7] != target_date[:7]})}


def save_date_actuals(client: Any, target_date: str, directory: Path) -> list[str]:
    cfg = PipelineConfig.from_env()
    now = datetime.now(timezone.utc).isoformat()
    paths = find_latest_kpnet_csv_paths(directory)
    if not paths:
        raise NoActualMeasurementsError("no actual CSV was downloaded")
    day = date.fromisoformat(target_date)
    window = monitoring_sync_window(datetime.combine(day, time.min, tzinfo=ZoneInfo("Asia/Tokyo")), days=1)
    observed_until = datetime.now(ZoneInfo("Asia/Tokyo")).replace(tzinfo=None).isoformat()
    window = replace(window, end_ts=min(window.end_ts, observed_until))
    changes = source.sync_monitoring_csvs(client, csv_paths=paths, ingested_at=now, window=window)
    if not changes.materialization_dates:
        # With no supplied rows, sync_monitoring_csvs returns without a batch write.
        raise NoActualMeasurementsError("requested date has no actual measurements",
                                        not_yet_available=_day_not_yet_measured(target_date, paths, changes))
    source.recalc_monitoring_daily_metrics(client, calendar_dates={target_date}, dashboard_affected_dates={target_date}, updated_at=now)
    activate_electricity_tariff(client)
    period_start = billing_period_for_target(day)[0].isoformat()
    # 請求期間の全実績を毎回読み直さず、照合済みの内容から計算する。
    reads = client.verified_reads("cost_recalculation") if isinstance(client, IncrementalRevisionClient) else client
    source.recalc_cost_daily_from(reads, start_date=period_start, end_ts=window.end_ts, updated_at=now,
                                 policy=daily_cost_policy(cfg), write_dates={target_date})
    # A correction can invalidate later cumulative figures/night-window totals.
    # Report those dependencies; never regenerate an unrequested day implicitly.
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    return [(day + timedelta(days=offset)).isoformat() for offset in range(1, (today - day).days + 1)] if changes.changed_count else []


if __name__ == "__main__":
    raise SystemExit(main())
