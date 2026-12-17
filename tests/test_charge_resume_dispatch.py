"""No-cloud tests of task requests, immutable-plan reads and physical traces."""
import base64
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.runtime import night_soc_time_contract as timing
from app.runtime import charge_resume_dispatch as resume_dispatch
from app.runtime.charge_resume_dispatch import dispatch_resume
from app.runtime.cloud_job import _monitor_partial_forced_and_stop
from app.runtime.soc_reading import SocReading
from app.separated_runtime import control
from app.separated_runtime.plan import PublishedPlan
from scripts.measure_fastest_charge import measure, measure_log

NOW = datetime(2099, 1, 1, 3, tzinfo=ZoneInfo("Asia/Tokyo"))


class Session:
    def __init__(self, codes=(200, 200)):
        self.codes = iter(codes)
        self.requests = []

    def post(self, url, *, json, **kwargs):
        self.requests.append(json["task"])
        code = next(self.codes)
        if isinstance(code, Exception):
            raise code
        return SimpleNamespace(status_code=code, json=lambda: {"name": json["task"]["name"]})


def dispatch(session):
    return dispatch_resume(now=NOW, initial_soc=20, target_soc=80, plan_version="a" * 64,
                           queue="projects/fixture/locations/fixture/queues/resume",
                           job="projects/fixture/locations/fixture/jobs/control",
                           service_account="fixture@fixture.iam.gserviceaccount.com",
                           fastest_rate=50, margin_seconds=300, session=session)


def test_payload_is_resume_only_and_plan_version_is_frozen():
    session = Session()
    assert dispatch(session)
    bodies = [json.loads(base64.b64decode(task["httpRequest"]["body"])) for task in session.requests]
    payloads = [json.loads(body["overrides"]["containerOverrides"][0]["env"][0]["value"]) for body in bodies]
    assert len(payloads) == 1 and "recovery" not in payloads[0]
    assert all(payload["plan_version"] == "a" * 64 for payload in payloads)
    assert session.requests[0]["scheduleTime"].endswith("19:05:04+00:00")
    assert session.requests[0]["httpRequest"]["oauthToken"]["serviceAccountEmail"].startswith("fixture@")


@pytest.mark.parametrize("minute,expected", [(29, False), (30, True)])
def test_new_reservation_uses_configured_start(monkeypatch, minute, expected):
    monkeypatch.setattr(timing, "NIGHT_CHARGE_START", NOW.replace(hour=2, minute=30).time())
    for key, value in {
        "QUEUE": "fixture", "DEADLINE_GUARD": "configured", "NIGHT_CURVES_JSON": '{"schema_version":1}',
        "JOB_RESOURCE": "fixture", "TASK_SERVICE_ACCOUNT": "fixture", "MARGIN_SECONDS": "300",
    }.items():
        monkeypatch.setenv(f"CHARGE_RESUME_{key}", value)
    monkeypatch.setattr(resume_dispatch, "adaptive_night_duration", lambda *args, **kwargs: 3600)
    requests = []
    monkeypatch.setattr(resume_dispatch, "dispatch_resume", lambda **kwargs: requests.append(kwargs) or True)
    now = NOW.replace(hour=2, minute=minute)
    assert resume_dispatch.dispatch_from_env(now=now, initial_soc=20, target_soc=80, plan_version="a" * 64) is expected
    assert [request["charge_started_at"] for request in requests] == ([now] if expected else [])


@pytest.mark.parametrize("codes", [(403,), (409,), (500,)])
def test_unconfirmed_reservation_never_allows_detach(codes, capsys):
    assert not dispatch(Session(codes))
    event = json.loads(capsys.readouterr().out)
    assert event["http_status"] == codes[0]
    assert event["action"] == "continue_existing_monitor"


def test_timeout_does_not_create_another_task_automatically():
    session = Session((TimeoutError(),))
    with pytest.raises(TimeoutError):
        dispatch(session)
    assert len(session.requests) == 1


@pytest.mark.parametrize("elapsed_minutes", [0, 4, 63, 65])
def test_start_readback_time_is_not_added_to_scheduled_wake(elapsed_minutes):
    from datetime import timedelta

    session = Session()
    accepted = dispatch_resume(now=NOW + timedelta(minutes=elapsed_minutes), reference_at=NOW,
        initial_soc=20, target_soc=80, plan_version="a" * 64,
        queue="projects/fixture/locations/fixture/queues/resume",
        job="projects/fixture/locations/fixture/jobs/control",
        service_account="fixture@fixture.iam.gserviceaccount.com",
        fastest_rate=50, margin_seconds=300, session=session)
    if elapsed_minutes >= 65:
        assert not accepted and session.requests == []
    else:
        assert accepted
        assert session.requests[0]["scheduleTime"].endswith("19:05:04+00:00")


class Clock:
    def now(self, _zone):
        return NOW

    def sleep(self, _seconds):
        pass


class Device:
    def __init__(self, readings):
        self.readings = iter(readings)
        self.calls = []

    def read_soc(self, _paths):
        return SocReading(next(self.readings), "fake", None, NOW, NOW)

    def apply_profile(self, *, profile, **_kwargs):
        self.calls.append(profile)


def plan_file(tmp_path, *, generated_at=NOW):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"generated_at": generated_at.isoformat(), "forecast": {"date": "2099-01-01"},
                               "result": {"target_soc_7_percent": 80, "required_night_charge_kwh": 6,
                                          "effective_capacity_kwh": 10}}), encoding="utf-8")
    return path


@pytest.mark.parametrize("accepted,expected", [(True, ["forced"]), (False, ["forced", "standby"])])
def test_handoff_or_existing_monitor_fallback(tmp_path, accepted, expected):
    device = Device([20, 80])
    _monitor_partial_forced_and_stop(plan_file(tmp_path), clock=Clock(), device_port=device,
                                    charge_rate_info={"percent_per_hour": 30},
                                    resume_dispatch=lambda **_kwargs: accepted)
    assert device.calls == expected


def test_resumed_worker_can_repark_without_another_forced_or_standby_write(tmp_path):
    device = Device([20])
    calls = []
    def reserve(**kwargs):
        calls.append(kwargs)
        return True
    _monitor_partial_forced_and_stop(plan_file(tmp_path), clock=Clock(), device_port=device,
        charge_rate_info={"percent_per_hour": 30}, resume_only=True, resume_dispatch=reserve)
    assert device.calls == []
    assert len(calls) == 1
    assert calls[0]["initial_soc"] == 20
    assert calls[0]["target_soc"] == 80


@pytest.mark.parametrize("readings", [[80], [74, 79, 80], [None, None, 80], [None, None, None]])
def test_resume_does_not_apply_forced_start(tmp_path, readings):
    device = Device(readings)
    _monitor_partial_forced_and_stop(plan_file(tmp_path), clock=Clock(), device_port=device,
                                    charge_rate_info={"percent_per_hour": 30}, resume_only=True)
    assert device.calls == ["standby"]


def test_resume_reads_exact_immutable_version(tmp_path, monkeypatch):
    path = plan_file(tmp_path)
    plan = PublishedPlan.from_bytes(path.read_bytes(), target_date="2099-01-01",
                                    charge_rate_info={"percent_per_hour": 30})
    calls = []
    store = SimpleNamespace(fetch_version=lambda version, **kw: (calls.append(version), plan)[1])
    monkeypatch.setattr(control.cloud_job, "_night_plan_path", lambda: tmp_path / "restored.json")
    device = Device([80])
    control.run_resume(json.dumps({"date": "2099-01-01", "plan_version": plan.version_id}),
                       store=store, clock=Clock(), device_port=device)
    assert calls == [plan.version_id]
    assert device.calls == ["standby"]


@pytest.mark.parametrize("start,expected", [(None, []), ("2099-01-01T02:00:00+09:00", ["standby"])])
def test_earlier_reservation_can_resume_after_start_time_moves_later(tmp_path, monkeypatch, start, expected):
    monkeypatch.setattr(timing, "NIGHT_CHARGE_START", NOW.time())
    clock = SimpleNamespace(now=lambda zone: NOW.replace(hour=2, minute=30))
    path = plan_file(tmp_path, generated_at=NOW.replace(hour=1, minute=30))
    plan = PublishedPlan.from_bytes(path.read_bytes(), target_date="2099-01-01",
                                    charge_rate_info={"percent_per_hour": 30})
    store = SimpleNamespace(fetch_version=lambda version, **kw: plan)
    monkeypatch.setattr(control.cloud_job, "_night_plan_path", lambda: tmp_path / "restored.json")
    device = Device([80])
    payload = {"date": "2099-01-01", "plan_version": plan.version_id, "charge_started_at": start}
    control.run_resume(json.dumps(payload), store=store, clock=clock, device_port=device)
    assert device.calls == expected


def test_fastest_rate_uses_real_csv_reader(tmp_path: Path):
    path = tmp_path / "history.csv"
    path.write_text("年月日,時刻,蓄電残量(SOC)[%],充電電力量[kWh]\n"
                    "2026/12/01,03:00,20,0\n2026/12/01,03:30,35,1.5\n"
                    "2026/12/01,04:00,60,2.5\n2026/12/01,04:30,59,0\n", encoding="utf-8")
    result = measure([path])
    assert result["fastest_percent_per_hour"] == 50
    assert result["minimum_minutes_per_soc_point"] == 1.2
    assert result["sample_count"] == 2


def test_log_rate_never_pairs_different_executions(tmp_path):
    def row(execution, at, soc):
        return {"labels": {"run.googleapis.com/execution_name": execution}, "jsonPayload": {
            "message": "03-monitor-soc", "device_measured_at": at, "soc_percent": soc}}
    path = tmp_path / "logs.json"
    path.write_text(json.dumps([
        row("one", "2099-01-01T03:00:00+09:00", 20),
        row("one", "2099-01-01T03:30:00+09:00", 35),
        row("two", "2099-01-01T03:31:00+09:00", 90),
        row("two", "2099-01-01T04:01:00+09:00", 100),
    ]), encoding="utf-8")
    assert measure_log(path)["fastest_percent_per_hour"] == 30


@pytest.mark.parametrize("hour,minute,expected", [(6, 44, 0), (6, 45, 1), (6, 49, 1), (6, 50, 0), (7, 0, 0)])
def test_independent_deadline_guard_never_starts_forced_or_crosses_07(monkeypatch, hour, minute, expected):
    calls = []
    monkeypatch.setenv("CLOUD_JOB_SLOT", "03")
    monkeypatch.setenv("CHARGE_RESUME_DEADLINE_REQUEST", "true")
    monkeypatch.setattr(control, "install_unknown_write_guard", lambda: None)
    monkeypatch.setattr(control.cloud_job, "_tokyo_now", lambda: NOW.replace(hour=hour, minute=minute))
    monkeypatch.setattr(control.cloud_job, "_run_03_prep_fail_safe_standby", lambda: calls.append("standby"))
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: pytest.fail("deadline guard must not read a plan"))
    assert control.main() == 0
    assert calls == ["standby"] * expected


@pytest.mark.parametrize("minute,expected", [(45, 1), (49, 1), (50, 0), (55, 0)])
def test_late_resume_never_delays_stop_for_plan_or_soc_read(monkeypatch, minute, expected):
    calls = []
    clock = SimpleNamespace(now=lambda zone: NOW.replace(hour=6, minute=minute))
    monkeypatch.setattr(control.cloud_job, "_run_03_prep_fail_safe_standby", lambda: calls.append("standby"))
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: pytest.fail("late resume must not query plans"))
    control.run_resume(json.dumps({"date": "2099-01-01", "plan_version": "a" * 64}), clock=clock)
    assert calls == ["standby"] * expected
