from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.runtime import forecast_job


def test_forecast_job_ingests_csv_actuals_before_plan_and_forecast_persistence(monkeypatch, tmp_path) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []
    dates = iter(["2026-09-03"])
    monkeypatch.setattr(forecast_job, "_target_date", lambda: next(dates))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path))
    monkeypatch.setenv("KP_NIGHT_PLAN_PATH", str(tmp_path / "legacy-plan.json"))
    monkeypatch.setattr(forecast_job, "ideal_max_archive_prefix", lambda: "gs://unit-test/maximum")
    def run(command, env, **_kwargs):
        calls.append((command, env))
        if command[1] == "kpnet_main.py":
            assert recovered, "saved forecast recovery must precede actual ingestion"
        if command[1] == "energy_model_main.py":
            Path(env["KP_NIGHT_PLAN_PATH"]).write_bytes(b"{}")
    monkeypatch.setattr(forecast_job, "_run", run)
    monkeypatch.setattr(forecast_job, "open_firestore", lambda: "client")
    monkeypatch.setattr(forecast_job, "activate_electricity_tariff", lambda _client: None)
    recovered: list[dict] = []
    monkeypatch.setattr(forecast_job, "recover_missing_forecast_snapshots", lambda client, **kwargs: recovered.append({"client": client, **kwargs}) or {})
    # A unit test must never rebuild/upload the real dashboard snapshot when
    # the production gate has loaded its environment.
    monkeypatch.setattr(forecast_job, "dashboard_snapshot_prefix", lambda: "gs://unit-test/snapshots")
    snapshot_calls: list[Path] = []
    monkeypatch.setattr(forecast_job, "write_dashboard_snapshots", lambda path: snapshot_calls.append(path) or {})
    persisted: list[dict] = []
    monkeypatch.setattr(forecast_job, "persist_forecast_only_plan", lambda client, **kwargs: persisted.append({"client": client, **kwargs}) or 24)

    assert forecast_job.main() == 0
    private_path = Path(calls[2][1]["KP_NIGHT_PLAN_PATH"])
    assert private_path.parent.name.startswith("forecast-plan-")
    assert private_path != tmp_path / "legacy-plan.json"
    assert (tmp_path / "legacy-plan.json").read_bytes() == private_path.read_bytes()
    assert calls == [
        ([forecast_job.sys.executable, "kpnet_main.py"], {"KP_WORKFLOW_MODE": "csv"}),
        (
            [forecast_job.sys.executable, "db_pipeline_main.py"],
            {
                "DATA_PIPELINE_INCLUDE_SETTINGS": "false",
                "DATA_PIPELINE_INCLUDE_NIGHT_PLAN": "false",
                "DASHBOARD_SNAPSHOT_GCS_PREFIX": "",
                "NIGHT_PLAN_ARCHIVE_GCS_PREFIX": "",
                "PV_IDEAL_MAX_GCS_PREFIX": "gs://unit-test/maximum",
            },
        ),
        ([forecast_job.sys.executable, "energy_model_main.py"], {"FORECAST_DATE_OVERRIDE": "2026-09-03", "KP_NIGHT_PLAN_PATH": str(private_path)}),
    ]
    assert persisted[0]["target_date"] == "2026-09-03"
    assert recovered[0]["target_date"] == "2026-09-03"
    assert len(snapshot_calls) == 1
    from app.operations.pv_ideal_max import ideal_max_archive_prefix
    with monkeypatch.context() as child:
        for key, value in calls[1][1].items():
            child.setenv(key, value)
        assert ideal_max_archive_prefix() == "gs://unit-test/maximum"


def test_forecast_job_source_has_no_control_or_settings_write_path() -> None:
    source = Path("app/runtime/forecast_job.py").read_text(encoding="utf-8")
    for forbidden in ("slot_orchestration", "run_kpnet_mode_only_profile", "run_settings_roundtrip", "apply_profile", "settings_events", "CLOUD_JOB_SLOT"):
        assert forbidden not in source


class _RetryHarness:
    """実時間を使わずに、手順の順序・回数・経過時間を記録する。"""

    def __init__(self, monkeypatch, tmp_path, *, outcomes=None, durations=None):
        self.now = 1000.0
        self.started = self.now
        self.events: list[str] = []
        self.attempts: list[tuple[list[str], dict[str, str], dict]] = []
        self.outcomes = {step: list(values) for step, values in (outcomes or {}).items()}
        self.durations = durations or {}
        monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.setattr(forecast_job.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(forecast_job.time, "sleep", self._sleep)
        monkeypatch.setattr(forecast_job, "ideal_max_archive_prefix", lambda: "gs://unit-test/maximum")
        monkeypatch.setattr(forecast_job, "open_firestore", lambda: "client")
        monkeypatch.setattr(forecast_job, "activate_electricity_tariff", lambda _client: None)
        monkeypatch.setattr(forecast_job, "recover_missing_forecast_snapshots",
                            lambda _client, **_kwargs: self.events.append("recovery") or {})
        monkeypatch.setattr(forecast_job, "_run", self._run)

    def _sleep(self, seconds):
        self.now += seconds

    def _run(self, command, env, **kwargs):
        step = command[1]
        self.events.append(step)
        self.attempts.append((list(command), dict(env), dict(kwargs)))
        self.now += self.durations.get(step, 5.0)
        error = self.outcomes[step].pop(0) if self.outcomes.get(step) else None
        if error is not None:
            raise error
        if step == "energy_model_main.py":
            Path(env["KP_NIGHT_PLAN_PATH"]).write_bytes(b"{}")

    def of(self, step):
        return [attempt for attempt in self.attempts if attempt[0][1] == step]


def _retry_events(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return [line for line in lines if line["event"] == "forecast_step_retry"]


_ORDER = ["recovery", "kpnet_main.py", "db_pipeline_main.py", "energy_model_main.py"]


def test_success_runs_each_step_once_with_the_original_limits(monkeypatch, tmp_path, capsys):
    harness = _RetryHarness(monkeypatch, tmp_path)
    assert forecast_job.generate_forecast_plan(target_date="2026-12-27").is_file()
    assert harness.events == _ORDER
    # 初回は従来と同じ引数だけを渡し、期限などを追加しない。
    assert [attempt[2] for attempt in harness.attempts] == [{"timeout_seconds": 240}] * 3
    assert _retry_events(capsys) == []


@pytest.mark.parametrize("step", ["db_pipeline_main.py", "energy_model_main.py"])
def test_early_failure_is_retried_exactly_once_with_the_same_command(monkeypatch, tmp_path, capsys, step):
    harness = _RetryHarness(monkeypatch, tmp_path, outcomes={step: [RuntimeError("first")]})
    assert forecast_job.generate_forecast_plan(target_date="2026-12-27").is_file()
    expected = list(_ORDER)
    expected.insert(expected.index(step), step)
    assert harness.events == expected  # 履歴回復の先行と手順の順序は変わらない
    first, second = harness.of(step)
    assert first == second
    assert [event["status"] for event in _retry_events(capsys)] == ["retrying", "recovered"]


@pytest.mark.parametrize("step", ["db_pipeline_main.py", "energy_model_main.py"])
def test_permanent_failure_keeps_the_original_error_after_one_retry(monkeypatch, tmp_path, capsys, step):
    first = RuntimeError("first")
    harness = _RetryHarness(monkeypatch, tmp_path, outcomes={step: [first, TimeoutError("second")]})
    with pytest.raises(RuntimeError) as caught:
        forecast_job.generate_forecast_plan(target_date="2026-12-27")
    assert caught.value is first
    assert isinstance(caught.value.__cause__, TimeoutError)
    assert len(harness.of(step)) == 2
    assert harness.events[-1] == step  # 失敗した手順の先へ進まない
    assert [event["status"] for event in _retry_events(capsys)] == ["retrying", "failed"]


@pytest.mark.parametrize("step", ["db_pipeline_main.py", "energy_model_main.py"])
def test_timeout_is_never_retried(monkeypatch, tmp_path, capsys, step):
    harness = _RetryHarness(monkeypatch, tmp_path, outcomes={step: [TimeoutError("deadline")]})
    with pytest.raises(TimeoutError, match="deadline"):
        forecast_job.generate_forecast_plan(target_date="2026-12-27")
    assert len(harness.of(step)) == 1
    assert _retry_events(capsys) == []


def test_csv_step_gets_no_second_retry_layer(monkeypatch, tmp_path):
    harness = _RetryHarness(monkeypatch, tmp_path, outcomes={"kpnet_main.py": [RuntimeError("csv")]})
    with pytest.raises(RuntimeError, match="csv"):
        forecast_job.generate_forecast_plan(target_date="2026-12-27")
    assert harness.events == ["recovery", "kpnet_main.py"]


# 600 - 120(起動待ちと公開) - 10(待機) - 240(やり直し1回分) = 230秒。DB更新は計算の60秒も残す。
@pytest.mark.parametrize(("step", "latest_failure"), [("db_pipeline_main.py", 170.0), ("energy_model_main.py", 230.0)])
@pytest.mark.parametrize("late", [False, True])
def test_retry_starts_only_while_a_full_attempt_fits_the_job_limit(
    monkeypatch, tmp_path, capsys, step, latest_failure, late,
):
    first = RuntimeError("first")
    before = 5.0 if step == "db_pipeline_main.py" else 10.0
    harness = _RetryHarness(
        monkeypatch, tmp_path, outcomes={step: [first, None]},
        durations={step: latest_failure - before + (1.0 if late else 0.0)},
    )
    if late:
        with pytest.raises(RuntimeError) as caught:
            forecast_job.generate_forecast_plan(target_date="2026-12-27")
        assert caught.value is first
        assert len(harness.of(step)) == 1
        assert [event["status"] for event in _retry_events(capsys)] == ["skipped_time_budget"]
    else:
        forecast_job.generate_forecast_plan(target_date="2026-12-27")
        assert len(harness.of(step)) == 2


def test_retries_leave_time_to_publish_even_when_each_uses_its_full_limit(monkeypatch, tmp_path):
    # 計算が期限いっぱいで失敗を返しても、やり直しは予約時間(120秒)を侵さない。
    harness = _RetryHarness(monkeypatch, tmp_path, outcomes={"energy_model_main.py": [RuntimeError("x")]},
                            durations={"kpnet_main.py": 100.0, "db_pipeline_main.py": 100.0,
                                       "energy_model_main.py": 30.0})
    original_run = harness._run

    def run(command, env, **kwargs):
        if len(harness.of("energy_model_main.py")) == 1:
            harness.durations["energy_model_main.py"] = kwargs["timeout_seconds"]
        original_run(command, env, **kwargs)

    monkeypatch.setattr(forecast_job, "_run", run)
    forecast_job.generate_forecast_plan(target_date="2026-12-27")
    assert harness.now - harness.started <= 600.0 - 120.0
