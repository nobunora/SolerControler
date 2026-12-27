from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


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
    deploy = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert "'control-readonly'" in wrapper
    assert "control-readonly cannot release control images" in wrapper
    assert "deploy_control_jobs_image_only.ps1 with its mandatory live probe" in wrapper
    assert "[switch]$SkipSchedulerDeploy" in deploy
    assert "[switch]$SkipLegacyResourceCleanup" in deploy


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


def _run_dry_run_execution_assertion(
    execution: dict[str, object], *, gcloud_exit_code: int = 0
) -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    execution_json = base64.b64encode(json.dumps([execution]).encode()).decode()
    command = r"""
$source = Get-Content -Raw -LiteralPath $env:RUNNER_SCRIPT
$start = $source.IndexOf('function Assert-LatestDryRunExecution')
$end = $source.IndexOf('$arguments =', $start)
Invoke-Expression $source.Substring($start, $end - $start)
function Invoke-TestGcloud {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Args)
    $global:LASTEXITCODE = [int]$env:TEST_GCLOUD_EXIT
    if ($global:LASTEXITCODE -eq 0) {
        [System.Text.Encoding]::UTF8.GetString(
            [System.Convert]::FromBase64String($env:TEST_GCLOUD_EXECUTION_JSON)
        )
    }
}
$global:gcloud = 'Invoke-TestGcloud'
Assert-LatestDryRunExecution -JobName 'solar-battery-07' -ProjectId 'test-project' -Region 'test-region'
"""
    return subprocess.run(
        [pwsh, "-NoProfile", "-Command", command],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "RUNNER_SCRIPT": str(ROOT / "scripts" / "run_cloud_job_from_env.ps1"),
            "TEST_GCLOUD_EXIT": str(gcloud_exit_code),
            "TEST_GCLOUD_EXECUTION_JSON": execution_json,
        },
    )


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


def test_manual_dry_run_execution_assertion_accepts_completed_execution() -> None:
    result = _run_dry_run_execution_assertion(_completed_execution())

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("condition", ("Completed", "ResourcesAvailable", "Started", "ContainerReady"))
@pytest.mark.parametrize("condition_status", ("False", None))
def test_manual_dry_run_execution_assertion_rejects_failed_or_missing_condition(
    condition: str, condition_status: str | None
) -> None:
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

    result = _run_dry_run_execution_assertion(execution)

    assert result.returncode != 0
    assert f"condition is not ready: {condition}" in result.stderr


@pytest.mark.parametrize(
    ("execution", "expected_error"),
    (
        ({}, "status was missing"),
        ({"status": {"conditions": []}}, "conditions were missing"),
        (_completed_execution(failed_count=1), "reported failed tasks"),
    ),
)
def test_manual_dry_run_execution_assertion_rejects_invalid_execution_state(
    execution: dict[str, object], expected_error: str
) -> None:
    result = _run_dry_run_execution_assertion(execution)

    assert result.returncode != 0
    assert expected_error in result.stderr


def test_manual_dry_run_execution_assertion_rejects_gcloud_status_query_failure() -> None:
    result = _run_dry_run_execution_assertion(_completed_execution(), gcloud_exit_code=1)

    assert result.returncode != 0
    assert "execution status query failed" in result.stderr


def test_cloud_settings_roundtrip_job_is_explicit_and_can_run_at_any_time() -> None:
    runner = (ROOT / "scripts" / "run_cloud_job_from_env.ps1").read_text(encoding="utf-8")
    deploy = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")
    runtime = (ROOT / "app" / "runtime" / "cloud_job.py").read_text(encoding="utf-8")

    assert "'settings-roundtrip'" in runner
    assert "Live settings round-trip requires -TestExecution." in runner
    assert "[ValidateRange(50, 50)]" in runner
    assert "[double]$SettingsRoundTripTargetSoc = 50" in runner
    assert "SETTINGS_ROUNDTRIP_TARGET_SOC=$SettingsRoundTripTargetSoc,DRY_RUN=false" in runner
    assert "solar-battery-settings-roundtrip" in deploy
    assert "--task-timeout 600 --max-retries 0" in deploy
    assert "CLOUD_JOB_SLOT=settings-roundtrip" in deploy
    assert "run_settings_roundtrip(target_soc_percent=target_soc)" in runtime


def test_forecast_job_is_a_separate_bounded_non_control_deployment() -> None:
    deploy = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")
    wrapper = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(encoding="utf-8")

    assert '"solar-forecast-daily"' in deploy
    assert '"solar-forecast-daily-0230"' in deploy
    assert '--task-timeout 600 --max-retries 0 --command python --args forecast_job_main.py' in deploy
    assert '-Schedule $nightSchedule.forecast_cron' in deploy
    assert "SkipForecastJobDeploy" in deploy
    assert "SkipForecastSchedulerDeploy" in deploy
    assert "SkipForecastJobDeploy" in wrapper
    assert "SkipForecastSchedulerDeploy" in wrapper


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
        "-SkipInlineSmokeTest",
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


def test_dashboard_cloudbuild_requires_an_explicit_image_substitution() -> None:
    config = (ROOT / "cloudbuild.dashboard.yaml").read_text(encoding="utf-8")

    assert config.count("${_DASHBOARD_IMAGE}") == 4
    assert "codrivernavi-web" not in config


def test_deploy_script_rejects_implicit_empty_backup_destinations() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert "Drive backup is enabled, but DRIVE_BACKUP_FOLDER_ID is empty" in script
    assert "Sheets export is enabled, but SHEETS_SPREADSHEET_ID is empty" in script


def test_production_export_cost_configuration_matches_inactive_contract() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert '"SOC_EXPORT_CONTRACT_STATUS=inactive"' in script
    assert '"SOC_EXPORT_VALUE_MODE=neutral"' in script
    assert '"SOC_SELL_REVENUE_YEN_PER_KWH=0"' in script


def test_production_adjust03_has_independent_time_ownership() -> None:
    from app.runtime.night_soc_time_contract import (
        CONTROL_HARD_CUTOFF,
        FINAL_STANDBY_START_CUTOFF,
        FORCED_MONITOR_CUTOFF,
    )

    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert '-SchedulerName "solar-battery-run-03" -Schedule $nightSchedule.control_cron' in script
    assert "ADJUST03_FORCE_MONITOR_CUTOFF_HHMM" not in script
    assert "ADJUST03_POST_CHARGE_HOLD_PROFILE=standby" in script
    assert "--task-timeout $nightSchedule.control_timeout_seconds --max-retries 3" in script
    assert (FORCED_MONITOR_CUTOFF.hour, FORCED_MONITOR_CUTOFF.minute) == (6, 45)
    assert (FINAL_STANDBY_START_CUTOFF.hour, FINAL_STANDBY_START_CUTOFF.minute) == (6, 50)
    assert (CONTROL_HARD_CUTOFF.hour, CONTROL_HARD_CUTOFF.minute) == (6, 55)


def test_job_deploy_uses_isolated_gcloud_python_and_absolute_build_source() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert 'platform\\bundledpython\\python.exe' in script
    assert 'lib\\gcloud.py' in script
    assert "[System.Diagnostics.ProcessStartInfo]::new()" in script
    assert "$process.WaitForExit()" in script
    assert "$gcloudExitCode = $process.ExitCode" in script
    assert "$process.StandardOutput.ReadToEndAsync()" in script
    assert "Write-Output $stdout.TrimEnd()" in script
    assert "cmd.exe /d /c gcloud.cmd" not in script
    assert "builds submit --config $runnerBuildConfig" in script
    assert "--substitutions \"_RUNNER_IMAGE=$image\"" in script


def test_production_disables_fixed_weather_upside_scenario() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert '"SOC_COST_WEATHER_UPSIDE_SCENARIO_ENABLED=false"' in script


def test_production_enables_smoothed_paired_pv_load_scenarios() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert '"SOC_COST_PAIRED_SCENARIOS_ENABLED=true"' in script


def test_high_level_wrapper_supports_resuming_individual_job_deploys() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(encoding="utf-8")

    for slot in ("23", "03", "07"):
        assert f"[switch]$SkipJob{slot}Deploy" in script
        assert f"if ($SkipJob{slot}Deploy) {{ $jobDeployArgs.SkipJob{slot}Deploy = $true }}" in script


def test_example_preserves_production_soc_and_export_safety_settings() -> None:
    values = _env_example_values()

    assert values["NIGHT_RESERVE_SOC_PERCENT"] == "0"
    assert values["SOC_EXPORT_CONTRACT_STATUS"] == "inactive"
    assert values["SOC_EXPORT_VALUE_MODE"] == "neutral"
    assert values["SOC_SELL_REVENUE_YEN_PER_KWH"] == "0"


def test_production_uses_previous_billing_period_without_heuristic_tier_penalties() -> None:
    values = _env_example_values()
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert values["SOC_MONTHLY_TARIFF_PROJECTION_ENABLED"] == "true"
    assert values["SOC_TIER1_CROSSING_PENALTY_YEN_PER_KWH"] == "0"
    assert values["SOC_TIER2_EXTRA_PENALTY_YEN_PER_KWH"] == "0"
    assert values["SOC_TIER3_EXTRA_PENALTY_YEN_PER_KWH"] == "0"
    assert '"SOC_MONTHLY_TARIFF_PROJECTION_ENABLED=true"' in script
    assert '"SOC_MONTHLY_TIER_LANDING_ENABLED=false"' in script
    assert '"SOC_TIER3_EXTRA_PENALTY_YEN_PER_KWH=0"' in script
    assert 'ADJUST03_MIN_TARGET_SOC_PERCENT=0' in script
    assert '"NIGHT_RESERVE_SOC_PERCENT=0"' in script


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


def test_drive_backup_scheduler_access_repair_is_scoped_and_verifiable() -> None:
    script = (ROOT / "scripts" / "repair_drive_backup_scheduler_access_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "Import-ProductionEnv" in script
    assert "solar-drive-backup-daily" in script
    assert "solar-drive-backup" in script
    assert "roles/run.invoker" in script
    assert "[switch]$ValidateOnly" in script
    assert "get-iam-policy" in script
    assert "add-iam-policy-binding" in script
    # 予定の呼び出し先が別のジョブなら、権限を付ける前に止める。
    assert script.index("does not target the Drive backup job") < script.index("add-iam-policy-binding")
    for other in ("solar-battery-23", "solar-battery-03", "solar-battery-07", "solar-forecast-daily"):
        assert other not in script


def test_production_deploy_skips_duplicate_legacy_capacity_subprocess() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "SkipCapacityCheck = $true" in script
    assert "SkipIamSetup = $true" in script
    assert "SkipSecretSetup = $true" in script


def test_production_deploy_auto_scope_skips_irrelevant_cloud_work() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[ValidateSet('auto', 'full', 'runner', 'forecast', 'dashboard', 'control-readonly')]" in script
    assert "function Resolve-DeploymentScope" in script
    assert "Get-LastCompletedDeploymentCommit" in script
    assert "No deployable runner or dashboard source changed" in script
    assert "$SkipDashboardBuild = $true" in script
    assert "$SkipJobBuild = $true" in script
    assert "$SkipKpNetImport = $true" in script
    assert "$SkipDriveBackup = $true" in script


def test_production_deploy_splats_named_job_arguments() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "$jobDeployArgs = @{" in script
    assert "DataBackend = Get-RequiredProductionEnv 'DATA_BACKEND'" in script
    assert "@jobDeployArgs" in script


def test_production_deploy_has_fast_verified_smoke_path_and_safe_stage_details() -> None:
    script = (ROOT / "scripts" / "deploy_production_from_env.ps1").read_text(
        encoding="utf-8"
    )

    assert "[switch]$SkipInlineSmokeTest" in script
    assert "if (-not $SkipInlineSmokeTest) { $jobDeployArgs.RunSmokeTest = $true }" in script
    assert "error_detail = $null" in script
    assert "Get-SafeErrorDetail" in script
    assert "Where-Object { $_ -notmatch '(?i)password|secret|token|authorization|credential' }" in script
    assert "--ignore-file $dashboardIgnoreFile" in script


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


def test_runner_build_uses_explicit_cache_and_narrow_context() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")
    build = (ROOT / "cloudbuild.runner.yaml").read_text(encoding="utf-8")
    ignore = (ROOT / ".gcloudignore-runner").read_text(encoding="utf-8")

    assert "cloudbuild.runner.yaml" in script
    assert ".gcloudignore-runner" in script
    assert "--ignore-file $runnerIgnoreFile" in script
    assert "--cache-from" in build
    assert "allowFailure: true" in build
    assert "tests/" in ignore
    assert "artifacts/" in ignore


def test_gcloud_failures_capture_redacted_stderr_without_credentials() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert "$startInfo.RedirectStandardError = $true" in script
    assert "$stderrTask = $process.StandardError.ReadToEndAsync()" in script
    assert "$stderr = $stderrTask.GetAwaiter().GetResult()" in script
    assert "gcloud failed (exit code $gcloudExitCode)" in script
    assert "password|secret|token|authorization|credential" in script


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
    assert "if ($state.stages.jobs.status -eq 'success')" in script
    assert "status = 'running'" in script
    assert "error_code = 'command_failed'" in script
    assert "StatePath must remain under artifacts/deployment_state" in script


def test_smoke_requires_explicit_cloud_run_execution_conditions() -> None:
    script = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert "Assert-LatestSmokeExecution" in script
    assert "$status = $latest.status" in script
    assert "$conditions = @($status.conditions)" in script
    assert "$status.PSObject.Properties.Name -contains 'failedCount'" in script
    assert "[int]$status.failedCount" in script
    assert "$failedCount = if" in script
    assert "conditions were missing from gcloud output" in script
    for condition in ("Completed", "ResourcesAvailable", "Started", "ContainerReady"):
        assert f"'{condition}'" in script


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
        check=False,
    )

    assert completed.returncode != 0
    assert "missing or empty" in completed.stderr


def test_scheduled_and_manual_backups_have_explicit_memory_for_plan_generations() -> None:
    deploy = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")
    backup = (ROOT / "scripts" / "run_drive_backup_cloud_from_env.ps1").read_text(encoding="utf-8")
    drive_deploy = next(line for line in deploy.splitlines() if "run jobs deploy $DriveBackupJobName" in line)
    assert "--memory 2Gi" in drive_deploy
    assert "$backupMemory = '2Gi'" in backup
    assert "'--memory', $backupMemory" in backup
    assert "if ($UpdateScheduledJobMemory)" in backup
    assert "--memory $backupMemory" in backup


def _resolve_layout(layout: str, arguments: str = "") -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    helper = ROOT / "scripts" / "production_env.ps1"
    return subprocess.run(
        [pwsh, "-NoProfile", "-Command", f". '{helper}'; Resolve-ProductionRuntimeLayout {arguments}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        env={**os.environ, "SOLAR_RUNTIME_LAYOUT": layout},
    )


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
@pytest.mark.parametrize(
    ("layout", "arguments", "expected"),
    (
        ("separated", "", "separated"),
        ("", "-SeparatedRuntime", "separated"),
        ("legacy", "-SeparatedRuntime", "separated"),
        ("legacy", "-AllowLegacyLayout", "legacy"),
    ),
)
def test_runtime_layout_resolves_only_explicit_choices(layout: str, arguments: str, expected: str) -> None:
    result = _resolve_layout(layout, arguments)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
@pytest.mark.parametrize(
    ("layout", "arguments"),
    (("", ""), ("", "-AllowLegacyLayout"), ("legacy", ""), ("typo", "-AllowLegacyLayout")),
)
def test_runtime_layout_refuses_implicit_or_unapproved_legacy(layout: str, arguments: str) -> None:
    result = _resolve_layout(layout, arguments)

    assert result.returncode != 0
    assert "SOLAR_RUNTIME_LAYOUT" in result.stderr or "legacy" in result.stderr


def test_every_legacy_capable_entry_requires_the_explicit_layout_resolution() -> None:
    scripts = ROOT / "scripts"
    wrapper = (scripts / "deploy_production_from_env.ps1").read_text(encoding="utf-8")

    # -ValidateOnlyより前に解決して表示するので、検証でも構成が分かる。
    assert wrapper.index("Resolve-ProductionRuntimeLayout") < wrapper.index("if ($ValidateOnly)")
    assert wrapper.index('Write-Host "Runtime layout:') < wrapper.index("if ($ValidateOnly)")
    for name in ("run_drive_backup_cloud_from_env.ps1", "deploy_control_jobs_image_only.ps1"):
        assert "Resolve-ProductionRuntimeLayout" in (scripts / name).read_text(encoding="utf-8")
    assert "if (-not $AllowLegacyLayout)" in (scripts / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8-sig")
    for path in scripts.glob("*.ps1"):
        assert "'SOLAR_RUNTIME_LAYOUT' 'legacy'" not in path.read_text(encoding="utf-8-sig"), path.name
    assert _env_example_values()["SOLAR_RUNTIME_LAYOUT"] == "separated"


def _job_manifest() -> dict:
    return json.loads((ROOT / "scripts" / "separated_job_manifest.json").read_text(encoding="utf-8"))


def test_job_manifest_is_well_formed_and_keeps_protected_values() -> None:
    from app.runtime.night_soc_time_contract import deployment_schedule

    manifest = _job_manifest()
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
    # 02:00の充電Jobの再試行3回は保護値。
    assert jobs["solar-battery-03"]["max_retries"] == 3
    assert "max_retries" in jobs["solar-battery-03"]["protected_values"]
    night = deployment_schedule()
    assert jobs["solar-battery-03"]["task_timeout_seconds"] == night["control_timeout_seconds"]
    assert schedulers["solar-battery-run-03"]["schedule"] == night["control_cron"]
    assert schedulers["solar-forecast-daily-0230"]["schedule"] == night["forecast_cron"]
    # 識別子は.envに置き、追跡するmanifestへは書かない。
    text = json.dumps(manifest)
    for forbidden in ("gs://", "pkg.dev", "iam.gserviceaccount.com", "projects/"):
        assert forbidden not in text


def _manifest_snapshot() -> dict:
    manifest = _job_manifest()
    jobs = []
    for job in manifest["jobs"]:
        container = {
            "image": f"example/repo/runner-{job['image_role']}@sha256:{'a' * 64}",
            "command": job["command"],
            "args": job["args"],
            "resources": {"limits": {"memory": job["memory"], "cpu": job["cpu"]}},
        }
        task = {"containers": [container], "timeoutSeconds": str(job["task_timeout_seconds"]),
                "maxRetries": job["max_retries"]}
        jobs.append({"metadata": {"name": job["name"]},
                     "spec": {"template": {"spec": {"taskCount": job["task_count"],
                                                    "template": {"spec": task}}}}})
    schedulers = []
    for item in manifest["schedulers"]:
        retry = item["retry"]
        target = {"uri": f"https://example.invalid/jobs/{item['target_job']}:run", "httpMethod": item["http_method"]}
        if item["has_body"]:
            target["body"] = "e30="
        schedulers.append({
            "name": f"parent/jobs/{item['name']}", "schedule": item["schedule"], "timeZone": item["time_zone"],
            "state": item["state"], "attemptDeadline": item["attempt_deadline"], "httpTarget": target,
            "retryConfig": {"maxRetryDuration": retry["max_retry_duration"], "minBackoffDuration": retry["min_backoff"],
                            "maxBackoffDuration": retry["max_backoff"], "maxDoublings": retry["max_doublings"]},
        })
    return {"jobs": jobs, "schedulers": schedulers}


def _check_manifest(tmp_path: Path, snapshot: dict) -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return subprocess.run(
        [pwsh, "-NoProfile", "-File", str(ROOT / "scripts" / "check_job_manifest_from_env.ps1"),
         "-SnapshotPath", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
def test_job_manifest_check_reports_only_differences(tmp_path: Path) -> None:
    snapshot = _manifest_snapshot()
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


def test_job_manifest_check_is_read_only() -> None:
    script = (ROOT / "scripts" / "check_job_manifest_from_env.ps1").read_text(encoding="utf-8")

    for mutation in ("'update'", "'deploy'", "'create'", "'delete'", "'execute'", "'replace'"):
        assert mutation not in script


@pytest.mark.parametrize(
    ("ignore_name", "dockerfiles"),
    (
        (".gcloudignore-separated", ("Dockerfile.planner", "Dockerfile.control", "Dockerfile.web")),
        (".gcloudignore-runner", ("Dockerfile",)),
        (".gcloudignore-dashboard", ("Dockerfile.dashboard",)),
        (".dockerignore", ("Dockerfile", "Dockerfile.planner", "Dockerfile.control", "Dockerfile.web")),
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
