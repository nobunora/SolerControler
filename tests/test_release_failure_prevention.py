from pathlib import Path
import shutil
import subprocess

import pytest

from scripts.check_dashboard_browser import assess_snapshot


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("text,width,expected", [
    ("2026-09-15〜2026-10-14", 390, True),
    ("2026-10-15〜2026-10-14", 390, False),
    ("2026-09-15〜2026-10-14", 565, False),
    ("Loading", 390, False),
])
def test_browser_rejects_observed_failures(text: str, width: int, expected: bool) -> None:
    checks = assess_snapshot({"text": text, "document_width": width,
                              "viewport_width": 390, "rendered_charts": 8,
                              "hourly_legend": {"top": 0, "bottom": 100, "boxes": [{"top": 10, "height": 12}]}})
    assert all(checks.values()) is expected


@pytest.mark.parametrize("bottom,last_top,expected", [(120, 120, False), (210, 186, True)])
def test_browser_rejects_clipped_hourly_legend(bottom: int, last_top: int, expected: bool) -> None:
    # The production 390px capture had a 120px legend and its last row at 120+12.
    checks = assess_snapshot({"text": "2026-10-15〜2026-11-03", "document_width": 390,
                              "viewport_width": 390, "rendered_charts": 8,
                              "hourly_legend": {"top": 0, "bottom": bottom,
                                                "boxes": [{"top": last_top, "height": 12}]}})
    assert checks["hourly_legend_fits"] is expected


def run_pwsh(script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("pwsh")
    if not executable:
        pytest.skip("PowerShell is required for release wrapper execution")
    return subprocess.run([executable, "-NoProfile", "-Command", script], cwd=cwd,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")


@pytest.mark.parametrize("exit_code", [0, 1])
def test_isolated_timezone_prerequisites(tmp_path: Path, exit_code: int) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    rules = tmp_path / "docs/current/ops"
    rules.mkdir(parents=True)
    (rules / "DEPLOYMENT_FAILURE_RULES_JA.md").write_text("rules", encoding="utf-8")
    shutil.copy(ROOT / "scripts/check_release_prerequisites.ps1", scripts)
    result = run_pwsh(f"function python {{ $global:LASTEXITCODE = {exit_code} }}; & ./scripts/check_release_prerequisites.ps1", tmp_path)
    assert (result.returncode == 0) is (exit_code == 0)
    if exit_code:
        assert "Isolated Python cannot load Asia/Tokyo" in result.stderr


@pytest.mark.parametrize("partial", [True, False])
def test_gate_requires_every_check(tmp_path: Path, partial: bool) -> None:
    import json

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts/production_deployment_gate.ps1", scripts)
    (scripts / "check_release_prerequisites.ps1").write_text("$global:LASTEXITCODE = 0", encoding="utf-8")
    for name in ("backup_local.ps1", "deploy_production_from_env.ps1", "check_firestore_reads_from_env.ps1",
                 "pre_release_integration.ps1"):
        (scripts / name).write_text("$global:LASTEXITCODE = 0", encoding="utf-8")
    rules = tmp_path / "docs/current/ops"
    rules.mkdir(parents=True)
    (rules / "DEPLOYMENT_FAILURE_RULES_JA.md").write_text("rules", encoding="utf-8")
    (tmp_path / ".env").write_text("", encoding="utf-8")
    command = """
function git {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'rev-parse') { return ('a' * 40) }
    if ($args[0] -eq 'branch') { return 'test' }
}
function python { $global:LASTEXITCODE = 0 }
"""
    options = "-SkipLocalBackup -SkipCloudValidation" if partial else "-RunPreRelease"
    command += f"& ./scripts/production_deployment_gate.ps1 {options} -StatePath artifacts/deployment_state/test.json"
    result = run_pwsh(command, tmp_path)
    state = json.loads((tmp_path / "artifacts/deployment_state/test.json").read_text(encoding="utf-8-sig"))
    assert (result.returncode != 0) is partial
    assert state["status"] == ("failed" if partial else "passed")
    assert len(state["failure_rules_sha256"]) == 64
    assert any(check["status"] == "not_run" for check in state["checks"]) is partial


@pytest.mark.parametrize("exit_code,detail", [(0, None), (1, "FAILED"), (2, "INCONCLUSIVE")])
def test_gate_never_passes_an_unproven_firestore_read_check(tmp_path: Path, exit_code: int, detail: str | None) -> None:
    import json

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("production_deployment_gate.ps1", "check_firestore_reads_from_env.ps1", "production_env.ps1"):
        shutil.copy(ROOT / "scripts" / name, scripts)
    for name in ("check_release_prerequisites.ps1", "backup_local.ps1", "deploy_production_from_env.ps1",
                 "pre_release_integration.ps1"):
        (scripts / name).write_text("$global:LASTEXITCODE = 0", encoding="utf-8")
    rules = tmp_path / "docs/current/ops"
    rules.mkdir(parents=True)
    (rules / "DEPLOYMENT_FAILURE_RULES_JA.md").write_text("rules", encoding="utf-8")
    (tmp_path / ".env").write_text("FIRESTORE_PROJECT_ID=test-owned\nFIRESTORE_DATABASE_ID=test-owned\n", encoding="utf-8")
    command = """
function git {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'rev-parse') { return ('a' * 40) }
    if ($args[0] -eq 'branch') { return 'test' }
}
function python { $global:LASTEXITCODE = if ("$args" -like '*check_firestore_reads.py*') { __CODE__ } else { 0 } }
""".replace("__CODE__", str(exit_code))
    result = run_pwsh(command + "& ./scripts/production_deployment_gate.ps1 -RunPreRelease "
                      "-StatePath artifacts/deployment_state/test.json", tmp_path)
    state = json.loads((tmp_path / "artifacts/deployment_state/test.json").read_text(encoding="utf-8-sig"))
    check = next(item for item in state["checks"] if item["name"] == "firestore_read_compatibility")
    assert (result.returncode == 0) is (exit_code == 0)
    assert (check["status"], state["status"]) == (("success", "passed") if exit_code == 0 else ("failed", "failed"))
    assert detail is None or detail in check["error_detail"]


def test_canonical_pytest_preserves_native_handles() -> None:
    for name in ("pre_release_local.ps1",):
        commands = [line for line in (ROOT / "scripts" / name).read_text(encoding="utf-8").splitlines()
                    if line.startswith("python -m pytest")]
        assert commands
        assert all("--capture=sys" in command for command in commands)


def test_ci_installs_dependencies_before_import_prerequisites() -> None:
    workflow = (ROOT / ".github/workflows/quality.yml").read_text(encoding="utf-8")
    assert workflow.index("pip install -r requirements-dev.txt") < workflow.index("-CheckPrerequisites")
    assert workflow.index("-CheckPrerequisites") < workflow.index("-SkipInstall")


@pytest.mark.parametrize("missing", [True, False])
def test_prerequisites_report_missing_parallel_plugin(missing: bool) -> None:
    # pytest-xdistの有無だけを偽装し、実scriptの事前診断が理由を示して止まることを確かめる。
    fake = ("function global:python { $global:LASTEXITCODE = "
            f"[int]({'$true' if missing else '$false'} -and ($args -join ' ') -like '*find_spec*') }}; ")
    result = run_pwsh(fake + "& ./scripts/pre_release_local.ps1 -CheckPrerequisites", ROOT)
    assert (result.returncode != 0) is missing
    assert ("pytest-xdist is not installed" in result.stderr) is missing
