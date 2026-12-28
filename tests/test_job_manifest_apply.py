"""apply_job_manifest_from_env.ps1: 差分だけの反映・保護値・読み戻し・記録を、偽のgcloudで検証する。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from job_manifest_fixture import ENV, IDENTIFIERS, find_job, find_scheduler, job_manifest, manifest_snapshot, task_spec


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")

# 変更系の呼出しを記録し、最初の変更後のlistはafter.jsonを返す。
FAKE_GCLOUD = r"""
$root = Split-Path $PSScriptRoot
$line = @($args) -join ' '
$flagsIndex = [Array]::IndexOf([string[]]$args, '--flags-file')
$flags = if ($flagsIndex -ge 0) { Get-Content -Raw -LiteralPath $args[$flagsIndex + 1] | ConvertFrom-Json } else { $null }
Add-Content -LiteralPath (Join-Path $root 'calls.jsonl') -Value (@{ line = $line; flags = $flags } | ConvertTo-Json -Depth 8 -Compress)
$global:LASTEXITCODE = 0
if ($args[2] -in @('update', 'create', 'resume', 'pause')) {
    if ($env:TEST_FAIL -eq 'mutation') { 'secret failure for test-project'; $global:LASTEXITCODE = 1; return }
    Set-Content -LiteralPath (Join-Path $root 'mutated') -Value '1'
} elseif ($line -like '*get-iam-policy*') {
    '{"bindings":[{"role":"roles/run.invoker","members":["serviceAccount:private-scheduler@example.invalid"]}]}'
} elseif ($line -like '*executions list*') {
    if ($env:TEST_FAIL -eq 'active') { '[{"status":{}}]' } else { '[{"status":{"completionTime":"2026-01-01T00:00:00Z"}}]' }
} elseif ($args[2] -eq 'list') {
    $name = if (Test-Path (Join-Path $root 'mutated')) { 'after.json' } else { 'before.json' }
    $key = if ($args[0] -eq 'run') { 'jobs' } else { 'schedulers' }
    ConvertTo-Json -InputObject @((Get-Content -Raw (Join-Path $root $name) | ConvertFrom-Json).$key) -Depth 30
}
"""


def _repo(tmp_path: Path, before: dict, after: dict | None = None, *, minutes: int = 600, manifest: dict | None = None) -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("apply_job_manifest_from_env.ps1", "job_manifest.ps1", "production_env.ps1", "separated_job_manifest.json"):
        shutil.copy(ROOT / "scripts" / name, scripts)
    if manifest is not None:
        (scripts / "separated_job_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with (scripts / "job_manifest.ps1").open("a", encoding="utf-8") as handle:
        handle.write(f"\nfunction Get-JstMinutes {{ return {minutes} }}\n")
    (scripts / "gcloud.ps1").write_text(FAKE_GCLOUD, encoding="utf-8")
    (tmp_path / ".env").write_text("".join(f"{key}={value}\n" for key, value in ENV.items()), encoding="utf-8")
    (tmp_path / "before.json").write_text(json.dumps(before), encoding="utf-8")
    (tmp_path / "after.json").write_text(json.dumps(after or manifest_snapshot()), encoding="utf-8")
    return tmp_path


def _run(repo: Path, options: str, *, fail: str = "", dirty: bool = False) -> subprocess.CompletedProcess[str]:
    from app.runtime.night_soc_time_contract import deployment_schedule

    command = f"""
function git {{
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'rev-parse') {{ return ('a' * 40) }}
    if ($args[0] -eq 'status' -and '{dirty}' -eq 'True') {{ return ' M changed' }}
}}
function python {{ $global:LASTEXITCODE = 0; '{json.dumps(deployment_schedule())}' }}
& ./scripts/apply_job_manifest_from_env.ps1 {options}
"""
    return subprocess.run([PWSH or "pwsh", "-NoProfile", "-Command", command], cwd=repo, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
                          env={**os.environ, "TEST_FAIL": fail})


def _plan_sha(repo: Path) -> str:
    planned = _run(repo, "-ValidateOnly")
    assert planned.returncode == 0, planned.stdout + planned.stderr
    match = re.search(r"Plan SHA-256: ([0-9a-f]{64})", planned.stdout)
    assert match
    return match[1]


def _calls(repo: Path) -> list[dict]:
    path = repo / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()] if path.exists() else []


def _mutations(repo: Path) -> list[dict]:
    return [call for call in _calls(repo) if re.search(r"^(run|scheduler) jobs (update|create|resume|pause|delete|execute|replace|add-iam)", call["line"])]


def _state(repo: Path) -> dict:
    paths = list((repo / "artifacts/deployment_state").glob("*.json"))
    assert len(paths) == 1
    return json.loads(paths[0].read_text(encoding="utf-8-sig"))


def _assert_no_identifiers(text: str) -> None:
    for identifier in IDENTIFIERS:
        assert identifier not in text


def test_validate_only_lists_the_differences_and_changes_nothing(tmp_path: Path) -> None:
    before = manifest_snapshot()
    task_spec(before, "solar-forecast-daily")["timeoutSeconds"] = "600"
    find_scheduler(before, "solar-battery-run-07")["schedule"] = "30 7 * * *"
    repo = _repo(tmp_path, before)

    result = _run(repo, "-ValidateOnly")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PLAN update job solar-forecast-daily task_timeout_seconds expected=900 actual=600" in result.stdout
    assert "PLAN update scheduler solar-battery-run-07 schedule expected=0 7 * * * actual=30 7 * * *" in result.stdout
    assert "Resources to change: 2" in result.stdout
    assert not _mutations(repo)
    assert not (repo / "artifacts").exists()
    _assert_no_identifiers(result.stdout + result.stderr)


def test_apply_changes_only_the_listed_fields_and_records_the_read_back(tmp_path: Path) -> None:
    before = manifest_snapshot()
    task_spec(before, "solar-battery-03")["maxRetries"] = 0
    container = task_spec(before, "solar-drive-backup")["containers"][0]
    container["resources"]["limits"]["memory"] = "512Mi"
    next(item for item in container["env"] if item["name"] == "DRIVE_BACKUP_FOLDER_ID")["value"] = "private-old"
    find_scheduler(before, "solar-drive-backup-daily")["state"] = "PAUSED"
    repo = _repo(tmp_path, before)

    result = _run(repo, f"-ReviewedPlanSha256 {_plan_sha(repo)}")

    assert result.returncode == 0, result.stdout + result.stderr
    changes = _mutations(repo)
    assert [call["line"].split(" --")[0] for call in changes] == [
        "run jobs update solar-battery-03", "run jobs update solar-drive-backup", "scheduler jobs resume solar-drive-backup-daily"]
    assert changes[0]["flags"] == {"--max-retries": 3}
    assert changes[1]["flags"] == {"--memory": "1Gi", "--update-env-vars": {"DRIVE_BACKUP_FOLDER_ID": "private-folder"}}
    state = _state(repo)
    assert state["status"] == "success" and state["remaining"] == []
    assert {item["status"] for item in state["resources"]} == {"verified"}
    _assert_no_identifiers(json.dumps(state) + result.stdout + result.stderr)
    assert not list(repo.rglob("*.flags.private.json"))


def test_missing_job_is_created_with_the_deployed_digest_and_scheduler_access(tmp_path: Path) -> None:
    before = manifest_snapshot()
    before["jobs"].remove(find_job(before, "solar-battery-07"))
    before["schedulers"].remove(find_scheduler(before, "solar-battery-run-07"))
    repo = _repo(tmp_path, before)

    result = _run(repo, f"-ReviewedPlanSha256 {_plan_sha(repo)}")

    assert result.returncode == 0, result.stdout + result.stderr
    job, grant, scheduler = _mutations(repo)
    assert job["line"].startswith("run jobs create solar-battery-07 ")
    assert job["flags"]["--image"].endswith("runner-control@sha256:" + "a" * 64)
    assert job["flags"]["--service-account"] == ENV["GCP_RUN_SERVICE_ACCOUNT"]
    assert (job["flags"]["--task-timeout"], job["flags"]["--max-retries"], job["flags"]["--memory"]) == ("1800s", 1, "512Mi")
    environment = job["flags"]["--set-env-vars"]
    assert environment["CLOUD_JOB_SLOT"] == "07" and environment["DATA_BACKEND"] == "firestore"
    assert environment["DASHBOARD_SNAPSHOT_GCS_PREFIX"] == "gs://private-bucket/plans/dashboard_snapshots"
    assert job["flags"]["--set-secrets"]["KP_MONITOR_PASSWORD"] == "password-secret:latest"
    assert not any("PASSWORD" in key for key in environment)
    assert "roles/run.invoker" in grant["line"] and "add-iam-policy-binding solar-battery-07" in grant["line"]
    assert scheduler["line"].startswith("scheduler jobs create http solar-battery-run-07 ")
    assert scheduler["flags"]["--schedule"] == "0 7 * * *" and scheduler["flags"]["--time-zone"] == "Asia/Tokyo"


def test_unsafe_differences_are_reported_as_manual_and_left_alone(tmp_path: Path) -> None:
    before = manifest_snapshot()
    task_spec(before, "solar-battery-23")["containers"][0]["image"] = "example/repo/runner@sha256:" + "b" * 64
    task_spec(before, "solar-battery-23")["timeoutSeconds"] = "60"
    before["jobs"].remove(find_job(before, "solar-actual-import"))
    before["schedulers"].remove(find_scheduler(before, "solar-charge-deadline"))
    before["jobs"].append(json.loads(json.dumps(find_job(before, "solar-battery-07")).replace("solar-battery-07", "unknown-job")))
    task_spec(before, "solar-battery-07")["containers"][0]["env"].append({"name": "LEFTOVER", "value": "private-leftover"})
    repo = _repo(tmp_path, before, before)

    result = _run(repo, "-ValidateOnly")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PLAN" not in result.stdout
    assert "image role differs; release it with deploy_production_from_env.ps1 first" in result.stdout
    assert "create it with configure_dashboard_actual_import.ps1" in result.stdout
    assert "create it with configure_charge_resume_from_env.ps1" in result.stdout
    assert "job unknown-job exists in production but not in the manifest" in result.stdout
    assert "env:LEFTOVER exists in production but not in the manifest" in result.stdout
    _assert_no_identifiers(result.stdout)
    assert "Nothing to apply" in _run(repo, "").stdout
    assert not _mutations(repo)


def test_only_listed_retired_environment_is_removed(tmp_path: Path) -> None:
    before = manifest_snapshot()
    container = task_spec(before, "solar-battery-07")["containers"][0]
    container["env"] += [{"name": "SOC_OBJECTIVE_MODE", "value": "private-old"}, {"name": "NIGHT8_NIGHT_RATE_YEN", "value": "28.85"},
                         {"name": "LEFTOVER", "value": "private-leftover"},
                         {"name": "NIGHT23_SETTINGS_PROFILE", "valueFrom": {"secretKeyRef": {"name": "private-ref", "key": "latest"}}}]
    next(item for item in container["env"] if item["name"] == "DATA_BACKEND")["value"] = "sqlite"
    # 一覧にない値とsecret参照は、反映後も残っていてよい。
    after = manifest_snapshot()
    task_spec(after, "solar-battery-07")["containers"][0]["env"].append({"name": "LEFTOVER", "value": "private-leftover"})
    repo = _repo(tmp_path, before, after)

    planned = _run(repo, "-ValidateOnly")
    result = _run(repo, f"-ReviewedPlanSha256 {_plan_sha(repo)}")

    assert "PLAN update job solar-battery-07 env:SOC_OBJECTIVE_MODE expected=<removed> actual=<present>" in planned.stdout
    assert "MANUAL job solar-battery-07 env:LEFTOVER exists in production but not in the manifest" in planned.stdout
    assert "MANUAL job solar-battery-07 env:NIGHT23_SETTINGS_PROFILE exists" in planned.stdout
    assert result.returncode == 0, result.stdout + result.stderr
    [change] = _mutations(repo)
    assert change["flags"] == {"--update-env-vars": {"DATA_BACKEND": "firestore"},
                               "--remove-env-vars": ["NIGHT8_NIGHT_RATE_YEN", "SOC_OBJECTIVE_MODE"]}
    assert _state(repo)["status"] == "success"
    _assert_no_identifiers(planned.stdout + result.stdout + result.stderr + json.dumps(_state(repo)))


def test_retired_environment_that_survives_the_update_is_a_failed_read_back(tmp_path: Path) -> None:
    before = manifest_snapshot()
    task_spec(before, "solar-battery-07")["containers"][0]["env"].append({"name": "SOC_OBJECTIVE_MODE", "value": "x"})
    repo = _repo(tmp_path, before, before)

    result = _run(repo, f"-ReviewedPlanSha256 {_plan_sha(repo)}")

    assert result.returncode != 0
    assert _state(repo)["status"] == "failed" and len(_state(repo)["remaining"]) == 1


@pytest.mark.parametrize("key", ["DATA_BACKEND", "CLOUD_JOB_SLOT", "KP_MONITOR_PASSWORD", "PLAN_IMAGE_DIGEST", "CHARGE_RESUME_ENABLED", "ADJUST03_*"])
def test_managed_or_wildcard_names_cannot_be_retired(tmp_path: Path, key: str) -> None:
    manifest = job_manifest()
    manifest["retired_environment"].append(key)
    repo = _repo(tmp_path, manifest_snapshot(), manifest=manifest)

    result = _run(repo, "-ValidateOnly")

    assert result.returncode != 0 and "retired_environment must" in result.stderr
    assert not _calls(repo)


def test_retired_environment_is_not_read_by_the_code_in_the_images() -> None:
    retired = job_manifest()["retired_environment"]
    assert retired and len(set(retired)) == len(retired)
    sources = [*ROOT.glob("*.py"), *(ROOT / "app").rglob("*.py"), *(ROOT / "scripts").rglob("*.py"), *(ROOT / "config").rglob("*.json")]
    text = "\n".join(path.read_text(encoding="utf-8-sig") for path in sources)
    assert not [key for key in retired if re.search(rf"(?<![A-Z0-9_]){key}(?![A-Z0-9_])", text)]


@pytest.mark.parametrize(("case", "message"), [
    ("unreviewed", "ReviewedPlanSha256 must match"), ("dirty", "clean worktree"),
    ("night", "07:15 through 22:29"), ("active", "active or inconclusive"),
])
def test_apply_refuses_before_any_change(tmp_path: Path, case: str, message: str) -> None:
    before = manifest_snapshot()
    task_spec(before, "solar-battery-03")["maxRetries"] = 0
    repo = _repo(tmp_path, before, minutes=120 if case == "night" else 600)
    sha = "0" * 64 if case == "unreviewed" else _plan_sha(repo)

    result = _run(repo, f"-ReviewedPlanSha256 {sha}", fail="active" if case == "active" else "", dirty=case == "dirty")

    assert result.returncode != 0
    assert message in result.stderr
    assert not _mutations(repo)


@pytest.mark.parametrize("failure", ["mutation", "readback"])
def test_failed_or_unverified_change_is_recorded_without_a_retry(tmp_path: Path, failure: str) -> None:
    before = manifest_snapshot()
    task_spec(before, "solar-battery-03")["maxRetries"] = 0
    repo = _repo(tmp_path, before, before)

    result = _run(repo, f"-ReviewedPlanSha256 {_plan_sha(repo)}", fail=failure)

    assert result.returncode != 0
    assert len(_mutations(repo)) == 1
    state = _state(repo)
    assert state["status"] == "failed"
    assert state["resources"][0]["status"] == ("failed" if failure == "mutation" else "applied")
    _assert_no_identifiers(json.dumps(state) + result.stdout + result.stderr)


@pytest.mark.parametrize(("job", "field", "value", "message"), [
    ("solar-battery-03", "max_retries", 0, "protected 03 job contract"),
    ("solar-battery-03", "task_timeout_seconds", 1800, "protected 03 job contract"),
    ("solar-battery-settings-roundtrip", "max_retries", 1, "protected settings round-trip contract"),
])
def test_manifest_that_breaks_a_protected_value_is_rejected_before_reading_production(
    tmp_path: Path, job: str, field: str, value: int, message: str,
) -> None:
    manifest = job_manifest()
    next(item for item in manifest["jobs"] if item["name"] == job)[field] = value
    repo = _repo(tmp_path, manifest_snapshot(), manifest=manifest)

    result = _run(repo, "-ValidateOnly")

    assert result.returncode != 0 and message in result.stderr
    assert not _calls(repo)


def test_scheduled_roundtrip_probe_is_rejected(tmp_path: Path) -> None:
    manifest = job_manifest()
    manifest["schedulers"][0]["target_job"] = "solar-battery-settings-roundtrip"
    result = _run(_repo(tmp_path, manifest_snapshot(), manifest=manifest), "-ValidateOnly")

    assert result.returncode != 0 and "no retry, no Scheduler" in result.stderr


def test_apply_script_never_deletes_executes_or_releases_an_image() -> None:
    script = (ROOT / "scripts/apply_job_manifest_from_env.ps1").read_text(encoding="utf-8")
    for forbidden in ("'delete'", "'execute'", "'replace'", "'builds'"):
        assert forbidden not in script
    # imageを渡すのは新規作成だけ。既存Jobのimageは正式な本番反映だけが変える。
    creation = script.index("$flags['--image'] =")
    assert script.count("$flags['--image'] =") == 1
    assert script.rindex("if ($create) {", 0, creation) > script.rindex("if ($create -or", 0, creation)
