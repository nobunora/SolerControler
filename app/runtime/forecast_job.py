"""Dedicated non-control daily forecast job."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.operations.firestore import open_firestore
from app.dashboard.snapshots import dashboard_snapshot_prefix, write_dashboard_snapshots
from app.operations.forecast_persistence import persist_forecast_only_plan
from app.operations.forecast_recovery import recover_missing_forecast_snapshots
from app.operations.pv_ideal_max import ideal_max_archive_prefix
from app.operations.tariff_refresh import activate_electricity_tariff
from app.runtime.command_adapter import _run
from app.runtime.night_soc_time_contract import FORCED_MONITOR_CUTOFF

# Cloud Runのジョブ上限(600秒)から、計測できない起動待ち(記録では最大105秒)と計画公開の分を除く。
_JOB_LIMIT_SECONDS = 600.0
_JOB_RESERVE_SECONDS = 120.0
_RETRY_WAIT_SECONDS = 10.0
# DB更新のやり直し後に計算が使う時間。記録上の計算時間は9〜40秒。
_CALCULATION_RESERVE_SECONDS = 60.0


def _log_step_retry(status: str, step: str, *, severity: str = "WARNING", **details: object) -> None:
    print(json.dumps({"event": "forecast_step_retry", "severity": severity, "status": status,
                      "step": step, **details}), flush=True)


def _run_with_one_retry(
    command: list[str], env_updates: dict[str, str], *,
    timeout_seconds: float, job_started: float, later_seconds: float = 0.0,
) -> None:
    """初回は従来と同じ条件で実行し、早い失敗だけを残り時間の範囲で1回やり直す。"""
    step = command[1]
    try:
        _run(command, env_updates, timeout_seconds=timeout_seconds)
        return
    except RuntimeError as error:
        # 時間切れはTimeoutErrorなのでここに来ない。予算を使い切った処理は繰り返さない。
        first_error = error
    remaining = (job_started + _JOB_LIMIT_SECONDS - _JOB_RESERVE_SECONDS
                 - later_seconds - _RETRY_WAIT_SECONDS - time.monotonic())
    if remaining < timeout_seconds:
        _log_step_retry("skipped_time_budget", step, remaining_seconds=round(remaining, 1))
        raise first_error
    _log_step_retry("retrying", step, remaining_seconds=round(remaining, 1))
    time.sleep(_RETRY_WAIT_SECONDS)
    try:
        _run(command, env_updates, timeout_seconds=timeout_seconds)
    except Exception as retry_error:
        _log_step_retry("failed", step, severity="ERROR", error_type=type(retry_error).__name__)
        raise first_error from retry_error
    _log_step_retry("recovered", step)


def _target_date(now: datetime | None = None) -> str:
    """Keep today's recoverable charge window, then plan the upcoming night."""
    current = now if now is not None else datetime.now(ZoneInfo("Asia/Tokyo"))
    if current.utcoffset() is None:
        raise ValueError("forecast planning time must have a timezone")
    current = current.astimezone(ZoneInfo("Asia/Tokyo"))
    day = current.date()
    if current.time() >= FORCED_MONITOR_CUTOFF:
        day += timedelta(days=1)
    return day.isoformat()


def generate_forecast_plan(*, target_date: str | None = None) -> Path:
    """Generate into a private run directory; do not publish forecast projections."""
    job_started = time.monotonic()
    target_date = target_date or _target_date()
    artifacts_dir = Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    plan_path = Path(tempfile.mkdtemp(prefix="forecast-plan-", dir=artifacts_dir)) / "night_charge_plan.json"
    # HISTORICAL_FAILURE_LOCK: recover prior saved forecasts before refreshing
    # actuals/bootstrap; a successful new day must not leave yesterday missing.
    # 2026-12-26 user-approved: the database and calculation steps may each run once
    # more after an early failure; recovery-first order and each first attempt stay as is.
    client = open_firestore()
    activate_electricity_tariff(client)
    recovery = recover_missing_forecast_snapshots(
        client, target_date=target_date,
        recorded_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )
    print(f"[forecast_job] forecast recovery {recovery}", flush=True)
    _run([sys.executable, "kpnet_main.py"], {"KP_WORKFLOW_MODE": "csv"}, timeout_seconds=240)
    # 2回目も安全: 実績はキー指定の上書き、PV台帳は世代照合つきで、機器への書込みはない。
    _run_with_one_retry(
        [sys.executable, "db_pipeline_main.py"],
        {
            "DATA_PIPELINE_INCLUDE_SETTINGS": "false",
            "DATA_PIPELINE_INCLUDE_NIGHT_PLAN": "false",
            "DASHBOARD_SNAPSHOT_GCS_PREFIX": "",
            "NIGHT_PLAN_ARCHIVE_GCS_PREFIX": "",
            "PV_IDEAL_MAX_GCS_PREFIX": ideal_max_archive_prefix(),
        },
        timeout_seconds=240,
        job_started=job_started,
        later_seconds=_CALCULATION_RESERVE_SECONDS,
    )
    # 2回目も安全: 出力は未公開の専用ファイルだけで、公開はこの関数の呼出し元が1回だけ行う。
    _run_with_one_retry(
        [sys.executable, "energy_model_main.py"],
        {"FORECAST_DATE_OVERRIDE": target_date, "KP_NIGHT_PLAN_PATH": str(plan_path)},
        timeout_seconds=240,
        job_started=job_started,
    )
    if not plan_path.is_file():
        raise ValueError("forecast generation did not produce its private plan")
    return plan_path


def main(*, publish_read_models: bool = True) -> int:
    target_date = _target_date()
    plan_path = generate_forecast_plan(target_date=target_date)
    client = open_firestore()
    snapshot_count = persist_forecast_only_plan(
        client,
        plan_path=plan_path,
        target_date=target_date,
        timezone_name="Asia/Tokyo",
    )
    print(
        f"[forecast_job] persisted target_date={target_date} immutable_snapshot_rows={snapshot_count}",
        flush=True,
    )
    # Legacy callers still receive the configured path. Publication uses the
    # private original; this compatibility copy is never reread by the planner.
    artifacts_dir = Path(os.getenv("ARTIFACTS_DIR", "artifacts"))
    destination = Path(os.getenv("KP_NIGHT_PLAN_PATH", str(artifacts_dir / "night_charge_plan.json")))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix="plan-", suffix=".part", delete=False) as temporary:
        temporary.write(plan_path.read_bytes())
        temporary_path = Path(temporary.name)
    temporary_path.replace(destination)
    if publish_read_models and dashboard_snapshot_prefix():
        snapshot_result = write_dashboard_snapshots(
            Path(os.getenv("DATA_DB_PATH", "artifacts/solar_monitor.db"))
        )
        for kind, info in snapshot_result.items():
            rebuild_mode = info.get("rebuild_mode")
            mode_suffix = f" rebuild_mode={rebuild_mode}" if rebuild_mode else ""
            print(
                "[forecast_job] dashboard snapshot "
                f"kind={kind} raw_bytes={info['raw_bytes']} gzip_bytes={info['gzip_bytes']}"
                f"{mode_suffix}",
                flush=True,
            )
    return 0
