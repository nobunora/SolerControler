from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

from app.operations import sqlite as sqlite_ops
from app.backup.weekly import create_weekly_diff_backup
from app.operations.actual_weather import refresh_actual_weather
from app.operations.forecast_snapshot import persist_forecast_snapshots
from app.operations.monitoring_sync import earliest_changed_billing_period_start, prepare_monitoring_csvs, window_from_ingested_at
from app.operations.pv_ideal_max import update_ideal_max_after_import

_SUCCESSFUL_SETTING_STATUSES = {"applied", "skipped-no-change"}


# readable-code-audit: skip DUP-01 — unknown non-empty pipeline flags intentionally disable the optional step, unlike the shared helper which returns its default.
def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _monitoring_full_backfill_requested() -> bool:
    return _env_bool("DATA_MONITORING_FULL_BACKFILL", False)


def _update_ideal_max_after_csv(cfg: sqlite_ops.PipelineConfig, csv_run_dir: Path | None, now: datetime) -> None:
    if csv_run_dir is None:
        return
    try:
        result = update_ideal_max_after_import(_collect_csv_paths(csv_run_dir), artifacts_dir=cfg.artifacts_dir, as_of=now)
        print(json.dumps({"event": "pv_ideal_max_import", **{key: value for key, value in result.items() if key != "hourly"}},
                         sort_keys=True, allow_nan=False))
    except Exception as exc:
        # This independent ledger must not gate the completed raw import or
        # the following forecast. Its own CAS/checksum failures remain errors.
        print(json.dumps({"event": "pv_ideal_max_import", "severity": "ERROR", "status": "failed",
                          "error_type": type(exc).__name__}, sort_keys=True))


def _log_monitoring_sync(changes: Any) -> None:
    print(
        "[monitoring_sync] "
        f"rows_seen={changes.rows_seen} rows_in_window={changes.rows_in_window} "
        f"inserted={len(changes.inserts)} updated={len(changes.updates)} "
        f"unchanged={changes.unchanged} duplicate_same={changes.duplicate_same} "
        f"duplicate_conflict={changes.duplicate_conflict} "
        f"changed_dates={','.join(changes.calendar_dates) or '-'} "
        f"dashboard_affected_dates={','.join(changes.dashboard_affected_dates) or '-'}"
    )


def _collect_csv_paths(csv_run_dir: Path) -> list[Path]:
    summary = json.loads((csv_run_dir / "kpnet_summary.json").read_text(encoding="utf-8"))
    entries = summary.get("csv_downloads", [])
    csv_paths: list[Path] = []
    for entry in entries:
        path = Path(str(entry.get("path", "")))
        if path.exists():
            csv_paths.append(path)
    return csv_paths


def _settings_summary_successful(summary_path: Path) -> bool:
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if summary.get("error"):
        return False
    results = summary.get("setting_results")
    if not isinstance(results, list) or not results:
        return False
    return all(
        isinstance(item, dict)
        and str(item.get("status", "")).strip() in _SUCCESSFUL_SETTING_STATUSES
        for item in results
    )


def _record_planned_day_mode_sqlite(conn: Any, *, settings_summary_path: Path, recorded_at: str) -> None:
    summary = json.loads(settings_summary_path.read_text(encoding="utf-8"))
    run_id = str(summary.get("run_id", settings_summary_path.parent.name))
    day_plan = summary.get("daytime_mode_plan")
    if not isinstance(day_plan, dict):
        return
    conn.execute(
        """
        INSERT INTO settings_events (run_id, slot, profile, status, changed_fields_json, detail_json, source_doc_id, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            "07",
            "green-mode",
            "planned-from-23",
            "[]",
            json.dumps(day_plan, ensure_ascii=False, separators=(",", ":")),
            f"{run_id}-07-planned-green",
            recorded_at,
        ),
    )
    conn.commit()


def _refresh_dashboard_snapshots(cfg: sqlite_ops.PipelineConfig) -> None:
    from app.dashboard.snapshots import dashboard_snapshot_prefix, write_dashboard_snapshots

    if not dashboard_snapshot_prefix():
        print("[db_pipeline] dashboard snapshot: skipped (no GCS prefix)")
        return
    result = write_dashboard_snapshots(
        cfg.db_path,
        update_history=cfg.slot == "23",
        full_history_rebuild=cfg.slot == "23",
    )
    for kind, info in result.items():
        rebuild_mode = info.get("rebuild_mode")
        mode_suffix = f" rebuild_mode={rebuild_mode}" if rebuild_mode else ""
        print(
            "[db_pipeline] dashboard snapshot "
            f"kind={kind} raw_bytes={info['raw_bytes']} gzip_bytes={info['gzip_bytes']} "
            f"location={info['location']}{mode_suffix}"
        )


def _maybe_weekly_backup(conn: Any, *, cfg: sqlite_ops.PipelineConfig, backend: str, now_utc: datetime) -> None:
    if not cfg.weekly_backup_enabled:
        print("[db_pipeline] weekly backup: disabled")
        return
    force = os.getenv("DATA_WEEKLY_BACKUP_FORCE", "false").strip().lower() in {"1", "true", "yes", "on"}
    result = create_weekly_diff_backup(
        conn,
        backend=backend,
        out_dir=cfg.weekly_backup_dir,
        now_utc=now_utc,
        weekday=cfg.weekly_backup_weekday,
        force=force,
    )
    print(f"[db_pipeline] weekly backup: created={result.created} reason={result.reason} path={result.path}")


# readable-code-audit: skip STRUCT-04 — SQLite connection, ordered ingest steps, and commit share one backend transaction boundary
def _ingest_sqlite(
    cfg: sqlite_ops.PipelineConfig,
    *,
    csv_run_dir: Path | None,
    settings_run_dir: Path | None,
    now_iso: str,
    now_utc: datetime,
    include_night_plan: bool = True,
) -> None:
    conn = sqlite_ops.open_db(cfg.db_path)
    try:
        sqlite_ops.ensure_schema(conn)
        csv_rows = 0
        monitoring_changes = None
        csv_run_id = csv_run_dir.name if csv_run_dir else ""
        settings_run_id = settings_run_dir.name if settings_run_dir else ""
        run_key = f"{cfg.site_id}:{cfg.slot}:{csv_run_id}:{settings_run_id}"
        exists = conn.execute("SELECT 1 FROM pipeline_runs WHERE run_key=?", (run_key,)).fetchone()
        if exists:
            print(f"[db_pipeline] already ingested: {run_key}")
            return

        if csv_run_dir is not None:
            csv_paths = _collect_csv_paths(csv_run_dir)
            monitoring_changes = sqlite_ops.sync_monitoring_csvs(
                conn,
                csv_paths=csv_paths,
                ingested_at=now_iso,
                full_backfill=_monitoring_full_backfill_requested(),
            )
            csv_rows = monitoring_changes.changed_count
            _log_monitoring_sync(monitoring_changes)

        if settings_run_dir is not None:
            summary_path = settings_run_dir / "kpnet_summary.json"
            sqlite_ops.ingest_settings_summary(
                conn,
                settings_summary_path=summary_path,
                slot=cfg.slot,
                ingested_at=now_iso,
            )
            if cfg.slot == "23":
                _record_planned_day_mode_sqlite(conn, settings_summary_path=summary_path, recorded_at=now_iso)
            if _settings_summary_successful(summary_path):
                sqlite_ops.upsert_battery_daily_metrics(
                    conn,
                    summary_path=summary_path,
                    updated_at=now_iso,
                    night_plan_path=cfg.artifacts_dir / "night_charge_plan.json",
                    slot=cfg.slot,
                )
            else:
                print(f"[db_pipeline] skip battery metrics: settings summary not successful path={summary_path}")
        if monitoring_changes is not None and monitoring_changes.changed_count:
            pv_charge_end_updated = sqlite_ops.recalc_battery_pv_charge_end_soc_for_dates(
                conn,
                dates=set(monitoring_changes.calendar_dates),
                updated_at=now_iso,
            )
            print(f"[db_pipeline] battery pv_charge_end_soc updated rows={pv_charge_end_updated}")

        if include_night_plan:
            night_plan_path = cfg.artifacts_dir / "night_charge_plan.json"
            sqlite_ops.ingest_sunshine_from_night_plan(
                conn,
                night_plan_path=night_plan_path,
                ingested_at=now_iso,
            )
            snapshot_rows = persist_forecast_snapshots(
                conn,
                backend="sqlite",
                night_plan_path=night_plan_path,
                timezone=cfg.timezone,
                ingested_at=now_iso,
            )
            print(f"[db_pipeline] forecast snapshot rows={snapshot_rows}")
            sqlite_ops.upsert_model_parameters_from_plan(conn, night_plan_path=night_plan_path, updated_at=now_iso)
        else:
            print("[db_pipeline] skip night plan and forecast ingestion")
        refresh_actual_weather(
            load_recorded=partial(sqlite_ops.load_actual_weather_dates, conn),
            save=partial(sqlite_ops.upsert_actual_weather, conn, updated_at=now_iso),
            now_iso=now_iso,
            timezone=cfg.timezone,
        )
        hit_rate = sqlite_ops.recalc_model_hit_rates(conn, updated_at=now_iso)
        print(f"[db_pipeline] model hit_rate={hit_rate!r}")
        if monitoring_changes is not None and monitoring_changes.changed_count:
            cost_start = earliest_changed_billing_period_start(monitoring_changes)
            if cost_start is not None:
                cost_rows = sqlite_ops.recalc_cost_daily_from(
                    conn,
                    start_date=cost_start,
                    end_ts=window_from_ingested_at(now_iso).end_ts,
                    day_rate_yen_per_kwh=cfg.day_rate_yen_per_kwh,
                    updated_at=now_iso,
                    tariff_mode=cfg.cost_tariff_mode,
                    night8_day_start_hhmm=cfg.night8_day_start_hhmm,
                    night8_day_end_hhmm=cfg.night8_day_end_hhmm,
                    night8_day_tier1_upper_kwh=cfg.night8_day_tier1_upper_kwh,
                    night8_day_tier2_upper_kwh=cfg.night8_day_tier2_upper_kwh,
                    night8_day_rate_tier1_yen=cfg.night8_day_rate_tier1_yen,
                    night8_day_rate_tier2_yen=cfg.night8_day_rate_tier2_yen,
                    night8_day_rate_tier3_yen=cfg.night8_day_rate_tier3_yen,
                    night8_night_rate_yen=cfg.night8_night_rate_yen,
                )
                print(f"[db_pipeline] cost daily recalculated rows={cost_rows} start={cost_start}")

        conn.execute(
            """
            INSERT INTO pipeline_runs (run_key, slot, csv_run_id, settings_run_id, csv_rows_upserted, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_key, cfg.slot, csv_run_id or None, settings_run_id or None, csv_rows, now_iso),
        )
        conn.commit()
        _maybe_weekly_backup(conn, cfg=cfg, backend="sqlite", now_utc=now_utc)
    finally:
        conn.close()
    print(f"[db_pipeline] done backend=sqlite path={cfg.db_path}")


# readable-code-audit: skip STRUCT-04 — PostgreSQL connection, ordered ingest steps, and commit share one backend transaction boundary
def _ingest_postgres(
    cfg: sqlite_ops.PipelineConfig,
    *,
    csv_run_dir: Path | None,
    settings_run_dir: Path | None,
    now_iso: str,
    now_utc: datetime,
    include_night_plan: bool = True,
) -> None:
    from app.operations import postgres as postgres_ops

    conn = postgres_ops.open_postgres()
    try:
        postgres_ops.ensure_schema(conn)
        csv_rows = 0
        monitoring_changes = None
        csv_run_id = csv_run_dir.name if csv_run_dir else ""
        settings_run_id = settings_run_dir.name if settings_run_dir else ""
        run_key = f"{cfg.site_id}:{cfg.slot}:{csv_run_id}:{settings_run_id}"

        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pipeline_runs WHERE run_key=%s", (run_key,))
            exists = cur.fetchone()
        if exists:
            print(f"[db_pipeline] already ingested: {run_key}")
            return

        if csv_run_dir is not None:
            csv_paths = _collect_csv_paths(csv_run_dir)
            monitoring_changes = postgres_ops.sync_monitoring_csvs(
                conn,
                csv_paths=csv_paths,
                ingested_at=now_iso,
                full_backfill=_monitoring_full_backfill_requested(),
            )
            csv_rows = monitoring_changes.changed_count
            _log_monitoring_sync(monitoring_changes)

        if settings_run_dir is not None:
            summary_path = settings_run_dir / "kpnet_summary.json"
            postgres_ops.ingest_settings_summary(
                conn,
                settings_summary_path=summary_path,
                slot=cfg.slot,
                ingested_at=now_iso,
            )
            if cfg.slot == "23":
                postgres_ops.record_planned_day_mode(conn, settings_summary_path=summary_path, recorded_at=now_iso)
            if _settings_summary_successful(summary_path):
                postgres_ops.upsert_battery_daily_metrics(
                    conn,
                    summary_path=summary_path,
                    updated_at=now_iso,
                    night_plan_path=cfg.artifacts_dir / "night_charge_plan.json",
                    slot=cfg.slot,
                )
            else:
                print(f"[db_pipeline] skip battery metrics: settings summary not successful path={summary_path}")
        if monitoring_changes is not None and monitoring_changes.changed_count:
            pv_charge_end_updated = postgres_ops.recalc_battery_pv_charge_end_soc_for_dates(
                conn,
                dates=set(monitoring_changes.calendar_dates),
                updated_at=now_iso,
            )
            print(f"[db_pipeline] battery pv_charge_end_soc updated rows={pv_charge_end_updated}")

        if include_night_plan:
            night_plan_path = cfg.artifacts_dir / "night_charge_plan.json"
            postgres_ops.ingest_sunshine_from_night_plan(
                conn,
                night_plan_path=night_plan_path,
                ingested_at=now_iso,
            )
            snapshot_rows = persist_forecast_snapshots(
                conn,
                backend="postgres",
                night_plan_path=night_plan_path,
                timezone=cfg.timezone,
                ingested_at=now_iso,
            )
            print(f"[db_pipeline] forecast snapshot rows={snapshot_rows}")
            postgres_ops.upsert_model_parameters_from_plan(conn, night_plan_path=night_plan_path, updated_at=now_iso)
        else:
            print("[db_pipeline] skip night plan and forecast ingestion")
        refresh_actual_weather(
            load_recorded=partial(postgres_ops.load_actual_weather_dates, conn),
            save=partial(postgres_ops.upsert_actual_weather, conn, updated_at=now_iso),
            now_iso=now_iso,
            timezone=cfg.timezone,
        )
        hit_rate = postgres_ops.recalc_model_hit_rates(conn, updated_at=now_iso)
        print(f"[db_pipeline] model hit_rate={hit_rate!r}")
        if monitoring_changes is not None and monitoring_changes.changed_count:
            cost_start = earliest_changed_billing_period_start(monitoring_changes)
            if cost_start is not None:
                cost_rows = postgres_ops.recalc_cost_daily_from(
                    conn,
                    start_date=cost_start,
                    end_ts=window_from_ingested_at(now_iso).end_ts,
                    day_rate_yen_per_kwh=cfg.day_rate_yen_per_kwh,
                    updated_at=now_iso,
                    tariff_mode=cfg.cost_tariff_mode,
                    night8_day_start_hhmm=cfg.night8_day_start_hhmm,
                    night8_day_end_hhmm=cfg.night8_day_end_hhmm,
                    night8_day_tier1_upper_kwh=cfg.night8_day_tier1_upper_kwh,
                    night8_day_tier2_upper_kwh=cfg.night8_day_tier2_upper_kwh,
                    night8_day_rate_tier1_yen=cfg.night8_day_rate_tier1_yen,
                    night8_day_rate_tier2_yen=cfg.night8_day_rate_tier2_yen,
                    night8_day_rate_tier3_yen=cfg.night8_day_rate_tier3_yen,
                    night8_night_rate_yen=cfg.night8_night_rate_yen,
                )
                print(f"[db_pipeline] cost daily recalculated rows={cost_rows} start={cost_start}")

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pipeline_runs (run_key, slot, csv_run_id, settings_run_id, csv_rows_upserted, recorded_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (run_key, cfg.slot, csv_run_id or None, settings_run_id or None, csv_rows, now_iso),
            )
        conn.commit()
        _maybe_weekly_backup(conn, cfg=cfg, backend="postgres", now_utc=now_utc)
    finally:
        conn.close()
    print("[db_pipeline] done backend=postgres")


# readable-code-audit: skip STRUCT-04 — Firestore initialization and ordered document updates form one backend ingestion boundary
def _ingest_firestore(
    cfg: sqlite_ops.PipelineConfig,
    *,
    csv_run_dir: Path | None,
    settings_run_dir: Path | None,
    now_iso: str,
    include_night_plan: bool = True,
) -> None:
    from app.operations import firestore as firestore_ops

    client = firestore_ops.open_firestore()
    firestore_ops.ensure_schema(client)
    csv_rows = 0
    monitoring_changes = None
    csv_run_id = csv_run_dir.name if csv_run_dir else ""
    settings_run_id = settings_run_dir.name if settings_run_dir else ""
    run_key = f"{cfg.site_id}:{cfg.slot}:{csv_run_id}:{settings_run_id}"
    if firestore_ops.pipeline_run_exists(client, run_key=run_key):
        print(f"[db_pipeline] already ingested: {run_key}")
        if csv_run_dir is not None:
            # The immutable raw import may be complete while its derived daily
            # document is missing. Repair the saved read model without replaying
            # raw writes, settings, forecasts, or cost calculations.
            prepared = prepare_monitoring_csvs(
                _collect_csv_paths(csv_run_dir),
                window=None if _monitoring_full_backfill_requested() else window_from_ingested_at(now_iso),
            )
            source_dates = {str(row["ts"])[:10] for row in prepared.rows}
            affected_dates = source_dates | {
                (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat() for day in source_dates
            }
            daily_result = firestore_ops.recalc_monitoring_daily_metrics(
                client, calendar_dates=source_dates, dashboard_affected_dates=affected_dates, updated_at=now_iso,
            )
            print(f"[db_pipeline] source daily repaired dashboard={daily_result['dashboard']}")
        if settings_run_dir is not None or include_night_plan:
            _refresh_dashboard_snapshots(cfg)
        return

    if csv_run_dir is not None:
        csv_paths = _collect_csv_paths(csv_run_dir)
        monitoring_changes = firestore_ops.sync_monitoring_csvs(
            client,
            csv_paths=csv_paths,
            ingested_at=now_iso,
            full_backfill=_monitoring_full_backfill_requested(),
        )
        csv_rows = monitoring_changes.changed_count
        _log_monitoring_sync(monitoring_changes)

    if settings_run_dir is not None:
        summary_path = settings_run_dir / "kpnet_summary.json"
        firestore_ops.ingest_settings_summary(
            client,
            settings_summary_path=summary_path,
            slot=cfg.slot,
            ingested_at=now_iso,
        )
        if cfg.slot == "23":
            firestore_ops.record_planned_day_mode(client, settings_summary_path=summary_path, recorded_at=now_iso)
        if _settings_summary_successful(summary_path):
            firestore_ops.upsert_battery_daily_metrics(
                client,
                summary_path=summary_path,
                updated_at=now_iso,
                night_plan_path=cfg.artifacts_dir / "night_charge_plan.json",
                slot=cfg.slot,
            )
        else:
            print(f"[db_pipeline] skip battery metrics: settings summary not successful path={summary_path}")
    if monitoring_changes is not None and monitoring_changes.materialization_dates:
        daily_result = firestore_ops.recalc_monitoring_daily_metrics(
            client,
            calendar_dates=set(monitoring_changes.materialization_dates),
            dashboard_affected_dates=set(monitoring_changes.materialization_dashboard_dates),
            updated_at=now_iso,
        )
        print(
            "[db_pipeline] monitoring daily materialized "
            f"dashboard={daily_result['dashboard']} pv_charge_end={daily_result['pv_charge_end']}"
        )

    if include_night_plan:
        night_plan_path = cfg.artifacts_dir / "night_charge_plan.json"
        firestore_ops.ingest_sunshine_from_night_plan(
            client,
            night_plan_path=night_plan_path,
            ingested_at=now_iso,
        )
        snapshot_rows = persist_forecast_snapshots(
            client,
            backend="firestore",
            night_plan_path=night_plan_path,
            timezone=cfg.timezone,
            ingested_at=now_iso,
        )
        print(f"[db_pipeline] forecast snapshot rows={snapshot_rows}")
        firestore_ops.upsert_model_parameters_from_plan(client, night_plan_path=night_plan_path, updated_at=now_iso)
    else:
        print("[db_pipeline] skip night plan and forecast ingestion")
    refresh_actual_weather(
        load_recorded=partial(firestore_ops.load_actual_weather_dates, client),
        save=partial(firestore_ops.upsert_actual_weather, client, updated_at=now_iso),
        now_iso=now_iso,
        timezone=cfg.timezone,
    )
    hit_rate = firestore_ops.recalc_model_hit_rates(client, updated_at=now_iso)
    print(f"[db_pipeline] model hit_rate={hit_rate!r}")
    if monitoring_changes is not None and monitoring_changes.changed_count:
        cost_start = earliest_changed_billing_period_start(monitoring_changes)
        if cost_start is not None:
            cost_rows = firestore_ops.recalc_cost_daily_from(
                client,
                start_date=cost_start,
                end_ts=window_from_ingested_at(now_iso).end_ts,
                day_rate_yen_per_kwh=cfg.day_rate_yen_per_kwh,
                updated_at=now_iso,
                tariff_mode=cfg.cost_tariff_mode,
                night8_day_start_hhmm=cfg.night8_day_start_hhmm,
                night8_day_end_hhmm=cfg.night8_day_end_hhmm,
                night8_day_tier1_upper_kwh=cfg.night8_day_tier1_upper_kwh,
                night8_day_tier2_upper_kwh=cfg.night8_day_tier2_upper_kwh,
                night8_day_rate_tier1_yen=cfg.night8_day_rate_tier1_yen,
                night8_day_rate_tier2_yen=cfg.night8_day_rate_tier2_yen,
                night8_day_rate_tier3_yen=cfg.night8_day_rate_tier3_yen,
                night8_night_rate_yen=cfg.night8_night_rate_yen,
            )
            print(f"[db_pipeline] cost daily recalculated rows={cost_rows} start={cost_start}")
    firestore_ops.upsert_pipeline_run(
        client,
        run_key=run_key,
        slot=cfg.slot,
        csv_run_id=csv_run_id or None,
        settings_run_id=settings_run_id or None,
        csv_rows_upserted=csv_rows,
        recorded_at=now_iso,
    )
    if (
        settings_run_dir is not None
        or include_night_plan
        or (monitoring_changes is not None and monitoring_changes.changed_count > 0)
    ):
        _refresh_dashboard_snapshots(cfg)
    else:
        print("[db_pipeline] dashboard snapshot: skipped (no changed inputs)")
    print("[db_pipeline] weekly backup: disabled (firestore backend)")
    print("[db_pipeline] done backend=firestore")


def main() -> int:
    cfg = sqlite_ops.PipelineConfig.from_env()
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_utc.isoformat().replace("+00:00", "Z")

    if cfg.write_only_slot_23 and cfg.slot != "23":
        print(f"[db_pipeline] skip write: slot={cfg.slot} and DATA_DB_WRITE_ONLY_23=true")
        return 0

    include_csv = _env_bool("DATA_PIPELINE_INCLUDE_CSV", True)
    include_settings = _env_bool("DATA_PIPELINE_INCLUDE_SETTINGS", True)
    include_night_plan = _env_bool("DATA_PIPELINE_INCLUDE_NIGHT_PLAN", True)
    csv_run_dir, settings_run_dir = sqlite_ops.find_latest_csv_and_settings_runs(cfg.artifacts_dir)
    if not include_csv:
        csv_run_dir = None
    if not include_settings:
        settings_run_dir = None
    if csv_run_dir is None and settings_run_dir is None:
        print("[db_pipeline] no eligible run dirs found")
        return 0

    if cfg.storage_sync_enabled:
        print("[db_pipeline] note: DATA_DB_SYNC_ENABLED=true ですが、逐次Cloud Storage同期は無効化されています。")

    if cfg.data_backend == "sqlite":
        _ingest_sqlite(
            cfg,
            csv_run_dir=csv_run_dir,
            settings_run_dir=settings_run_dir,
            now_iso=now_iso,
            now_utc=now_utc,
            include_night_plan=include_night_plan,
        )
        _update_ideal_max_after_csv(cfg, csv_run_dir, now_utc)
        return 0
    if cfg.data_backend == "postgres":
        _ingest_postgres(
            cfg,
            csv_run_dir=csv_run_dir,
            settings_run_dir=settings_run_dir,
            now_iso=now_iso,
            now_utc=now_utc,
            include_night_plan=include_night_plan,
        )
        _update_ideal_max_after_csv(cfg, csv_run_dir, now_utc)
        return 0
    if cfg.data_backend == "firestore":
        _ingest_firestore(
            cfg,
            csv_run_dir=csv_run_dir,
            settings_run_dir=settings_run_dir,
            now_iso=now_iso,
            include_night_plan=include_night_plan,
        )
        _update_ideal_max_after_csv(cfg, csv_run_dir, now_utc)
        return 0

    raise RuntimeError(f"unsupported DATA_BACKEND: {cfg.data_backend}")


if __name__ == "__main__":
    raise SystemExit(main())
