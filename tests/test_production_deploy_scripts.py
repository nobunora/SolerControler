from __future__ import annotations

import functools
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from job_manifest_fixture import ENV as MANIFEST_ENV, job_manifest, manifest_snapshot


ROOT = Path(__file__).resolve().parents[1]
REQUIRED_ENV_KEYS = {
    "GCP_PROJECT_ID",
    "GCP_REGION",
    "GCP_SCHEDULER_REGION",
    "GCP_RUNNER_REPOSITORY",
    "GCP_RUNNER_IMAGE_NAME",
    "GCP_DASHBOARD_REPOSITORY",
    "GCP_DASHBOARD_IMAGE_NAME",
    "GCP_DASHBOARD_SERVICE",
    "GCP_RUN_SERVICE_ACCOUNT",
    "GCP_RUN_SERVICE_ACCOUNT_NAME",
    "DATA_BACKEND",
    "FIRESTORE_PROJECT_ID",
    "FIRESTORE_DATABASE_ID",
    "DRIVE_BACKUP_FOLDER_ID",
    "SHEETS_SPREADSHEET_ID",
    "SHEETS_SHARE_EMAIL",
    "NIGHT_PLAN_ARCHIVE_GCS_PREFIX",
    "KP_MONITOR_USERNAME_SECRET",
    "KP_MONITOR_PASSWORD_SECRET",
    "DASHBOARD_BASIC_USER",
    "DASHBOARD_BASIC_PASSWORD",
    "DASHBOARD_SESSION_SECRET",
}


LAYOUT_ENTRIES = (
    "deploy_production_from_env.ps1",
    "deploy_control_jobs_image_only.ps1",
    "run_control_postdeploy_live_probe.ps1",
    "run_drive_backup_cloud_from_env.ps1",
)


def _manifest_job(name: str) -> dict:
    return next(job for job in job_manifest()["jobs"] if job["name"] == name)


def _env_example_keys() -> set[str]:
    keys: set[str] = set()
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if raw and not raw.startswith("#") and "=" in raw:
            keys.add(raw.split("=", 1)[0].strip())
    return keys


def _env_example_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if raw and not raw.startswith("#") and "=" in raw:
            key, value = raw.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def test_env_example_documents_every_required_production_setting() -> None:
    assert REQUIRED_ENV_KEYS <= _env_example_keys()


def test_agent_instructions_require_canonical_production_scripts() -> None:
    instructions = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert "## Production Operations (Mandatory)" in instructions
    assert "deploy_production_from_env.ps1 -ValidateOnly" in instructions
    assert "run_kpnet_import_from_env.ps1" in instructions
    assert "run_drive_backup_cloud_from_env.ps1" in instructions
    assert "run_cloud_job_from_env.ps1" in instructions
    assert "run_kpnet_soc_gap_report.ps1 -SkipDownload" in instructions
    assert "python scripts/security_check.py" in instructions
    assert "docs/current/ops/PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md" in instructions
    assert "Before every production deployment" in instructions


def test_agent_instructions_keep_ruff_as_lint_only() -> None:
    instructions = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert "Ruffはlint（`python -m ruff check .`）だけに使用する。" in instructions
    assert "formatterの実行、format checkの追加、Ruffによる一括整形は行わない。" in instructions


def test_production_deployment_runbook_documents_safe_resume_and_verification() -> None:
    runbook = (ROOT / "docs" / "current" / "ops" / "PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md").read_text(
        encoding="utf-8"
    )

    for required in (
        "-ValidateOnly",
        "-SkipPreRelease",
        "-StatePath",
        "-Resume",
        "scripts/run_cloud_job_from_env.ps1 -Slot 07 -DryRun",
        "Completed=True",
    ):
        assert required in runbook


def test_control_readonly_scope_is_rejected_in_favor_of_the_live_probed_rollout() -> None:
    wrapper = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(encoding="utf-8")

    assert "'control-readonly'" in wrapper
    assert "control-readonly cannot release control images" in wrapper
    assert "deploy_control_jobs_image_only.ps1 with its mandatory live probe" in wrapper


def test_manual_actual_import_cannot_overwrite_production_plan() -> None:
    script = (ROOT / "scripts" / "run_kpnet_import_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "$env:DATA_PIPELINE_INCLUDE_NIGHT_PLAN = 'false'" in script


def test_plan_refresh_cloud_job_mode_is_limited_to_slot_03() -> None:
    script = (ROOT / "scripts" / "run_cloud_job_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[switch]$PlanRefreshOnly" in script
    assert "-PlanRefreshOnly requires -Slot 03" in script
    assert "--args=--plan-refresh-only" in script


def test_manual_dry_run_requires_explicit_cloud_run_execution_conditions() -> None:
    script = (ROOT / "scripts" / "run_cloud_job_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "function Assert-LatestDryRunExecution" in script
    assert "if ($DryRun) {" in script
    assert "Assert-LatestDryRunExecution -JobName $jobName" in script
    assert "run jobs executions list" in script
    assert "$status = $executions[0].status" in script
    assert "$conditions = @($status.conditions)" in script
    assert "$status.PSObject.Properties.Name -contains 'failedCount'" in script
    for condition in ("Completed", "ResourcesAvailable", "Started", "ContainerReady"):
        assert f"'{condition}'" in script


def _run_dry_run_execution_assertions(cases: list[dict[str, object]]) -> list[dict]:
    """関数を1回のpwsh起動で読み込み、caseごとに偽のgcloud応答を差し替えて判定する。"""
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    command = r"""
$source = Get-Content -Raw -LiteralPath $env:RUNNER_SCRIPT
$start = $source.IndexOf('function Assert-LatestDryRunExecution')
$end = $source.IndexOf('$arguments =', $start)
Invoke-Expression $source.Substring($start, $end - $start)
function Invoke-TestGcloud {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Args)
    $global:LASTEXITCODE = [int]$script:case.exit_code
    if ($global:LASTEXITCODE -eq 0) { $script:case.executions }
}
$global:gcloud = 'Invoke-TestGcloud'
$outcomes = @(foreach ($script:case in ([Console]::In.ReadToEnd() | ConvertFrom-Json)) {
    try {
        $null = Assert-LatestDryRunExecution -JobName 'solar-battery-07' -ProjectId 'test-project' -Region 'test-region'
        @{ accepted = $true; error = '' }
    } catch { @{ accepted = $false; error = [string]$_ } }
})
ConvertTo-Json -InputObject $outcomes -Compress
"""
    completed = subprocess.run(
        [pwsh, "-NoProfile", "-Command", command],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        input=json.dumps([
            {"executions": json.dumps([case["execution"]]), "exit_code": case["exit_code"]} for case in cases
        ]),
        env={**os.environ, "RUNNER_SCRIPT": str(ROOT / "scripts" / "run_cloud_job_from_env.ps1")},
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    outcomes = json.loads(completed.stdout.splitlines()[-1])
    assert len(outcomes) == len(cases)
    return outcomes


def _completed_execution(*, failed_count: int = 0) -> dict[str, object]:
    return {
        "status": {
            "conditions": [
                {"type": condition, "status": "True"}
                for condition in ("Completed", "ResourcesAvailable", "Started", "ContainerReady")
            ],
            "failedCount": failed_count,
        }
    }


DRY_RUN_CONDITIONS = ("Completed", "ResourcesAvailable", "Started", "ContainerReady")
DRY_RUN_STATUSES = ("False", None)
DRY_RUN_INVALID_STATES = (
    ({}, "status was missing"),
    ({"status": {"conditions": []}}, "conditions were missing"),
    (_completed_execution(failed_count=1), "reported failed tasks"),
)


def _unready_execution(condition: str, condition_status: str | None) -> dict[str, object]:
    execution = _completed_execution()
    conditions = execution["status"]["conditions"]  # type: ignore[index]
    assert isinstance(conditions, list)
    if condition_status is None:
        execution["status"]["conditions"] = [  # type: ignore[index]
            item for item in conditions if item["type"] != condition
        ]
    else:
        for item in conditions:
            if item["type"] == condition:
                item["status"] = condition_status
    return execution


@functools.cache
def _dry_run_outcomes() -> dict[object, dict]:
    cases: dict[object, dict[str, object]] = {"accepted": {"execution": _completed_execution(), "exit_code": 0}}
    for condition in DRY_RUN_CONDITIONS:
        for condition_status in DRY_RUN_STATUSES:
            cases[(condition, condition_status)] = {
                "execution": _unready_execution(condition, condition_status), "exit_code": 0}
    for execution, expected_error in DRY_RUN_INVALID_STATES:
        cases[expected_error] = {"execution": execution, "exit_code": 0}
    cases["query_failure"] = {"execution": _completed_execution(), "exit_code": 1}
    return dict(zip(cases, _run_dry_run_execution_assertions(list(cases.values()))))


def test_manual_dry_run_execution_assertion_accepts_completed_execution() -> None:
    outcome = _dry_run_outcomes()["accepted"]

    assert outcome["accepted"], outcome["error"]


@pytest.mark.parametrize("condition", DRY_RUN_CONDITIONS)
@pytest.mark.parametrize("condition_status", DRY_RUN_STATUSES)
def test_manual_dry_run_execution_assertion_rejects_failed_or_missing_condition(
    condition: str, condition_status: str | None
) -> None:
    outcome = _dry_run_outcomes()[(condition, condition_status)]

    assert not outcome["accepted"]
    assert f"condition is not ready: {condition}" in outcome["error"]


@pytest.mark.parametrize(("execution", "expected_error"), DRY_RUN_INVALID_STATES)
def test_manual_dry_run_execution_assertion_rejects_invalid_execution_state(
    execution: dict[str, object], expected_error: str
) -> None:
    outcome = _dry_run_outcomes()[expected_error]

    assert not outcome["accepted"]
    assert expected_error in outcome["error"]


def test_manual_dry_run_execution_assertion_rejects_gcloud_status_query_failure() -> None:
    outcome = _dry_run_outcomes()["query_failure"]

    assert not outcome["accepted"]
    assert "execution status query failed" in outcome["error"]


def test_cloud_settings_roundtrip_job_is_explicit_and_can_run_at_any_time() -> None:
    runner = (ROOT / "scripts" / "run_cloud_job_from_env.ps1").read_text(encoding="utf-8")
    manifest = job_manifest()
    probe = _manifest_job("solar-battery-settings-roundtrip")
    runtime = (ROOT / "app" / "runtime" / "cloud_job.py").read_text(encoding="utf-8")

    assert "'settings-roundtrip'" in runner
    assert "Live settings round-trip requires -TestExecution." in runner
    assert "[ValidateRange(50, 50)]" in runner
    assert "[double]$SettingsRoundTripTargetSoc = 50" in runner
    assert "SETTINGS_ROUNDTRIP_TARGET_SOC=$SettingsRoundTripTargetSoc,DRY_RUN=false" in runner
    assert probe["max_retries"] == 0
    assert probe["environment"]["CLOUD_JOB_SLOT"] == "settings-roundtrip"
    assert all(item["target_job"] != probe["name"] for item in manifest["schedulers"])
    assert "run_settings_roundtrip(target_soc_percent=target_soc)" in runtime


def test_forecast_job_is_a_separate_bounded_non_control_deployment() -> None:
    forecast = _manifest_job("solar-forecast-daily")
    script = (ROOT / "scripts" / "deploy_separated_forecast_from_env.ps1").read_text(encoding="utf-8")

    assert forecast["image_role"] == "planner"
    assert forecast["args"] == ["planner_job_main.py"] and forecast["max_retries"] == 0
    # 予測Jobは制御のslotを持たない。
    assert "CLOUD_JOB_SLOT" not in {**job_manifest()["common_environment"], **forecast["environment"]}
    updates = [line for line in script.splitlines() if "'run', 'jobs', 'update'" in line]
    assert updates and all("'solar-forecast-daily'" in line for line in updates)


def test_separated_forecast_timeout_is_900_seconds_and_ends_before_the_charge_job() -> None:
    from app.runtime.night_soc_time_contract import deployment_schedule

    manifest = json.loads((ROOT / "scripts" / "separated_job_manifest.json").read_text(encoding="utf-8"))
    job = next(item for item in manifest["jobs"] if item["name"] == "solar-forecast-daily")
    assert job["task_timeout_seconds"] == 900 and job["max_retries"] == 0
    night = deployment_schedule()
    # 起動待ち(記録では最大105秒)を足しても、02:00の充電Jobより前に終わる。
    assert int(night["forecast_minutes"]) * 60 + 900 + 105 < int(night["start_minutes"]) * 60
    for name in ("deploy_separated_runtime.ps1", "deploy_separated_forecast_from_env.ps1"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "'--task-timeout', '900'" in script


def test_runbook_fixes_single_build_cache_resume_and_roundtrip_rules() -> None:
    runbook = (ROOT / "docs" / "current" / "ops" / "PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md").read_text(
        encoding="utf-8"
    )

    for required in (
        "一つのcommitへ固定",
        "同一commitでrunnerを複数回ビルドしない",
        "Cloud Runの再試行は0回",
        "同じ状態ファイルの`-Resume`",
    ):
        assert required in runbook


def test_runbook_keeps_fixed_paths_and_excludes_unsafe_recovery_commands() -> None:
    runbook = (ROOT / "docs/current/ops/PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md").read_text(encoding="utf-8")
    instructions = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "fixed execution paths and prohibited procedures in section 0" in instructions
    for contract in (
        "## 0. 固定した実行経路と禁止手順",
        "cloudbuild.web.yaml",
        "Dockerfile.web",
        "checks`配列の必須項目がすべて`success",
        "commit/digest/fixture SHA/receipt identity",
        "SOC read失敗を理由にforced/greenのSET・保持・復元を自動で繰り返す",
        "元のcommit/layout/scope/状態ファイルを保持",
    ):
        assert contract in runbook
    unsafe_flags = (
        "-SkipJobBuild", "-SkipDashboardBuild", "-SkipJobDeploy", "-SkipJob23Deploy",
        "-SkipJob03Deploy", "-SkipJob07Deploy", "-SkipKpNetImport", "-SkipDriveBackup",
    )
    blocks = runbook.split("```powershell")[1:]
    for block in blocks:
        command = block.split("```", 1)[0]
        assert "runner:latest" not in command
        assert not any(flag in command for flag in unsafe_flags), command
    assert "成功確認後だけ、ビルド済みの" not in runbook
    assert "status=complete` を確認してから" not in runbook


def test_web_cloudbuild_requires_an_explicit_image_substitution() -> None:
    config = (ROOT / "cloudbuild.web.yaml").read_text(encoding="utf-8")

    assert config.count("${_WEB_IMAGE}") == 2
    assert "codrivernavi-web" not in config


def test_deploy_rejects_implicit_empty_backup_destinations() -> None:
    wrapper = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(encoding="utf-8")
    environment = job_manifest()["common_environment"]

    assert environment["SHEETS_EXPORT_ENABLED"] == "true"
    for key in ("DRIVE_BACKUP_FOLDER_ID", "SHEETS_SPREADSHEET_ID"):
        # 値は.envから解決し、空なら正式入口が更新前に止める。
        assert environment[key] == "${" + key + "}"
        assert f"'{key}'" in wrapper[wrapper.index("Assert-ProductionEnv @("):wrapper.index("$projectId =")]


def test_production_export_cost_configuration_matches_inactive_contract() -> None:
    environment = job_manifest()["common_environment"]

    assert environment["SOC_EXPORT_CONTRACT_STATUS"] == "inactive"
    assert environment["SOC_EXPORT_VALUE_MODE"] == "neutral"
    assert environment["SOC_SELL_REVENUE_YEN_PER_KWH"] == "0"


def test_production_adjust03_has_independent_time_ownership() -> None:
    from app.runtime.night_soc_time_contract import (
        CONTROL_HARD_CUTOFF,
        FINAL_STANDBY_START_CUTOFF,
        FORCED_MONITOR_CUTOFF,
    )

    # cron、timeout、再試行3回はtest_job_manifest_is_well_formed_and_keeps_protected_valuesで確認する。
    environment = {**job_manifest()["common_environment"], **_manifest_job("solar-battery-03")["environment"]}
    assert "ADJUST03_FORCE_MONITOR_CUTOFF_HHMM" not in environment
    assert (FORCED_MONITOR_CUTOFF.hour, FORCED_MONITOR_CUTOFF.minute) == (6, 45)
    assert (FINAL_STANDBY_START_CUTOFF.hour, FINAL_STANDBY_START_CUTOFF.minute) == (6, 50)
    assert (CONTROL_HARD_CUTOFF.hour, CONTROL_HARD_CUTOFF.minute) == (6, 55)


def test_production_disables_fixed_weather_upside_scenario() -> None:
    assert job_manifest()["common_environment"]["SOC_COST_WEATHER_UPSIDE_SCENARIO_ENABLED"] == "false"


def test_production_enables_smoothed_paired_pv_load_scenarios() -> None:
    assert job_manifest()["common_environment"]["SOC_COST_PAIRED_SCENARIOS_ENABLED"] == "true"


def test_example_preserves_production_soc_and_export_safety_settings() -> None:
    values = _env_example_values()

    assert values["NIGHT_RESERVE_SOC_PERCENT"] == "0"
    assert values["SOC_EXPORT_CONTRACT_STATUS"] == "inactive"
    assert values["SOC_EXPORT_VALUE_MODE"] == "neutral"
    assert values["SOC_SELL_REVENUE_YEN_PER_KWH"] == "0"


def test_production_uses_previous_billing_period_without_heuristic_tier_penalties() -> None:
    values = _env_example_values()
    environment = job_manifest()["common_environment"]

    assert values["SOC_MONTHLY_TARIFF_PROJECTION_ENABLED"] == "true"
    assert values["SOC_TIER1_CROSSING_PENALTY_YEN_PER_KWH"] == "0"
    assert values["SOC_TIER2_EXTRA_PENALTY_YEN_PER_KWH"] == "0"
    assert values["SOC_TIER3_EXTRA_PENALTY_YEN_PER_KWH"] == "0"
    assert environment["SOC_MONTHLY_TARIFF_PROJECTION_ENABLED"] == "true"
    assert environment["SOC_MONTHLY_TIER_LANDING_ENABLED"] == "false"
    assert environment["SOC_TIER3_EXTRA_PENALTY_YEN_PER_KWH"] == "0"
    assert _manifest_job("solar-battery-03")["environment"]["ADJUST03_MIN_TARGET_SOC_PERCENT"] == "0"
    assert environment["NIGHT_RESERVE_SOC_PERCENT"] == "0"


def test_production_deploy_supports_non_mutating_validation() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[switch]$ValidateOnly" in script
    assert "'check_production_env.ps1') -CheckCloud" in script
    assert "No deployment was performed" in script


def test_forecast_scheduler_access_repair_is_scoped_and_verifiable() -> None:
    script = (ROOT / "scripts" / "repair_forecast_scheduler_access_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "Import-ProductionEnv" in script
    assert "solar-forecast-daily-0230" in script
    assert "solar-forecast-daily" in script
    assert "roles/run.invoker" in script
    assert "[switch]$ValidateOnly" in script
    assert "get-iam-policy" in script
    assert "add-iam-policy-binding" in script
    assert "solar-battery-23" not in script
    assert "solar-battery-03" not in script
    assert "solar-battery-07" not in script


def test_production_deploy_has_no_scope_guessing_or_manual_stage_skips() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[ValidateSet('auto', 'full', 'runner', 'forecast', 'dashboard', 'control-readonly')]" in script
    parameters = script[script.index("param("):script.index("$ErrorActionPreference")]
    # 省けるのは事前検査だけ(同commitのpreflight成功が条件)。工程は状態ファイルの-Resumeで再開する。
    assert re.findall(r"\$Skip\w+", parameters) == ["$SkipPreRelease"]


def test_production_deploy_records_safe_stage_details() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "error_detail = $null" in script
    assert "Get-SafeErrorDetail" in script
    assert "Where-Object { $_ -notmatch '(?i)password|secret|token|authorization|credential' }" in script
    assert "--ignore-file .gcloudignore-separated" in script


def test_every_production_deploy_runs_the_50_percent_forced_charge_roundtrip() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )
    wrapper = (ROOT / "scripts" / "run_kpnet_settings_roundtrip_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[ValidateRange(50, 50)]" in script
    assert "[double]$SettingsRoundTripTargetSoc = 50" in script
    assert "-Name 'settings_roundtrip'" in script
    assert "run_cloud_job_from_env.ps1" in script
    assert "-Slot settings-roundtrip" in script
    assert "-TestExecution" in script
    assert "Invoke-DeploymentStage -Name 'settings_roundtrip' -Skip:$false" in script
    assert "secrets versions access latest" in wrapper
    assert "Remove-Item Env:KP_MONITOR_USERNAME" in wrapper


def test_manual_drive_backup_passes_kpnet_credentials_for_device_readback() -> None:
    script = (ROOT / "scripts" / "run_drive_backup_cloud_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "KP_MONITOR_USERNAME_SECRET" in script
    assert "KP_MONITOR_PASSWORD_SECRET" in script
    assert "'--set-secrets'" in script
    assert "KP_MONITOR_USERNAME=$usernameSecret" in script
    assert "KP_MONITOR_PASSWORD=$passwordSecret" in script


def test_deployment_stage_state_uses_explicit_dictionary_or_json_lookup() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "function Get-DeploymentStageRecord" in script
    assert "$state.stages[$Name]" in script
    assert "$state.stages.PSObject.Properties[$Name]" in script
    assert "Get-DeploymentStageRecord -Name $Name" in script


def test_separated_build_uses_explicit_cache_and_narrow_context() -> None:
    script = (ROOT / "scripts" / "deploy_separated_runtime.ps1").read_text(encoding="utf-8")
    build = (ROOT / "cloudbuild.separated.yaml").read_text(encoding="utf-8")
    ignore = (ROOT / ".gcloudignore-separated").read_text(encoding="utf-8")

    assert "cloudbuild.separated.yaml" in script
    assert ".gcloudignore-separated" in script
    assert build.count("--cache-from") == build.count("allowFailure: true") == 3
    assert "tests/" in ignore
    assert "artifacts/" in ignore


def test_cloud_validation_checks_every_production_entrypoint() -> None:
    script = (ROOT / "scripts" / "check_production_env.ps1").read_text(
        encoding="utf-8"
    )

    for slot in ("23", "03", "07"):
        assert f"solar-battery-{slot}" in script
        assert f"solar-battery-run-{slot}" in script
    assert "$ready -ne 'True'" in script
    assert "$state -ne 'ENABLED'" in script


def test_production_gate_automates_backup_security_and_validation() -> None:
    script = (ROOT / "scripts" / "production_deployment_gate.ps1").read_text(
        encoding="utf-8"
    )

    for required in (
        "working_tree_clean",
        "git_diff_check",
        "env_is_ignored_and_unstaged",
        "backup_local.ps1",
        "security_check.py",
        "deploy_production_from_env.ps1",
        "-ValidateOnly",
        "production_deployment_preflight",
        "firestore_read_compatibility",
        "check_firestore_reads_from_env.ps1",
    ):
        assert required in script
    assert "StatePath must remain under artifacts/deployment_state" in script


def test_production_gate_records_safe_failure_details() -> None:
    script = (ROOT / "scripts" / "production_deployment_gate.ps1").read_text(
        encoding="utf-8"
    )

    assert "error_detail = $null" in script
    assert "Get-SafeErrorDetail" in script
    assert "Where-Object { $_ -notmatch '(?i)password|secret|token|authorization|credential' }" in script


def test_deployment_resume_requires_same_commit_and_successful_stages() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[switch]$Resume" in script
    assert "Resume state belongs to a different repository commit." in script
    assert "if ($state.stages.pre_release.status -eq 'success')" in script
    assert "if ($state.stages.dashboard.status -eq 'success')" in script
    assert "status = 'running'" in script
    assert "error_code = 'command_failed'" in script
    assert "StatePath must remain under artifacts/deployment_state" in script


def test_local_source_backup_excludes_credential_environment_files() -> None:
    script = (ROOT / "scripts" / "backup_local.ps1").read_text(encoding="utf-8")

    assert '".env"' in script
    assert "StartsWith('.env.')" in script
    assert "-ne '.env.example'" in script


def test_manual_backup_job_name_is_unique_per_execution() -> None:
    script = (ROOT / "scripts" / "run_drive_backup_cloud_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "yyyyMMddHHmmss" in script
    assert "$PID" in script
    assert "$backupSucceeded = $false" in script
    assert "$backupSucceeded = $true" in script
    assert "temporary job cleanup failed" in script
    assert "exit 0" in script


def test_operational_backup_redacts_secrets_and_does_not_read_secret_values() -> None:
    script = (ROOT / "scripts" / "backup_operational_state_from_env.ps1").read_text(encoding="utf-8")

    assert "secret_metadata.json" in script
    assert "project_iam_policy.json" in script
    assert "secret_values_included = $false" in script
    assert "versions access" not in script
    assert "[REDACTED]" in script


def test_security_check_compares_sensitive_dotenv_values_with_tracked_files() -> None:
    script = (ROOT / "scripts" / "security_check.py").read_text(encoding="utf-8")

    assert '"git", "ls-files", "-z"' in script
    assert '"DRIVE_BACKUP_FOLDER_ID"' in script
    assert '"SHEETS_SPREADSHEET_ID"' in script
    assert "value.encode(\"utf-8\") in content" in script


@pytest.mark.parametrize("fault", (None, "manifest_plain", "manifest_no_secret", "script"))
def test_security_check_rejects_credentials_passed_as_plain_environment(tmp_path: Path, fault: str | None) -> None:
    spec = importlib.util.spec_from_file_location("security_check", ROOT / "scripts" / "security_check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = job_manifest()
    line = "--set-secrets KP_MONITOR_PASSWORD=x:latest"
    if fault == "manifest_plain":
        manifest["jobs"][0]["environment"]["KP_MONITOR_PASSWORD"] = "x"
    elif fault == "manifest_no_secret":
        del manifest["secret_environment"]["KP_MONITOR_USERNAME"]
    elif fault == "script":
        line = "--set-env-vars KP_MONITOR_PASSWORD=x"
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "separated_job_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "scripts" / "deploy.ps1").write_text(line, encoding="utf-8")
    failures: list[str] = []

    module._check_deploy_credentials(tmp_path, failures)

    assert len(failures) == (0 if fault is None else 1)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
def test_production_env_loader_rejects_a_missing_required_value(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GCP_PROJECT_ID=\n", encoding="utf-8")
    helper = ROOT / "scripts" / "production_env.ps1"
    command = (
        f". '{helper}'; Import-ProductionEnv -Path '{env_file}'; "
        "Get-RequiredProductionEnv -Name 'GCP_PROJECT_ID'"
    )

    completed = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert completed.returncode != 0
    assert "missing or empty" in completed.stderr


def test_scheduled_and_manual_backups_have_explicit_memory_for_plan_generations() -> None:
    backup = (ROOT / "scripts" / "run_drive_backup_cloud_from_env.ps1").read_text(encoding="utf-8")
    assert _manifest_job("solar-drive-backup")["memory"] == "1Gi"
    assert "$backupMemory = '1Gi'" in backup
    assert "'--memory', $backupMemory" in backup
    assert "if ($UpdateScheduledJobMemory)" in backup
    assert "--memory $backupMemory" in backup


LAYOUT_RESOLVED = (
    ("separated", "", "separated"),
    ("Separated", "", "separated"),
    ("", "-SeparatedRuntime", "separated"),
)
LAYOUT_REFUSED = (
    ("", "", "SOLAR_RUNTIME_LAYOUT is not set"),
    ("legacy", "", "SOLAR_RUNTIME_LAYOUT=legacy is no longer supported"),
    ("legacy", "-SeparatedRuntime", "SOLAR_RUNTIME_LAYOUT=legacy is no longer supported"),
    ("typo", "", "must be 'separated'"),
    ("typo", "-SeparatedRuntime", "must be 'separated'"),
)


@functools.cache
def _layout_outcomes() -> dict[tuple[str, str], dict]:
    """helperを1回だけ読み込み、caseごとに環境変数を差し替えて解決する。"""
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    helper = ROOT / "scripts" / "production_env.ps1"
    cases = [(layout, arguments) for layout, arguments, _ in (*LAYOUT_RESOLVED, *LAYOUT_REFUSED)]
    calls = "".join(
        f"$env:SOLAR_RUNTIME_LAYOUT = '{layout}'\n"
        f"try {{ $value = [string](Resolve-ProductionRuntimeLayout {arguments}); "
        "$outcomes += @{accepted=$true;value=$value;error=''} } "
        "catch { $outcomes += @{accepted=$false;value='';error=[string]$_} }\n"
        for layout, arguments in cases
    )
    completed = subprocess.run(
        [pwsh, "-NoProfile", "-Command",
         f". '{helper}'\n$outcomes = @()\n{calls}ConvertTo-Json -InputObject $outcomes -Compress"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    outcomes = json.loads(completed.stdout.splitlines()[-1])
    assert len(outcomes) == len(cases)
    return dict(zip(cases, outcomes))


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
@pytest.mark.parametrize(("layout", "arguments", "expected"), LAYOUT_RESOLVED)
def test_runtime_layout_resolves_only_explicit_choices(layout: str, arguments: str, expected: str) -> None:
    outcome = _layout_outcomes()[(layout, arguments)]

    assert outcome["accepted"], outcome["error"]
    assert outcome["value"].strip() == expected


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
@pytest.mark.parametrize(("layout", "arguments", "message"), LAYOUT_REFUSED)
def test_runtime_layout_refuses_missing_stale_and_unknown_values(layout: str, arguments: str, message: str) -> None:
    outcome = _layout_outcomes()[(layout, arguments)]

    assert not outcome["accepted"]
    assert message in outcome["error"]


def test_every_layout_dependent_entry_resolves_the_layout_before_acting() -> None:
    scripts = ROOT / "scripts"
    wrapper = (scripts / "deploy_production_from_env.ps1").read_text(encoding="utf-8")

    # -ValidateOnlyより前に解決して表示するので、検証でも構成が分かる。
    assert wrapper.index("Resolve-ProductionRuntimeLayout") < wrapper.index("if ($ValidateOnly)")
    assert wrapper.index('Write-Host "Runtime layout:') < wrapper.index("if ($ValidateOnly)")
    for name in LAYOUT_ENTRIES[1:]:
        script = (scripts / name).read_text(encoding="utf-8")
        assert script.index("Resolve-ProductionRuntimeLayout") < script.index("& $gcloud"), name
    assert _env_example_values()["SOLAR_RUNTIME_LAYOUT"] == "separated"


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
def test_removed_legacy_switch_is_an_error_instead_of_being_ignored() -> None:
    # 実行はしない。引数定義だけを読み、未知の引数を拒否する形(共通引数を持つ=CmdletBinding)かを確認する。
    command = "; ".join(
        f"$c = Get-Command '{ROOT / 'scripts' / name}'; "
        f"if (-not $c.Parameters.ContainsKey('Verbose') -or $c.Parameters.ContainsKey('AllowLegacyLayout')) {{ throw '{name}' }}"
        for name in LAYOUT_ENTRIES
    )
    result = subprocess.run(
        [shutil.which("pwsh") or "pwsh", "-NoProfile", "-Command", command],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr


def test_legacy_single_image_files_and_references_are_gone() -> None:
    removed = (
        "Dockerfile", "Dockerfile.dashboard", "cloudbuild.runner.yaml", "cloudbuild.dashboard.yaml",
        ".gcloudignore-runner", ".gcloudignore-dashboard", "requirements-runner.txt", "requirements-dashboard.txt",
        "postdeploy_probe_main.py", "scripts/deploy_gcp_jobs.ps1", "scripts/release_control_jobs_with_live_proof.ps1",
    )
    for name in removed:
        assert not (ROOT / name).exists(), name
    for path in (ROOT / "scripts").glob("*.ps1"):
        text = path.read_text(encoding="utf-8-sig")
        assert not [name for name in removed[1:] if name.rsplit("/", 1)[-1] in text], path.name


def test_job_manifest_is_well_formed_and_keeps_protected_values() -> None:
    from app.runtime.night_soc_operational_contract import SLOT03_CLOUD_RUN_MAX_RETRIES
    from app.runtime.night_soc_time_contract import deployment_schedule

    manifest = job_manifest()
    jobs = {job["name"]: job for job in manifest["jobs"]}
    schedulers = {item["name"]: item for item in manifest["schedulers"]}
    assert len(jobs) == len(manifest["jobs"])
    assert len(schedulers) == len(manifest["schedulers"])
    for job in jobs.values():
        assert job["image_role"] in {"planner", "control"}
        assert job["command"] and job["args"] and job["memory"] and job["cpu"]
        assert job["task_timeout_seconds"] > 0 and job["max_retries"] >= 0
    for scheduler in schedulers.values():
        assert scheduler["target_job"] in jobs
        assert scheduler["time_zone"] == "Asia/Tokyo"
        assert len(scheduler["schedule"].split()) == 5
    # 02:00の充電Jobの再試行3回と、設定往復Jobの再試行0回・Schedulerなしは保護値。
    assert jobs["solar-battery-03"]["max_retries"] == SLOT03_CLOUD_RUN_MAX_RETRIES == 3
    assert "HISTORICAL_FAILURE_LOCK" in jobs["solar-battery-03"]["protected_values"]["max_retries"]
    probe = jobs["solar-battery-settings-roundtrip"]
    assert probe["max_retries"] == 0 and probe["task_count"] == 1
    assert "HISTORICAL_FAILURE_LOCK" in probe["protected_values"]["max_retries"]
    assert all(item["target_job"] != "solar-battery-settings-roundtrip" for item in schedulers.values())
    night = deployment_schedule()
    assert jobs["solar-battery-03"]["task_timeout_seconds"] == night["control_timeout_seconds"]
    assert schedulers["solar-battery-run-03"]["schedule"] == night["control_cron"]
    assert schedulers["solar-forecast-daily-0230"]["schedule"] == night["forecast_cron"]
    # 識別子は.envに置き、追跡するmanifestへは書かない。
    text = json.dumps(manifest)
    for forbidden in ("gs://", "pkg.dev", "iam.gserviceaccount.com", "projects/"):
        assert forbidden not in text


def _check_manifest(tmp_path: Path, snapshot: dict) -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return subprocess.run(
        [pwsh, "-NoProfile", "-File", str(ROOT / "scripts" / "check_job_manifest_from_env.ps1"),
         "-SnapshotPath", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        # 正式ゲートの中では本物の.envの値が環境変数に入っている。架空の値で上書きして比較する。
        env={**os.environ, **MANIFEST_ENV},
    )


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
def test_job_manifest_check_reports_only_differences(tmp_path: Path) -> None:
    snapshot = manifest_snapshot()
    matched = _check_manifest(tmp_path, snapshot)
    assert matched.returncode == 0, matched.stdout + matched.stderr

    charge = next(job for job in snapshot["jobs"] if job["metadata"]["name"] == "solar-battery-03")
    charge["spec"]["template"]["spec"]["template"]["spec"]["maxRetries"] = 0
    probe = next(job for job in snapshot["jobs"] if job["metadata"]["name"] == "solar-battery-settings-roundtrip")
    probe["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["args"] = ["gs://private-bucket/x"]
    snapshot["schedulers"].pop()

    changed = _check_manifest(tmp_path, snapshot)

    assert changed.returncode == 1
    assert "DIFF job solar-battery-03 max_retries expected=3 actual=0" in changed.stdout
    assert "missing in production" in changed.stdout
    assert "private-bucket" not in changed.stdout + changed.stderr


def test_job_manifest_check_hides_changed_environment_values(tmp_path: Path) -> None:
    snapshot = manifest_snapshot()
    container = snapshot["jobs"][0]["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
    changed = {"KP_WORKFLOW_MODE": "private-value", "DAY_RATE_YEN_PER_KWH": "99"}
    for entry in container["env"]:
        entry["value"] = changed.get(entry["name"], entry.get("value", ""))
    container["env"] = [entry for entry in container["env"] if entry["name"] != "KP_MONITOR_PASSWORD"]

    result = _check_manifest(tmp_path, snapshot)

    assert result.returncode == 1
    assert "env:DAY_RATE_YEN_PER_KWH expected=31 actual=99" in result.stdout
    assert "env:KP_WORKFLOW_MODE expected=settings actual=<hidden>" in result.stdout
    assert "secret:KP_MONITOR_PASSWORD expected=<from .env> actual=<missing>" in result.stdout
    assert "private-value" not in result.stdout + result.stderr


def test_job_manifest_check_is_read_only() -> None:
    for name in ("check_job_manifest_from_env.ps1", "job_manifest.ps1"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        for mutation in ("'update'", "'deploy'", "'create'", "'delete'", "'execute'", "'replace'", "'resume'", "'pause'"):
            assert mutation not in script, name


@pytest.mark.parametrize(
    ("ignore_name", "dockerfiles"),
    (
        (".gcloudignore-separated", ("Dockerfile.planner", "Dockerfile.control", "Dockerfile.web")),
        (".dockerignore", ("Dockerfile.planner", "Dockerfile.control", "Dockerfile.web")),
    ),
)
def test_build_context_excludes_local_only_paths_but_keeps_copied_sources(
    ignore_name: str, dockerfiles: tuple[str, ...]
) -> None:
    patterns = [
        line.strip() for line in (ROOT / ignore_name).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    for required in (".claude/", ".codebase-memory/", ".vscode/", "artifacts/"):
        assert required in patterns
    excluded = {pattern.strip("/") for pattern in patterns if not pattern.startswith("!")}
    for dockerfile in dockerfiles:
        for line in (ROOT / dockerfile).read_text(encoding="utf-8").splitlines():
            if not line.startswith("COPY ") or "--from=" in line:
                continue
            for source in line.split()[1:-1]:
                parts = source.removeprefix("./").rstrip("/").split("/")
                for depth in range(1, len(parts) + 1):
                    assert "/".join(parts[:depth]) not in excluded, f"{ignore_name} excludes {source}"
