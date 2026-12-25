"""One-shot actual-only worker. Never generate, adopt or rewrite a forecast."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import math
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import firestore
from dataclasses import replace

from app.configuration.billing_period import billing_period_for_target
from app.dashboard.date_snapshots import capture_date_refresh, publish_date_refresh
from app.dashboard.incremental_revisions import IncrementalRevisionClient
from app.kpnet.monitoring_history import find_latest_kpnet_csv_paths
from app.operations import firestore as source
from app.operations.monitoring_sync import monitoring_sync_window, prepare_monitoring_csvs
from app.operations.sqlite import PipelineConfig
from app.runtime.command_adapter import _run
from app.operations.actual_publication_resume import decode_checkpoint, encode_checkpoint


class NoActualMeasurementsError(ValueError):
    """The import has no source measurements and has not written actuals."""


def _claim(client: Any, execution: str) -> bool | str:
    lock = client.collection("dashboard_actual_import_runs").document("active")

    @firestore.transactional
    def claim(transaction: Any) -> bool | str:
        current = lock.get(transaction=transaction, timeout=4, retry=None).to_dict() or {}
        # A killed worker stays unresolved until read-only reconciliation. There
        # is no expiry that can start another import while the first is unknown.
        if current.get("status") == "running" or ("actuals_saved" in current and current["actuals_saved"] is None):
            return False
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
        receipt.set({"status": "busy", "reason": "another_import_is_unresolved"}, timeout=4, retry=None)
        return 1
    receipt.set({"status": "running", "target_date": target_date}, timeout=4, retry=None)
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
            receipt.set({"status": "running", "target_date": target_date, "stage": stage,
                         "actuals_saved": True, "publication_resume": checkpoint}, timeout=4, retry=None)
            publish_date_refresh(client, target_date, captured)
            status = "partial" if pending_dates else "succeeded"
            return 0
        captured = capture_date_refresh(client, target_date)
        checkpoint = encode_checkpoint(captured, target_date)
        receipt.set({"status": "running", "target_date": target_date, "publication_resume": checkpoint}, timeout=4, retry=None)
        stage = "actual_download"
        root = Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="actual-import-", dir=root) as directory:
            overrides = {
                "ARTIFACTS_DIR": directory,
                "KP_WORKFLOW_MODE": "csv", "KP_CSV_PLOT_ENABLED": "false",
                "KP_DOWNLOAD_LATEST_MONTH": "false", "KP_CSV_TARGET_MONTHS": target_date[:7],
            }
            _run([sys.executable, "kpnet_main.py"], overrides, timeout_seconds=240)
            try:
                missing_review = review_missing_actuals(client, target_date, Path(directory))
            except Exception:
                # Detection is advisory; never turn an incomplete scan into
                # evidence that no dates are missing or block today's import.
                missing_review = {"status": "unavailable"}
            stage = "actual_save"
            actuals_saved = None
            receipt.set({"status": "running", "stage": stage, "actuals_saved": None}, timeout=4, retry=None)
            pending_dates = save_date_actuals(client, target_date, Path(directory))
            actuals_saved = True
        stage = "display_publication"
        receipt.set({"status": "running", "stage": stage, "actuals_saved": True}, timeout=4, retry=None)
        publish_date_refresh(client, target_date, captured)
        status = "partial" if pending_dates else "succeeded"
        return 0
    except NoActualMeasurementsError:
        actuals_saved = False
        raise
    finally:
        result = {"status": status, "stage": stage, "actuals_saved": actuals_saved,
                  "target_date": target_date, "pending_dates": pending_dates, "missing_review": missing_review,
                  "completed_at": datetime.now(timezone.utc).isoformat()}
        if isinstance(claimed, str):
            result["resume_from"] = claimed
        receipt.set({**result, **({"publication_resume": checkpoint} if checkpoint is not None else {})}, timeout=4, retry=None)
        client.collection("dashboard_actual_import_runs").document("active").set(
            {"execution": execution, **result}, timeout=4, retry=None)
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
        raise NoActualMeasurementsError("requested date has no actual measurements")
    source.recalc_monitoring_daily_metrics(client, calendar_dates={target_date}, dashboard_affected_dates={target_date}, updated_at=now)
    period_start = billing_period_for_target(day)[0].isoformat()
    cost_options = {name: getattr(cfg, name) for name in (
        "night8_day_start_hhmm", "night8_day_end_hhmm", "night8_day_tier1_upper_kwh", "night8_day_tier2_upper_kwh",
        "night8_day_rate_tier1_yen", "night8_day_rate_tier2_yen", "night8_day_rate_tier3_yen", "night8_night_rate_yen")}
    source.recalc_cost_daily_from(client, start_date=period_start, end_ts=window.end_ts, updated_at=now,
                                 day_rate_yen_per_kwh=cfg.day_rate_yen_per_kwh, tariff_mode=cfg.cost_tariff_mode,
                                 write_dates={target_date}, **cost_options)
    # A correction can invalidate later cumulative figures/night-window totals.
    # Report those dependencies; never regenerate an unrequested day implicitly.
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    return [(day + timedelta(days=offset)).isoformat() for offset in range(1, (today - day).days + 1)] if changes.changed_count else []


if __name__ == "__main__":
    raise SystemExit(main())
