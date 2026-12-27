from __future__ import annotations

import ast
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.runtime import cloud_job
from app.energy_plan.night_plan import build_night_plan_provenance
from app.runtime.cloud_job import _monitor_partial_forced_and_stop
from app.runtime.soc_reading import SocReading
from app.runtime.slot_orchestration import _run_day_07, _run_night_23
from app.runtime.slot_orchestration import _run_adjust_03

JST = ZoneInfo("Asia/Tokyo")


class _Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at
        self.elapsed = 0.0

    def now(self, _timezone: ZoneInfo) -> datetime:
        return self.at

    def monotonic_seconds(self) -> float:
        return self.elapsed

    def sleep(self, seconds: int) -> None:
        self.elapsed += seconds
        self.at += timedelta(seconds=seconds)


class _Device:
    def __init__(self, soc: list[float | None], *, fail_forced: bool = False, fail_standby: bool = False) -> None:
        self.soc = iter(soc)
        self.fail_forced = fail_forced
        self.fail_standby = fail_standby
        self.calls: list[str] = []
        self.soc_read_count = 0

    def read_soc(self, _paths: list[Path]) -> SocReading:
        self.soc_read_count += 1
        return SocReading(next(self.soc), "fake", None, datetime(2099, 1, 1, tzinfo=JST),
                          datetime(2099, 1, 1, 0, 0, 8, tzinfo=JST))

    def apply_profile(self, *, profile: str, dynamic_forced_profile: bool, label: str) -> None:
        self.calls.append(profile)
        if profile == "forced" and self.fail_forced:
            raise RuntimeError("KP-NET forced readback mismatch")
        if profile == "standby" and self.fail_standby:
            raise RuntimeError("KP-NET standby readback mismatch")


def _plan(path: Path, target: float, required_kwh: float = 1.0) -> Path:
    path.write_text(json.dumps({"forecast": {"date": "2099-01-01"}, "result": {
        "target_soc_7_percent": target, "required_night_charge_kwh": required_kwh,
        "effective_capacity_kwh": 10.0}}), encoding="utf-8")
    return path


def _json_plan(path: Path, payload: dict[str, object]) -> Path:
    path.write_bytes(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return path


def _terminal_audits(output: str) -> list[dict[str, object]]:
    records = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    return [record for record in records if record.get("message") == "03-terminal-audit"]


def test_03_logs_soc_and_adaptive_delay_near_target(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ADJUST03_FORCE_MONITOR_POLL_SECONDS", "180")
    monkeypatch.setenv("ADJUST03_COMPLETION_CONFIRM_BEFORE_MINUTES", "5")
    device = _Device([10.0, 20.0, 27.0, 28.0])
    clock = _Clock(datetime(2099, 1, 1, 3, tzinfo=JST))
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 28), clock=clock, device_port=device,
        charge_rate_info={"percent_per_hour": 60.0},
    )
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    readings = [row for row in records if row.get("message") == "03-monitor-soc"]
    waits = [row for row in records if row.get("message") == "03-monitor-next-check"]
    assert [row["soc_percent"] for row in readings] == [10.0, 20.0, 27.0, 28.0]
    assert all(row["timestamp_kind"] == "device_measurement" for row in readings)
    assert all(row["source"] == "fake" and row["retrieved_at"] for row in readings)
    assert all(row["device_measured_at"] != row["retrieved_at"] for row in readings)
    assert [row["next_check_seconds"] for row in waits] == [180, 60]
    assert clock.elapsed == 240
    assert device.calls == ["forced", "standby"]


def test_03_structured_monitor_logging_failure_does_not_change_control(tmp_path, monkeypatch) -> None:
    original = cloud_job.json.dumps
    def failing_monitor_dump(value, **kwargs):
        if isinstance(value, dict) and str(value.get("message", "")).startswith("03-monitor-"):
            raise ValueError("log encoding failed")
        return original(value, **kwargs)
    monkeypatch.setattr(cloud_job.json, "dumps", failing_monitor_dump)
    device = _Device([10.0, 27.0, 28.0])
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 28), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)),
        device_port=device, charge_rate_info={"percent_per_hour": 60.0},
    )
    assert device.calls == ["forced", "standby"]


@pytest.mark.parametrize("target", [0, 30, 50, 80, 100])
def test_03_targets_are_continuous(tmp_path: Path, target: float) -> None:
    device = _Device([0.0, float(target)])
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", target), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=device
    )
    assert device.calls == ["forced", "standby"]


def test_03_target_100_does_not_stop_at_93_or_99_even_with_legacy_margin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADJUST03_FORCE_STOP_SOC_MARGIN_PERCENT", "7")
    device = _Device([93.0, 99.0, 100.0])
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 100), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=device
    )
    assert device.calls.count("forced") == 1
    assert device.calls.count("standby") == 1
    assert device.soc_read_count == 3


def test_03_target_80_does_not_stop_at_79_with_legacy_margin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADJUST03_FORCE_STOP_SOC_MARGIN_PERCENT", "7")
    device = _Device([79.0, 80.0])
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 80), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=device
    )
    assert device.calls.count("forced") == 1
    assert device.calls.count("standby") == 1
    assert device.soc_read_count == 2


def test_03_target_stop_log_records_target_source_and_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    device = _Device([100.0])
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 100), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=device
    )
    stdout = capsys.readouterr().out
    assert "exact_target_stop=true" in stdout
    assert "target=100.00%" in stdout
    assert "source=fake" in stdout
    assert "reason=target_reached" in stdout
    assert "latest=100.00%" in stdout
    audits = _terminal_audits(stdout)
    assert len(audits) == 1
    payload = audits[0]
    assert payload["terminal_event_type"] == "03_monitor_terminal"
    assert payload["stop_reason"] == "target_reached"
    assert payload["plan_date"] == "2099-01-01"
    assert payload["plan_hash"]
    assert payload["standby_outcome"] == "success"


def test_03_initial_soc_unavailable_fails_before_any_settings_mutation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    device = _Device([None])
    with pytest.raises(RuntimeError, match="initial realtime SOC unavailable"):
        _monitor_partial_forced_and_stop(
            _plan(tmp_path / "plan.json", 80),
            clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)),
            device_port=device,
        )
    audits = _terminal_audits(capsys.readouterr().out)
    assert device.calls == []
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "initial_soc_unavailable"
    assert audits[0]["standby_attempted"] is False


def test_03_single_monitor_soc_failure_keeps_forced_charge_until_direct_soc_recovers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    device = _Device([20.0, None, 60.0, None, 80.0])

    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 80),
        clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)),
        device_port=device,
    )

    audits = _terminal_audits(capsys.readouterr().out)
    assert device.calls == ["forced", "standby"]
    assert device.soc_read_count == 5
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "target_reached"


def test_03_three_consecutive_monitor_soc_failures_switch_to_standby(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    device = _Device([20.0, None, None, None])

    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 80),
        clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)),
        device_port=device,
    )

    audits = _terminal_audits(capsys.readouterr().out)
    assert device.calls == ["forced", "standby"]
    assert device.soc_read_count == 4
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "soc_unavailable"


def test_03_cutoff_emits_terminal_audit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 80), clock=_Clock(datetime(2099, 1, 1, 6, 54, 59, tzinfo=JST)), device_port=_Device([20])
    )
    audits = _terminal_audits(capsys.readouterr().out)
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "monitor_cutoff"


def test_03_monitor_failure_emits_terminal_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("app.runtime.cloud_job.estimate_forced_charge_rate_percent_per_hour", lambda _paths: (_ for _ in ()).throw(RuntimeError("estimator failure")))
    with pytest.raises(RuntimeError, match="estimator failure"):
        _monitor_partial_forced_and_stop(
            _plan(tmp_path / "plan.json", 80), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=_Device([20])
        )
    audits = _terminal_audits(capsys.readouterr().out)
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "monitor_failure"


def test_03_standby_failure_emits_terminal_audit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError, match="standby readback mismatch"):
        _monitor_partial_forced_and_stop(
            _plan(tmp_path / "plan.json", 80), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=_Device([100], fail_standby=True)
        )
    audits = _terminal_audits(capsys.readouterr().out)
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "standby_failure"


def test_03_terminal_audit_emit_failure_is_ignored() -> None:
    cloud_job._emit_03_terminal_audit(
        {"plan_hash": object()}, stop_reason="monitor_failure", latest=None,
        standby_attempted=False, standby_outcome="not_attempted",
    )


def test_03_plan_provenance_logs_cost_base_100_final_91(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan_path = _json_plan(
        tmp_path / "plan.json",
        {
            "forecast": {"date": "2099-01-02"},
            "result": {
                "target_soc_7_percent_base": 100,
                "target_soc_7_percent": 91,
                "target_soc_7_percent_cost_optimized": 91,
                "required_night_charge_kwh": 2.75,
            },
            "decision_rationale": {"active_constraints": ["reserve_soc"]},
            "daytime_soc_optimization": {
                "objective": "minimize_night_charge_cost_plus_expected_day_buy_cost_plus_expected_sell_opportunity_loss",
                "max_target_soc_percent_after_guards": 100,
                "selected_candidate": {"target_soc_percent": 91, "total_expected_cost_yen": 10},
                "candidate_summaries": [
                    {"target_soc_percent": target, "total_expected_cost_yen": target}
                    for target in (90, 91, 92, 100)
                ],
            },
        },
    )
    _monitor_partial_forced_and_stop(
        plan_path, clock=_Clock(datetime(2099, 1, 2, 3, tzinfo=JST)), device_port=_Device([90.0, 91.0])
    )

    stdout = capsys.readouterr().out
    prefix = "[cloud_job_runner] 03-plan-provenance "
    assert stdout.count(prefix) == 1
    provenance_line = next(line for line in stdout.splitlines() if line.startswith(prefix))
    provenance = json.loads(provenance_line[len(prefix):])
    assert provenance["base_target_soc_7_percent"] == 100.0
    assert provenance["final_target_soc_7_percent"] == 91.0
    assert provenance["optimizer_kind"] == "cost"
    assert provenance["selected_candidate"]["target_soc_percent"] == 91.0
    assert provenance["candidate_100_percent"]["target_soc_percent"] == 100.0
    assert provenance["nearest_lower_candidate"]["target_soc_percent"] == 90.0
    assert provenance["nearest_higher_candidate"]["target_soc_percent"] == 92.0
    assert provenance["plan_sha256"] == hashlib.sha256(plan_path.read_bytes()).hexdigest()
    assert provenance["provenance_status"] == "complete"
    assert "03-monitor contract target=91.00%" in stdout


def test_03_plan_provenance_logs_guard_cap_when_100_candidate_is_absent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan_path = _json_plan(
        tmp_path / "plan.json",
        {
            "forecast": {"date": "2099-01-02"},
            "result": {"target_soc_7_percent_base": 100, "target_soc_7_percent": 91},
            "decision_rationale": {
                "active_constraints": ["daytime_net_surplus_headroom_guard"],
            },
            "daytime_soc_optimization": {
                "max_target_soc_percent_after_guards": 91,
                "selected_candidate": {"target_soc_percent": 91},
                "candidate_summaries": [{"target_soc_percent": target} for target in (90, 91)],
            },
        },
    )
    _monitor_partial_forced_and_stop(
        plan_path, clock=_Clock(datetime(2099, 1, 2, 3, tzinfo=JST)), device_port=_Device([90.0, 91.0])
    )

    prefix = "[cloud_job_runner] 03-plan-provenance "
    provenance_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith(prefix))
    provenance = json.loads(provenance_line[len(prefix):])
    assert provenance["candidate_100_percent"] is None
    assert provenance["max_target_soc_percent_after_guards"] == 91.0
    assert provenance["active_constraints"] == ["daytime_net_surplus_headroom_guard"]


def test_03_plan_provenance_partial_does_not_block_forced_control(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _monitor_partial_forced_and_stop(
        _plan(tmp_path / "plan.json", 80),
        clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)),
        device_port=_Device([79.0, 80.0]),
    )
    stdout = capsys.readouterr().out
    prefix = "[cloud_job_runner] 03-plan-provenance "
    provenance_line = next(line for line in stdout.splitlines() if line.startswith(prefix))
    provenance = json.loads(provenance_line[len(prefix):])
    assert provenance["final_target_soc_7_percent"] == 80.0
    assert provenance["provenance_status"] in {"partial", "complete"}
    assert "03-monitor contract target=80.00%" in stdout


def test_night_plan_provenance_marks_conflicting_base_targets_without_changing_final() -> None:
    provenance = build_night_plan_provenance(
        {
            "forecast": {"date": "2099-01-02"},
            "result": {
                "target_soc_7_percent_base": 100,
                "target_soc_7_percent": 91,
            },
            "decision_rationale": {"raw_target_soc_7_percent": 95},
        },
        plan_sha256="a" * 64,
    )
    assert provenance["provenance_status"] == "conflict"
    assert provenance["base_target_soc_7_percent"] == 100.0
    assert provenance["final_target_soc_7_percent"] == 91.0


def test_03_plan_provenance_does_not_add_external_persistence() -> None:
    source = Path("app/runtime/cloud_job.py").read_text(encoding="utf-8")
    for forbidden in ("upload_night_plan_to_gcs", "persist_night_plan_to_firestore", "settings_events"):
        assert forbidden not in source


def test_03_mismatch_is_not_reapplied_and_does_not_gate_07(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    device = _Device([20.0], fail_forced=True, fail_standby=True)
    with pytest.raises(RuntimeError, match="readback mismatch"):
        _monitor_partial_forced_and_stop(
            _plan(tmp_path / "plan.json", 80), clock=_Clock(datetime(2099, 1, 1, 3, tzinfo=JST)), device_port=device
        )
    assert device.calls == ["forced", "standby"]
    audits = _terminal_audits(capsys.readouterr().out)
    assert len(audits) == 1
    assert audits[0]["stop_reason"] == "forced_failure"
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("app.runtime.cloud_job._run_settings_profile_with_retry", lambda **kwargs: calls.append(kwargs))
    _run_day_07()
    assert calls == [{"profile": "green", "dynamic_forced_profile": False, "label": "07-green"}]


@pytest.mark.parametrize("at, expected", [(datetime(2099, 1, 1, 6, 54, 59, tzinfo=JST), []), (datetime(2099, 1, 1, 6, 55, tzinfo=JST), [])])
def test_03_hard_fence_controls_all_device_io(tmp_path: Path, at: datetime, expected: list[str]) -> None:
    device = _Device([90.0])
    _monitor_partial_forced_and_stop(_plan(tmp_path / "plan.json", 80), clock=_Clock(at), device_port=device)
    assert device.calls == expected


def test_slot23_and_07_are_one_unconditional_profile_write(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("app.runtime.cloud_job._run_settings_profile_with_retry", lambda **kwargs: calls.append(kwargs))
    _run_night_23(); _run_day_07()
    assert [call["profile"] for call in calls] == ["standby", "green"]


def test_03_prep_failure_standby_then_independent_07_economy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    writes: list[dict[str, object]] = []
    monkeypatch.setattr("app.runtime.cloud_job._night_plan_path", lambda: tmp_path / "missing.json")
    monkeypatch.setattr("app.runtime.cloud_job._before_03_external_io", lambda: None)
    monkeypatch.setattr("app.runtime.cloud_job._run_csv_with_retry", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("csv failed")))
    monkeypatch.setattr("app.runtime.cloud_job._run_03_prep_fail_safe_standby", lambda: writes.append({"profile": "standby"}))
    monkeypatch.setattr("app.runtime.cloud_job._run_settings_profile_with_retry", lambda **kwargs: writes.append(kwargs))

    with pytest.raises(RuntimeError, match="csv failed"):
        _run_adjust_03()
    _run_day_07()

    assert [call["profile"] for call in writes] == ["standby", "green"]


def test_03_plan_generation_timeout_logs_failure_and_standby_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    writes: list[str] = []
    monitor_calls: list[Path] = []
    plan_path = tmp_path / "missing.json"
    monotonic_values = iter((10.0, 12.5))
    monkeypatch.setattr(cloud_job, "_night_plan_path", lambda: plan_path)
    monkeypatch.setattr(cloud_job, "_before_03_external_io", lambda: None)
    monkeypatch.setattr(cloud_job, "_run_csv_with_retry", lambda **_kwargs: None)
    monkeypatch.setattr(cloud_job, "_tokyo_now", lambda: datetime(2099, 1, 1, 3, tzinfo=JST))
    monkeypatch.setattr(cloud_job.time, "monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(cloud_job, "_run", lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("secret detail")))
    monkeypatch.setattr(cloud_job, "_run_03_prep_fail_safe_standby", lambda: writes.append("standby"))
    monkeypatch.setattr(cloud_job, "_monitor_partial_forced_and_stop", lambda path: monitor_calls.append(path))

    with pytest.raises(TimeoutError, match="secret detail"):
        _run_adjust_03()

    output = capsys.readouterr().out
    prefix = "[cloud_job_runner] 03-prep "
    payload = json.loads(next(line for line in output.splitlines() if line.startswith(prefix))[len(prefix):])
    assert payload == {
        "elapsed_seconds": 2.5,
        "exception_type": "TimeoutError",
        "outcome": "timeout",
        "stage": "plan_generation",
        "usable_plan_exists": False,
    }
    assert "secret detail" not in output
    assert '"message":"03-prep-terminal-audit"' in output
    assert '"platform_retry":"eligible"' in output
    assert writes == ["standby"]
    assert monitor_calls == []


def test_03_successful_plan_generation_reaches_monitor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan_path = tmp_path / "plan.json"
    monitor_calls: list[Path] = []
    monotonic_values = iter((20.0, 21.25))
    # Archival has its own bounded-I/O tests. Do not let production DATA_BACKEND
    # change this orchestration test's clock or subprocess call sequence.
    archive_calls: list[Path] = []
    monkeypatch.setattr(cloud_job, "_archive_generated_plan", lambda path: archive_calls.append(path))
    monkeypatch.setattr(cloud_job, "_night_plan_path", lambda: plan_path)
    monkeypatch.setattr(cloud_job, "_before_03_external_io", lambda: None)
    monkeypatch.setattr(cloud_job, "_run_csv_with_retry", lambda **_kwargs: None)
    monkeypatch.setattr(cloud_job, "_tokyo_now", lambda: datetime(2099, 1, 1, 3, tzinfo=JST))
    monkeypatch.setattr(cloud_job.time, "monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(cloud_job, "_run", lambda *_args, **_kwargs: _plan(plan_path, 80))
    monkeypatch.setattr(cloud_job, "_monitor_partial_forced_and_stop", lambda path: monitor_calls.append(path))

    _run_adjust_03()

    output = capsys.readouterr().out
    assert '"outcome":"success"' in output
    assert '"usable_plan_exists":true' in output
    assert monitor_calls == [plan_path]
    assert archive_calls == [plan_path]


def test_slot07_has_no_cross_slot_import_or_call() -> None:
    source = Path("app/runtime/slot_orchestration.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_run_day_07")
    body = ast.unparse(fn)
    for forbidden in ("firestore", "plan", "lease", "owner", "manual", "soc", "terminal"):
        assert forbidden not in body.lower()


def test_deploy_job03_time_ownership_semantics() -> None:
    from app.runtime.night_soc_time_contract import deployment_schedule

    manifest = json.loads(Path("scripts/separated_job_manifest.json").read_text(encoding="utf-8"))
    job = next(item for item in manifest["jobs"] if item["name"] == "solar-battery-03")
    assert job["task_timeout_seconds"] == deployment_schedule()["control_timeout_seconds"] and job["max_retries"] == 3
    assert "ADJUST03_FORCE_MONITOR_CUTOFF_HHMM" not in {**manifest["common_environment"], **job["environment"]}
    # 反映側は、一覧の誤編集で保護値が変わった場合に本番を読む前に拒否する。
    source = Path("scripts/apply_job_manifest_from_env.ps1").read_text(encoding="utf-8")
    lock = source[source.index("HISTORICAL_FAILURE_LOCK (2026-09-09"):source.index("protected 03 job contract")]
    assert "$job03.max_retries -ne 3" in lock
    assert "$job03.task_timeout_seconds -ne $NightSchedule.control_timeout_seconds" in lock


def test_control_jobs_use_resolved_immutable_runner_digest() -> None:
    source = Path("scripts/deploy_gcp_jobs.ps1").read_text(encoding="utf-8")

    assert "artifacts docker images describe $image" in source
    assert "^sha256:[0-9a-f]{64}$" in source
    assert "$image -replace ':latest$',''" in source
    for job in ("$Job23Name", "$Job03Name", "$Job07Name"):
        line = next(value for value in source.splitlines() if f"run jobs deploy {job}" in value)
        assert "--image $image" in line


def test_03_platform_retry_waits_five_minutes_and_logs_before_controller(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from app.runtime import slot_orchestration

    waits: list[int] = []
    calls: list[bool] = []
    monkeypatch.setenv("CLOUD_JOB_SLOT", "03")
    monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", "1")
    monkeypatch.setattr(cloud_job.time, "sleep", waits.append)
    monkeypatch.setattr(slot_orchestration, "_run_adjust_03", lambda *, plan_refresh_only: calls.append(plan_refresh_only))

    assert cloud_job.main() == 0

    assert waits == [300]
    assert calls == [False]
    assert '"attempt":1' in capsys.readouterr().out
