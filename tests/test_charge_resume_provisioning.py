"""Run the actual PowerShell prepare boundary with fake cloud commands only."""
import json
from pathlib import Path
import shutil
import subprocess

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
