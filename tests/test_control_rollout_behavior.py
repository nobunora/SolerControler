"""充電制御の3つのJobの更新を、偽のgcloudと偽の実機試験で実際に動かして確かめる。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from pwsh_support import PWSH_HANG_GUARD_SECONDS

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")

COMMIT = "a" * 40
JOBS = ["solar-battery-23", "solar-battery-03", "solar-battery-07"]
NEW = "test-region-docker.pkg.dev/test/runner/solar-control@sha256:" + "b" * 64
OLD = "old-control@sha256:" + "c" * 64

ENV = r"""
function Import-ProductionEnv {}
function Assert-ProductionEnv($Names) {}
function Resolve-ProductionRuntimeLayout { 'separated' }
function Get-RequiredProductionEnv($Name) {
    switch ($Name) { GCP_REGION { 'test-region' } GCP_RUNNER_REPOSITORY { 'runner' } GCP_RUNNER_IMAGE_NAME { 'solar' } default { 'test' } }
}
"""
# Jobごとの現在のimageとentrypointをファイルに持ち、更新を反映する。
GCLOUD = r"""
$root = Split-Path $PSScriptRoot
Add-Content -LiteralPath (Join-Path $root 'calls.jsonl') -Value (ConvertTo-Json -InputObject @($args) -Compress)
$global:LASTEXITCODE = 0
if ($args[0] -eq 'artifacts') { if ($args[1] -eq 'docker') { 'sha256:' + ('b' * 64) }; return }
$store = Join-Path $root "$($args[3]).json"
$job = if (Test-Path $store) { Get-Content -Raw $store | ConvertFrom-Json -AsHashtable } else {
    @{ image = 'old-control@sha256:' + ('c' * 64); command = @('old-python'); args = @('old_main.py') } }
if ($args[2] -eq 'update') {
    $image = $args[[Array]::IndexOf($args, '--image') + 1]
    if ($env:TEST_FAILURE -eq 'update' -and $args[3] -eq 'solar-battery-03' -and $image -like '*solar-control@*') { $global:LASTEXITCODE = 1; return }
    $job.image = $image
    foreach ($key in 'command', 'args') {
        $at = [Array]::IndexOf($args, "--$key")
        $inline = @($args | Where-Object { "$_".StartsWith("--$key=") })
        $job[$key] = @(if ($at -ge 0) { $args[$at + 1] } else { $inline[0].Substring($key.Length + 3) })
    }
    $job | ConvertTo-Json | Set-Content $store
    return
}
$shown = $job.Clone()
if ($env:TEST_FAILURE -eq 'readback' -and $args[3] -eq 'solar-battery-07' -and $job.image -like '*solar-control@*') { $shown.args = @('wrong.py') }
@{ spec = @{ template = @{ spec = @{ template = @{ spec = @{ containers = @($shown) } } } } } } | ConvertTo-Json -Depth 12
"""
PROBE = r"""
param($ExpectedCommit, $ImmutableImage, $ProbeJobName, $Job23Name, $Job03Name, $Job07Name, [switch]$SeparatedRuntime, [switch]$AllowOutOfWindowLiveProbe)
Add-Content -LiteralPath (Join-Path (Split-Path $PSScriptRoot) 'calls.jsonl') -Value (ConvertTo-Json -InputObject @('PROBE', $ExpectedCommit, $ImmutableImage) -Compress)
if ($env:TEST_FAILURE -eq 'probe') { throw 'device restore was not verified' }
$global:LASTEXITCODE = 0
"""


def rollout(tmp_path: Path, *, failure: str = "", head: str = COMMIT, dirty: bool = False, skip_build: bool = True):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts/deploy_control_jobs_image_only.ps1", scripts)
    for name, text in (("production_env.ps1", ENV), ("gcloud.ps1", GCLOUD), ("run_control_postdeploy_live_probe.ps1", PROBE)):
        (scripts / name).write_text(text, encoding="utf-8")
    # 時間帯の判定は実時計を使うため、テストを動かす時刻に左右されない明示の指定を付ける。
    command = f"""
function global:git {{ $global:LASTEXITCODE = 0; if ($args[0] -eq 'rev-parse') {{ '{head}' }} elseif ('{dirty}' -eq 'True') {{ ' M changed' }} }}
& ./scripts/deploy_control_jobs_image_only.ps1 -ExpectedCommit {COMMIT} -SkipBuild:${skip_build} -SeparatedRuntime -AllowOutOfWindowLiveProbe
"""
    result = subprocess.run([PWSH or "pwsh", "-NoProfile", "-Command", command], cwd=tmp_path, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
                            timeout=PWSH_HANG_GUARD_SECONDS, env={**os.environ, "TEST_FAILURE": failure})
    path = tmp_path / "calls.jsonl"
    calls = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()] if path.exists() else []
    return result, calls


def updates(calls):
    return [(call[3], call[call.index("--image") + 1]) for call in calls if call[:3] == ["run", "jobs", "update"]]


def deployed(tmp_path: Path) -> dict[str, tuple]:
    rows = {}
    for job in JOBS:
        path = tmp_path / f"{job}.json"
        value = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {
            "image": OLD, "command": ["old-python"], "args": ["old_main.py"]}
        rows[job] = (value["image"], value["command"], value["args"])
    return rows


UNCHANGED = {job: (OLD, ["old-python"], ["old_main.py"]) for job in JOBS}


def test_rollout_updates_only_the_three_control_jobs_after_the_live_probe(tmp_path: Path) -> None:
    result, calls = rollout(tmp_path)
    assert result.returncode == 0, result.stderr
    assert ["PROBE", COMMIT, NEW] in calls
    first_update = next(index for index, call in enumerate(calls) if call[:3] == ["run", "jobs", "update"])
    assert calls.index(["PROBE", COMMIT, NEW]) < first_update
    assert updates(calls) == [(job, NEW) for job in JOBS]
    assert deployed(tmp_path) == {job: (NEW, ["python"], ["control_job_main.py"]) for job in JOBS}
    # 同じJobの設定を何度も読まない。前後1回ずつで足りる。
    assert sum(call[:3] == ["run", "jobs", "describe"] for call in calls) == 2 * len(JOBS)


def test_failed_live_probe_leaves_every_production_job_unchanged(tmp_path: Path) -> None:
    result, calls = rollout(tmp_path, failure="probe")
    assert result.returncode != 0 and "NOT changed" in result.stderr
    assert not updates(calls) and deployed(tmp_path) == UNCHANGED


@pytest.mark.parametrize("failure", ["update", "readback"])
def test_partial_or_unverified_update_restores_the_previous_images_and_entrypoints(tmp_path: Path, failure: str) -> None:
    result, _ = rollout(tmp_path, failure=failure)
    assert result.returncode != 0 and "rolled back" in result.stderr
    assert deployed(tmp_path) == UNCHANGED


@pytest.mark.parametrize("options", [{"head": "d" * 40}, {"dirty": True}, {"skip_build": False}])
def test_wrong_commit_dirty_tree_or_separate_build_is_refused_before_the_device(tmp_path: Path, options: dict) -> None:
    result, calls = rollout(tmp_path, **options)
    assert result.returncode != 0
    assert not updates(calls) and not any(call[0] == "PROBE" for call in calls)
