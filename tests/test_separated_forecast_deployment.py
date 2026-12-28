from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from pwsh_support import MEMOIZE_PYTHON_PS, PWSH_HANG_GUARD_SECONDS

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")

ENV_STUB = r"""
function Import-ProductionEnv {}
function Resolve-ProductionRuntimeLayout { 'separated' }
function Get-RequiredProductionEnv($Name) {
    switch ($Name) {
        GCP_REGION { 'test-region' }
        GCP_SCHEDULER_REGION { 'test-region' }
        GCP_RUNNER_REPOSITORY { 'runner' }
        GCP_RUNNER_IMAGE_NAME { 'solar' }
        GCP_DASHBOARD_SERVICE { 'web' }
        FIRESTORE_DATABASE_ID { '(default)' }
        NIGHT_PLAN_ARCHIVE_GCS_PREFIX { 'gs://test-bucket/archive' }
        default { 'test-project' }
    }
}
"""
CLOUD_STUB = r"""
Add-Content -LiteralPath $env:TEST_CALLS -Value (ConvertTo-Json -InputObject @($args) -Compress)
$global:LASTEXITCODE = 0
if ($args[0] -eq 'builds') {
    if ($env:TEST_FAILURE -eq 'build') { $global:LASTEXITCODE = 1 }
    return
}
if ($args[0] -eq 'artifacts') {
    if ($env:TEST_FAILURE -eq 'digest') { 'invalid' } else { 'sha256:' + ('b' * 64) }
    return
}
if ($args[0] -eq 'scheduler') {
    @(@{ name='test-scheduler'; schedule='0 3 * * *'; timeZone='Asia/Tokyo' }) | ConvertTo-Json -AsArray
    return
}
if ($args[1] -eq 'services') { @{ spec=@{ unchanged=$true } } | ConvertTo-Json -Depth 5; return }
if ($args[2] -eq 'executions') {
    $active = if ($args[5] -eq 'solar-drive-backup') { 'backup_active' } else { 'active' }
    if ($env:TEST_FAILURE -eq $active) { '[{"status":{}}]' } else { '[]' }
    return
}
if ($args[2] -eq 'update') {
    if ($args[3] -eq 'solar-drive-backup') {
        if ($env:TEST_FAILURE -eq 'backup_update') { 'private cloud text'; $global:LASTEXITCODE = 1; return }
        Set-Content -LiteralPath "$env:TEST_UPDATED.backup" -Value 'updated'
        return
    }
    if ($env:TEST_FAILURE -eq 'update') { $global:LASTEXITCODE = 1; return }
    Set-Content -LiteralPath $env:TEST_UPDATED -Value 'updated'
    return
}
$changed = Test-Path -LiteralPath $env:TEST_UPDATED
$image = 'old-image@sha256:' + ('c' * 64)
$revision = 'old-revision'
$digest = 'sha256:' + ('c' * 64)
if ($args[3] -eq 'solar-forecast-daily' -and $changed) {
    $image = 'test-region-docker.pkg.dev/test-project/runner/solar-planner@sha256:' + ('b' * 64)
    $revision = 'a' * 40
    $digest = 'sha256:' + ('b' * 64)
}
if ($args[3] -eq 'solar-drive-backup' -and (Test-Path -LiteralPath "$env:TEST_UPDATED.backup")) {
    $image = 'test-region-docker.pkg.dev/test-project/runner/solar-planner@sha256:' + ('b' * 64)
}
$entries = @(@{ name='PLAN_SOURCE_REVISION'; value=$revision }, @{ name='PLAN_IMAGE_DIGEST'; value=$digest }, @{ name='KEEP'; value='yes' })
if ($env:TEST_FAILURE -eq 'unexpected' -and $changed) { $entries[2].value = 'no' }
$ready = if ($env:TEST_FAILURE -eq 'ready' -and $changed) { 'False' } else { 'True' }
$timeout = if ($args[3] -eq 'solar-forecast-daily' -and $changed -and $env:TEST_FAILURE -ne 'timeout') { '900' } else { '600' }
$labels=@{'client.knative.dev/nonce'=[Guid]::NewGuid().ToString();managed='keep'}
if ($env:TEST_FAILURE -eq 'label' -and $changed) { $labels.managed='changed' }
@{ metadata=@{generation=1}; status=@{conditions=@(@{type='Ready';status=$ready})}; spec=@{ template=@{metadata=@{labels=$labels}; spec=@{ template=@{ spec=@{ timeoutSeconds=$timeout; containers=@(@{
    image=$image; command=@('python'); args=@('planner_job_main.py'); env=$entries
}) } } } } } } | ConvertTo-Json -Depth 15
"""
PROOF_STUB = r"""
param($ImmutablePlannerImage,$FixturePath,$ReceiptPath)
if ($env:TEST_FAILURE -eq 'proof') { throw 'test SDK proof failure' }
$fixture = Get-Content -LiteralPath $FixturePath -Raw | ConvertFrom-Json
@{ status='PASS'; image_digest=($ImmutablePlannerImage -split '@')[-1]; fixture_sha256=$fixture.fixture_sha256 } |
    ConvertTo-Json | Set-Content -LiteralPath $ReceiptPath
$global:LASTEXITCODE = 0
"""


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("deploy_separated_forecast_from_env.ps1", "repin_drive_backup_image_from_env.ps1"):
        shutil.copy(ROOT / "scripts" / name, scripts)
    (scripts / "production_env.ps1").write_text(ENV_STUB, encoding="utf-8")
    (scripts / "gcloud.ps1").write_text(CLOUD_STUB, encoding="utf-8")
    (scripts / "run_server_adapter_proof_from_env.ps1").write_text(PROOF_STUB, encoding="utf-8")
    state_root = tmp_path / "artifacts/deployment_state"
    state_root.mkdir(parents=True)
    preflight = {"repository_commit": "a" * 40, "status": "passed",
                 "checks": [{"name": name, "status": "success"} for name in
                            ["working_tree_clean", "git_diff_check", "env_is_ignored_and_unstaged", "local_backup",
                             "security_check", "production_validate_only", "pre_release_integration"]]}
    (state_root / "preflight-test.json").write_text(json.dumps(preflight), encoding="utf-8")
    fixture = {"source_commit": "a" * 40, "backend": "firestore", "project_id": "test-project",
               "database_id": "(default)", "bucket": "test-bucket"}
    fixture["fixture_sha256"] = hashlib.sha256(json.dumps(fixture, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    runner = tmp_path / "run.ps1"
    runner.write_text(r"""
$ErrorActionPreference = 'Stop'
""" + MEMOIZE_PYTHON_PS + r"""
function global:git {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'rev-parse') { 'a' * 40 }
}
& (Join-Path $PSScriptRoot 'scripts/deploy_separated_forecast_from_env.ps1') -StatePath (Join-Path $PSScriptRoot 'artifacts/deployment_state/release.json') -AdapterProofFixturePath (Join-Path $PSScriptRoot 'fixture.json') -Resume:([bool]::Parse($env:TEST_RESUME))
""", encoding="utf-8")
    return runner, state_root / "release.json"


def _run(tmp_path: Path, runner: Path, failure: str = "", resume: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run([PWSH or "pwsh", "-NoProfile", "-File", str(runner)],
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=PWSH_HANG_GUARD_SECONDS,
        env={**os.environ, "TEST_FAILURE": failure, "TEST_RESUME": str(resume),
             "TEST_CALLS": str(tmp_path / "calls.jsonl"), "TEST_UPDATED": str(tmp_path / "updated.txt")})


@pytest.mark.parametrize("failure", ["", "build", "digest", "proof", "active", "update", "unexpected", "ready", "label", "timeout"])
def test_forecast_release_is_pinned_and_never_updates_control(tmp_path: Path, failure: str) -> None:
    runner, state_path = _setup(tmp_path)
    result = _run(tmp_path, runner, failure)
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8-sig").splitlines()]
    assert state["stages"]["settings_roundtrip"]["status"] == "skipped_not_applicable"
    all_updates = [call for call in calls if call[:3] == ["run", "jobs", "update"]]
    updates = [call for call in all_updates if call[3] == "solar-forecast-daily"]
    # バックアップ用Jobは、予測の検証が成功した後にだけ変える。
    assert [call[3] for call in all_updates if call not in updates] == ([] if failure else ["solar-drive-backup"])
    assert state["stages"]["backup_image"]["status"] == ("not_started" if failure else "success")
    assert not any(call[:3] == ["run", "jobs", "execute"] for call in calls)
    assert len([call for call in calls if call[0] == "builds"]) == 1
    assert "cloudbuild.planner.yaml" in next(call for call in calls if call[0] == "builds")
    assert len(updates) == (0 if failure in {"build", "digest", "proof", "active"} else 1)
    if failure:
        assert result.returncode != 0
        assert state["status"] == "failed"
    else:
        assert result.returncode == 0, result.stderr
        assert state["status"] == "complete"
        update = updates[0]
        assert update[update.index("--image") + 1].endswith("@sha256:" + "b" * 64)
        assert update[update.index("--task-timeout") + 1] == "900"
        assert "--command" not in update and "--args" not in update


def _calls(tmp_path: Path) -> list[list[str]]:
    return [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8-sig").splitlines()]


@pytest.mark.parametrize(("failure", "reason"), [
    ("backup_active", "running or unfinished execution"), ("backup_update", "image update failed"),
])
def test_backup_image_follows_the_forecast_release_or_is_deferred(tmp_path: Path, failure: str, reason: str) -> None:
    runner, state_path = _setup(tmp_path)
    result = _run(tmp_path, runner, failure)
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))

    # 付け替えられなくても、予測の反映は成功のまま。
    assert result.returncode == 0, result.stderr
    assert state["status"] == "complete" and state["stages"]["verification"]["status"] == "success"
    assert state["stages"]["backup_image"]["status"] == "deferred"
    assert reason in state["stages"]["backup_image"]["reason"]
    assert "repin_drive_backup_image_from_env.ps1 -Apply" in result.stdout + result.stderr
    assert "private cloud text" not in result.stdout + result.stderr

    before = len(_calls(tmp_path))
    resumed = _run(tmp_path, runner, resume=True)
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    assert resumed.returncode == 0, resumed.stderr
    assert state["status"] == "complete" and state["stages"]["backup_image"] == {"status": "success"}
    # 再開で動くのは付け替えだけ。build・証明・予測Jobの更新は繰り返さない。
    repeated = _calls(tmp_path)[before:]
    assert [call[3] for call in repeated if call[:3] == ["run", "jobs", "update"]] == ["solar-drive-backup"]
    assert all(call[:2] == ["run", "jobs"] for call in repeated)
    assert {call[3] for call in repeated if call[2] == "describe"} == {"solar-forecast-daily", "solar-drive-backup"}

    # 成功した後の再開は、クラウドへ何も問い合わせない。
    before = len(_calls(tmp_path))
    assert _run(tmp_path, runner, resume=True).returncode == 0
    assert len(_calls(tmp_path)) == before


@pytest.mark.parametrize(("failure", "stage"), [("proof", "adapter_proof"), ("digest", "image_pin")])
def test_post_build_failure_resume_reuses_successful_image_build(tmp_path: Path, failure: str, stage: str) -> None:
    runner, state_path = _setup(tmp_path)
    assert _run(tmp_path, runner, failure).returncode != 0
    failed = json.loads(state_path.read_text(encoding="utf-8-sig"))
    assert failed["stages"]["build"]["status"] == "success"
    assert failed["stages"][stage]["status"] == "failed"
    resumed = _run(tmp_path, runner, resume=True)
    assert resumed.returncode == 0, resumed.stderr
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8-sig").splitlines()]
    assert len([call for call in calls if call[0] == "builds"]) == 1


def test_skipped_mandatory_preflight_blocks_all_cloud_calls(tmp_path: Path) -> None:
    runner, _ = _setup(tmp_path)
    path = tmp_path / "artifacts/deployment_state/preflight-test.json"
    preflight = json.loads(path.read_text(encoding="utf-8"))
    preflight["checks"][0]["status"] = "skipped_manual"
    path.write_text(json.dumps(preflight), encoding="utf-8")
    result = _run(tmp_path, runner)
    assert result.returncode != 0
    assert not (tmp_path / "calls.jsonl").exists()
