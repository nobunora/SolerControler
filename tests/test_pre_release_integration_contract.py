from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_quality_gate_precedes_any_pytest() -> None:
    script = (ROOT / "scripts/pre_release_integration.ps1").read_text(encoding="utf-8")
    assert script.count("& .\\scripts\\pre_release_local.ps1") == 1
    assert script.index("& .\\scripts\\pre_release_local.ps1") < script.index("python .\\scripts\\sync_validation_state.py")
    assert "-SkipInstall:$SkipInstall" in script


def test_each_failure_stops_integration() -> None:
    script = (ROOT / "scripts/pre_release_integration.ps1").read_text(encoding="utf-8")
    commands = [line for line in script.splitlines() if line.startswith(("python ", "& ."))]
    assert len(commands) == 3
    lines = script.splitlines()
    for command in commands:
        assert "if ($LASTEXITCODE -ne 0) { throw" in lines[lines.index(command) + 1]


def test_protected_contracts_run_once_in_the_full_suite() -> None:
    script = (ROOT / "scripts/pre_release_integration.ps1").read_text(encoding="utf-8")
    local = (ROOT / "scripts/pre_release_local.ps1").read_text(encoding="utf-8")
    # 絞り込みなしの全体pytestがtests/全部を実行するので、保護契約も必ず含まれる。
    assert [line for line in local.splitlines() if line.startswith("python -m pytest")] == [
        "python -m pytest -q --capture=sys -n 4"
    ]
    assert "testpaths = tests" in (ROOT / "pytest.ini").read_text(encoding="utf-8")
    for filename in ("test_dashboard_history_contract.py", "test_historical_forecast_replay_contract.py",
                     "test_dashboard_forecast_soc_contract.py", "test_dashboard_only_deployment_contract.py"):
        assert (ROOT / "tests" / filename).is_file()
    assert "python -m pytest" not in script
    assert "--direction firestore-to-sqlite" in script


def test_validation_has_one_coordinator() -> None:
    script = (ROOT / "scripts/pre_release_integration.ps1").read_text(encoding="utf-8")
    assert script.count("python .\\scripts\\validate_dashboard_backend_parity.py") == 1
    assert "validate_forecast_display_evidence.py" not in script


def test_parallel_pytest_plugin_is_test_only_and_checked_before_tests() -> None:
    local = (ROOT / "scripts/pre_release_local.ps1").read_text(encoding="utf-8")
    assert "pytest-xdist==" in (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    # 実行用イメージの依存へは混ぜない。
    for name in ("requirements.txt", "requirements-web.txt", "requirements-planner.txt",
                 "requirements-control.txt", "constraints-runtime.txt"):
        assert "xdist" not in (ROOT / name).read_text(encoding="utf-8")
    # 事前診断と本実行の両方で、テスト開始より前に不足を知らせる。
    calls = [index for index, line in enumerate(local.splitlines()) if line.strip() == "Assert-PytestXdist"]
    pytest_line = next(index for index, line in enumerate(local.splitlines())
                       if line.startswith("python -m pytest"))
    assert len(calls) == 2
    assert all(index < pytest_line for index in calls)
