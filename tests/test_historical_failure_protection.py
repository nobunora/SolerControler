from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_user_authorized_20260829_time_ownership_replaces_cross_slot_gate() -> None:
    doc = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    assert "2026-08-29 利用者承認" in doc
    assert "06:45 realtime監視停止・06:50最終standby開始停止・06:55 I/O停止" in doc


def test_legacy_cross_slot_gate_has_no_scheduled_entrypoint() -> None:
    source = (ROOT / "app/runtime/slot_orchestration.py").read_text(encoding="utf-8")
    assert "_assert_day_transition_allowed" not in source
    assert "_manual_soc_operation_enabled" not in source
    assert "_run_optional_04_exports_and_backups" not in source


def test_protection_document_retires_obsolete_cross_slot_contract_symbols() -> None:
    doc = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    for obsolete in ("manual opt-in", "07 green gate", "_apply_03_confirmed_standby", "30%実行床"):
        assert obsolete not in doc
    assert "device read-back" in doc
    assert "時刻所有権" in doc


def test_retired_architecture_document_points_only_to_current_independent_slot_contract() -> None:
    doc = (ROOT / "docs/current/architecture/NIGHT_SOC_SINGLE_OWNER_IMPLEMENTATION_SPEC_JA.md").read_text(encoding="utf-8")
    protection = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")

    assert "退役した歴史的設計" in doc
    assert "2026-08-29の利用者承認" in doc
    assert "app/runtime/night_soc_time_contract.py" in doc
    assert "app/runtime/night_soc_time_contract.py" in protection
    for retired_directive in ("NIGHT_SOC_MANUAL_OPERATION", "ADJUST03_MIN_TARGET_SOC_PERCENT", "LEASE_ACQUIRED"):
        assert retired_directive not in doc


def test_job_definition_locks_moved_with_their_wording_and_values() -> None:
    source = (ROOT / "scripts/apply_job_manifest_from_env.ps1").read_text(encoding="utf-8")
    protection = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    wording = " ".join(line.strip().removeprefix("#").strip() for line in source.splitlines())
    for lock in (
        "HISTORICAL_FAILURE_LOCK (2026-09-09 user-authorized retry replacement; "
        "replaces the 2026-08-29 no-platform-retry rule): permit three Cloud Run retries.",
        "HISTORICAL_FAILURE_LOCK (ee84e43, bf48f42, 5e46ff8): the live settings "
        "probe is explicit, non-scheduled, and must never be retried automatically.",
    ):
        assert lock in wording
    # 検査は本番の読み取りより先に実行する。
    assert source.index("Assert-ProtectedJobContract $manifest") < source.index("$snapshot = Read-Snapshot")
    assert "2026-12-27 利用者承認の移設" in protection
    assert protection.count("scripts/apply_job_manifest_from_env.ps1::Assert-ProtectedJobContract") == 2


def test_forecast_step_retry_keeps_the_recovery_first_lock_and_its_record() -> None:
    source = (ROOT / "app/runtime/forecast_job.py").read_text(encoding="utf-8")
    protection = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    lock = source[source.index("HISTORICAL_FAILURE_LOCK: recover prior saved forecasts"):]
    assert "a successful new day must not leave yesterday missing" in lock
    assert "2026-12-26 user-approved" in lock
    steps = ("recover_missing_forecast_snapshots(", '"kpnet_main.py"', '"db_pipeline_main.py"', '"energy_model_main.py"')
    positions = [lock.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "2026-12-26 利用者承認の修正(予測ジョブのやり直し)" in protection


def test_missing_billing_days_keep_the_cheap_tariff_lock_and_its_record() -> None:
    source = (ROOT / "app/energy_plan/monitoring_history.py").read_text(encoding="utf-8")
    protection = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    lock = source[source.index("HISTORICAL_FAILURE_LOCK: a new CSV month must not reset billing-period buy"):]
    assert "2026-12-26 user-approved" in lock
    assert "missing_billing_days_projection" in lock
    assert "2026-12-26 利用者承認の修正(請求期間の欠損日)" in protection


def test_retired_night_soc_lease_is_recorded_and_not_restored() -> None:
    source = (ROOT / "app/runtime/plan_persistence.py").read_text(encoding="utf-8")
    protection = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    retired = protection[protection.index("## 2026-12-27 利用者承認で退役した保護契約"):]
    assert "acquire_night_soc_lease" in retired
    for commit in ("79361c4", "f910b98", "0a804f4", "badd209"):
        assert commit in retired
    assert "lease" not in source
    # 唯一の書込み処理なので、復活の判断が終わるまで一緒に消さない。
    assert "def persist_previous_day_soc_feedback(" in source
    # leaseをDB非依存の制御へ戻さないlockは、動作中のコード側に残る。
    for path in ("app/runtime/slot_orchestration.py", "app/runtime/cloud_job.py", "app/separated_runtime/control.py"):
        live = (ROOT / path).read_text(encoding="utf-8")
        assert "HISTORICAL_FAILURE_LOCK" in live
        assert "acquire_night_soc_lease" not in live


def test_retired_pv_chain_locks_are_recorded_and_live_locks_remain() -> None:
    protection = (ROOT / "docs/current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md").read_text(encoding="utf-8")
    start = protection.index("## 2026-12-27 利用者承認で退役した保護契約")
    retired = protection[start:protection.index("## 履歴の扱い", start)]
    for item in ("_build_selected_pv_forecast", "_physical_vector_residual_correction", "ebe998b", "5bd41fa", "c9f5312"):
        assert item in retired
    # 旧PV経路は、名前だけでも計画作成の経路へ戻さない。
    assert not (ROOT / "app/energy_plan/pv_selection.py").exists()
    for path in ("app/energy_plan/workflow.py", "app/forecasting/correction.py", "app/forecasting/correction_model.py"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "_build_selected_pv_forecast" not in source
        assert "_physical_vector_residual_correction" not in source
    # 同じ障害を防ぐlockは、動作中のコードに残る。
    history = (ROOT / "app/energy_plan/monitoring_history.py").read_text(encoding="utf-8")
    assert "HISTORICAL_FAILURE_LOCK: forecast history is seven observed complete days" in history
    totals = (ROOT / "app/forecasting/correction_calculations.py").read_text(encoding="utf-8")
    assert "HISTORICAL_FAILURE_LOCK: An invalid interval invalidates that hour's PV." in totals
