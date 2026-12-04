"""Run the actual PowerShell prepare boundary with fake cloud commands only."""
import json
import base64
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_prepare_is_read_only_and_plans_empty_api_queue_and_guard(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(ROOT / "scripts/configure_charge_resume_from_env.ps1", scripts / "configure_charge_resume_from_env.ps1")
    (scripts / "production_env.ps1").write_text("""
function Import-ProductionEnv {}
function Get-RequiredProductionEnv { param($Name) return 'fixture' }
function git { if ($args[0] -eq 'rev-parse') { return ('a' * 40) } }
""", encoding="utf-8")
    (scripts / "gcloud.ps1").write_text("""
if ($args[0] -eq 'run' -and $args[1] -eq 'jobs' -and $args[2] -eq 'describe') {
    '{"spec":{"template":{"spec":{"template":{"spec":{"serviceAccountName":"fixture@fixture.iam.gserviceaccount.com","containers":[{"image":"fixture","env":[]}]}}}}}}'
} elseif ($args[0] -eq 'services' -or $args[0] -eq 'scheduler') { '[]' }
else { throw 'Unexpected cloud command: mutation must not occur during prepare' }
exit 0
""", encoding="utf-8")
    evidence = tmp_path / "rate.json"
    evidence.write_text(json.dumps({"sample_count": 707, "fastest_percent_per_hour": 56.25,
                                     "source_sha256": ["a" * 64]}), encoding="utf-8")
    state_path = tmp_path / "state.json"
    result = subprocess.run(["pwsh", "-NoProfile", "-File", str(scripts / "configure_charge_resume_from_env.ps1"),
                             "-Stage", "prepare", "-StatePath", str(state_path),
                             "-RateEvidencePath", str(evidence)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    assert state["status"] == "prepared"
    assert state["enable_api"] is True
    assert state["create_queue"] is True
    assert state["create_guard"] is True
    assert state["steps"] == {}
    assert state["fastest_rate"] == 56.25


@pytest.mark.parametrize("valid", [True, False])
def test_native_deadline_body_must_be_exact_before_activation(tmp_path, valid):
    job = "projects/fixture/locations/fixture/jobs/control"
    account = "fixture@fixture.iam.gserviceaccount.com"
    payload = {"overrides": {"containerOverrides": [{"env": [{
        "name": "CHARGE_RESUME_DEADLINE_REQUEST" if valid else "CLOUD_JOB_SLOT", "value": "true"}]}]}}
    guard = {"schedule": "45 6 * * *", "timeZone": "Asia/Tokyo", "state": "ENABLED",
             "httpTarget": {"uri": "https://run.googleapis.com/v2/" + job + ":run",
                            "oauthToken": {"serviceAccountEmail": account},
                            "body": base64.b64encode(json.dumps(payload).encode()).decode()}}
    fixture_path = tmp_path / "guard.json"
    fixture_path.write_text(json.dumps(guard), encoding="utf-8")
    test_script = tmp_path / "check.ps1"
    test_script.write_text("""
param($Source, $Fixture)
$ErrorActionPreference='Stop'
$ast=[System.Management.Automation.Language.Parser]::ParseFile($Source,[ref]$null,[ref]$null)
$node=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Assert-DeadlineGuard'},$true)
Invoke-Expression $node.Extent.Text
$guard=Get-Content -LiteralPath $Fixture -Raw | ConvertFrom-Json -AsHashtable
Assert-DeadlineGuard -Guard $guard -JobResource 'projects/fixture/locations/fixture/jobs/control' -ServiceAccount 'fixture@fixture.iam.gserviceaccount.com'
""", encoding="utf-8")
    result = subprocess.run(["pwsh", "-NoProfile", "-File", str(test_script),
                             str(ROOT / "scripts/configure_charge_resume_from_env.ps1"), str(fixture_path)],
                            capture_output=True, text=True)
    assert (result.returncode == 0) == valid, result.stdout + result.stderr
