from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.runtime import cloud_job
from app.runtime.soc_reading import SocReading
from app.separated_runtime import control, planner
from app.separated_runtime.plan import PublishedPlan
from app.separated_runtime.plan_store import FirestorePlanStore

JST = ZoneInfo("Asia/Tokyo")
RATE = {"percent_per_hour": 20.0, "source": "saved-csv"}


def raw_plan(target=80, day="2099-01-01", generated="2098-12-31T17:30:00Z"):
    return json.dumps({"forecast": {"date": day, "hourly_weather": [{"hour": 10, "pv": 1.25}]},
                       "generated_at": generated,
                       "result": {"target_soc_7_percent": target, "required_night_charge_kwh": 7.2,
                                  "effective_capacity_kwh": 10}}, ensure_ascii=False, indent=2).encode()


class Clock:
    def __init__(self, at=None):
        self.at = at or datetime(2099, 1, 1, 3, tzinfo=JST)

    def now(self, _zone):
        return self.at

    def sleep(self, seconds):
        self.at += timedelta(seconds=seconds)


class Device:
    def __init__(self, values):
        self.values = iter(values)
        self.events = []

    def read_soc(self, _paths):
        value = next(self.values)
        self.events.append(("soc", value))
        return SocReading(value, "fake", None, None)

    def apply_profile(self, *, profile, dynamic_forced_profile, label):
        self.events.append(("mode", profile, dynamic_forced_profile))


def test_handoff_keeps_exact_plan_bytes_and_values(tmp_path):
    raw = raw_plan()
    plan = PublishedPlan.from_bytes(raw, target_date="2099-01-01", charge_rate_info=RATE)
    decoded = PublishedPlan.from_document(json.loads(json.dumps(plan.to_document())), target_date="2099-01-01")
    path = tmp_path / "plan.json"
    decoded.restore(path)
    assert path.read_bytes() == raw
    assert decoded.sha256 == hashlib.sha256(raw).hexdigest()
    assert json.loads(decoded.raw_json)["result"] == json.loads(raw)["result"]


@pytest.mark.parametrize("value", [None, True, float("nan"), float("inf"), -1, 101])
def test_invalid_target_never_becomes_zero(value):
    with pytest.raises((ValueError, TypeError)):
        PublishedPlan.from_bytes(raw_plan(value), target_date="2099-01-01", charge_rate_info=RATE)


def test_stale_or_corrupt_handoff_is_rejected():
    plan = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE)
    with pytest.raises(ValueError, match="stale"):
        PublishedPlan.from_document(plan.to_document(), target_date="2099-01-02")
    document = plan.to_document()
    document["raw_json"] = document["raw_json"].replace("1.25", "9.25")
    with pytest.raises(ValueError, match="checksum"):
        PublishedPlan.from_document(document, target_date="2099-01-01")


@pytest.mark.parametrize("target,values", [(0, [0]), (30, [0, 30]), (80, [79, 80]),
                                         (100, [93, 99, 100]), (94, [20, 60, 94]),
                                         (80, [20, None, 30, 80]), (80, [20, None, None, None])])
def test_new_worker_has_same_monitor_trace_as_legacy(tmp_path, monkeypatch, target, values):
    raw = raw_plan(target)
    plan = PublishedPlan.from_bytes(raw, target_date="2099-01-01", charge_rate_info=RATE)
    old_path = tmp_path / "old.json"
    old_path.write_bytes(raw)
    old = Device(values)
    monkeypatch.setattr(cloud_job, "estimate_forced_charge_rate_percent_per_hour", lambda _paths: RATE)
    cloud_job._monitor_partial_forced_and_stop(old_path, clock=Clock(), device_port=old)
    new = Device(values)
    monkeypatch.setattr(cloud_job, "_night_plan_path", lambda: tmp_path / "new.json")
    control.run_slot("03", store=SimpleNamespace(fetch=lambda *a, **kw: plan), clock=Clock(), device_port=new)
    assert new.events == old.events
    assert (tmp_path / "new.json").read_bytes() == raw


@pytest.mark.parametrize("slot,expected", [("23", "standby"), ("07", "green")])
def test_23_and_07_never_acquire_a_plan_or_depend_on_database(monkeypatch, slot, expected):
    calls = []
    monkeypatch.setattr(cloud_job, "_run_settings_profile_with_retry", lambda **kw: calls.append(kw))
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: pytest.fail("database must not be opened"))
    control.run_slot(slot)
    assert len(calls) == 1 and calls[0]["profile"] == expected


def test_missing_plan_attempts_standby_and_does_not_force(monkeypatch):
    calls = []
    monkeypatch.setattr(cloud_job, "_run_03_prep_fail_safe_standby", lambda: calls.append("standby"))
    monkeypatch.setattr(cloud_job, "_monitor_partial_forced_and_stop", lambda *a, **kw: pytest.fail("no plan"))
    def missing(*args, **kwargs):
        raise RuntimeError("missing")
    with pytest.raises(RuntimeError, match="missing"):
        control.run_slot("03", store=SimpleNamespace(fetch=missing), clock=Clock())
    assert calls == ["standby"]


def test_fetch_cannot_cross_03_hard_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(cloud_job, "_run_03_prep_fail_safe_standby", lambda: calls.append("standby"))
    store = SimpleNamespace(fetch=lambda *a, **kw: pytest.fail("must not start a late request"))
    with pytest.raises(RuntimeError, match="time budget"):
        control.run_slot("03", store=store, clock=Clock(datetime(2099, 1, 1, 6, 54, tzinfo=JST)))
    assert calls == ["standby"]


def response(status, document=None):
    return SimpleNamespace(status_code=status, json=lambda: document or {})


def stored(plan, update_time="2098-12-31T17:30:00Z"):
    return {"fields": {"payload": {"stringValue": json.dumps(plan.to_document())}}, "updateTime": update_time}


def store_with_session(monkeypatch, session):
    monkeypatch.setenv("FIRESTORE_PROJECT_ID", "unit-test")
    return FirestorePlanStore(session=session)


def test_publication_is_atomic_and_protects_the_adopted_version(monkeypatch):
    plan = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE)
    posts = []
    session = SimpleNamespace(get=lambda *a, **kw: response(404),
                              post=lambda *a, **kw: posts.append(kw) or response(200))
    store_with_session(monkeypatch, session).publish(plan)
    writes = posts[0]["json"]["writes"]
    assert len(writes) == 2
    assert writes[0]["update"]["fields"] == writes[1]["update"]["fields"]
    assert writes[1]["currentDocument"] == {"exists": False}


def test_delayed_older_publication_does_not_replace_a_newer_plan(monkeypatch):
    old = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE)
    new = PublishedPlan.from_bytes(raw_plan(generated="2098-12-31T18:00:00Z"), target_date="2099-01-01", charge_rate_info=RATE)
    session = SimpleNamespace(get=lambda *a, **kw: response(200, stored(new)),
                              post=lambda *a, **kw: pytest.fail("older plan must not be committed"))
    with pytest.raises(ValueError, match="older"):
        store_with_session(monkeypatch, session).publish(old)


def test_concurrent_publication_rechecks_the_pointer(monkeypatch):
    plan = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE)
    replies = iter([response(409), response(200)])
    reads = []
    session = SimpleNamespace(get=lambda *a, **kw: reads.append(1) or response(404), post=lambda *a, **kw: next(replies))
    store_with_session(monkeypatch, session).publish(plan)
    assert len(reads) == 2


def test_planner_reuses_canonical_computation_and_publishes_after_success(tmp_path, monkeypatch):
    path = tmp_path / "night.json"
    path.write_bytes(raw_plan())
    monkeypatch.setenv("KP_NIGHT_PLAN_PATH", str(path))
    calls = []
    def generate(*, target_date):
        assert target_date == "2099-01-01"
        calls.append("canonical-generation")
        return path
    monkeypatch.setattr(planner.forecast_job, "generate_forecast_plan", generate)
    dates = iter(["2099-01-01"])
    monkeypatch.setattr(planner.forecast_job, "_target_date", lambda: next(dates))
    monkeypatch.setattr(planner, "estimate_forced_charge_rate_percent_per_hour", lambda _paths: RATE)
    monkeypatch.setattr(planner, "FirestorePlanStore", lambda: SimpleNamespace(publish=lambda plan: calls.append(plan)))
    monkeypatch.setattr(planner, "open_firestore", lambda: "mock-client")
    monkeypatch.setattr(planner.storage, "Client", lambda: "mock-storage")
    monkeypatch.setattr(planner, "archive_plan_original", lambda *a, **kw: calls.append("immutable") or ({"status": "verified"}, {}))
    monkeypatch.setattr(planner, "project_forecast_plan", lambda *a, **kw: calls.append("forecast-projection"))
    monkeypatch.setattr(planner, "project_plan_read_models", lambda *a, **kw: calls.append("archive-and-latest"))
    monkeypatch.setattr(planner, "project_model_parameters", lambda *a, **kw: calls.append("model-parameters"))
    monkeypatch.setattr(planner, "dashboard_snapshot_prefix", lambda: "test-prefix")
    monkeypatch.setattr(planner, "write_dashboard_snapshots", lambda *a, **kw: calls.append("read-models"))
    assert planner.main() == 0
    assert calls[:2] == ["canonical-generation", "immutable"]
    assert calls[2].raw_json.encode() == path.read_bytes()
    assert calls[3:] == ["forecast-projection", "archive-and-latest", "model-parameters", "read-models"]


def test_control_dependency_list_has_no_scientific_or_backup_packages():
    requirements = Path("requirements-control.txt").read_text()
    assert {line for line in requirements.splitlines() if line and not line.startswith(("#", "-"))} == {
        "requests", "beautifulsoup4", "google-auth"}


@pytest.mark.parametrize("generated", ["2098-12-30T17:30:00Z", "2098-12-31T19:00:00Z"])
def test_stale_and_future_generation_never_reaches_device(monkeypatch, generated):
    plan = PublishedPlan.from_bytes(raw_plan(generated=generated), target_date="2099-01-01", charge_rate_info=RATE)
    monkeypatch.setattr(cloud_job, "_run_03_prep_fail_safe_standby", lambda: None)
    monkeypatch.setattr(cloud_job, "_monitor_partial_forced_and_stop", lambda *a, **kw: pytest.fail("invalid issue time"))
    with pytest.raises(ValueError, match="generation time"):
        control.run_slot("03", store=SimpleNamespace(fetch=lambda *a, **kw: plan), clock=Clock(), device_port=Device([]))


def test_failed_canonical_calculation_does_not_publish(monkeypatch):
    def fail_generation(**_kwargs):
        raise RuntimeError("calculation failed")
    monkeypatch.setattr(planner.forecast_job, "generate_forecast_plan", fail_generation)
    monkeypatch.setattr(planner, "FirestorePlanStore", lambda: pytest.fail("failed calculation must not publish"))
    with pytest.raises(RuntimeError, match="calculation failed"):
        planner.main()


@pytest.mark.parametrize("forced,green,restored,expected", [
    ("passed", "passed", True, 0), ("failed", "passed", True, 1),
    ("passed", "failed", True, 1), ("passed", "passed", False, 1)])
def test_probe_requires_both_physical_proofs_and_restoration(monkeypatch, forced, green, restored, expected):
    plan = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE,
                                   producer_source_revision="a" * 40, inputs_verified=True)
    monkeypatch.setenv("CLOUD_JOB_SLOT", "settings-roundtrip")
    monkeypatch.setattr(control, "install_unknown_write_guard", lambda: None)
    monkeypatch.setattr(cloud_job, "_tokyo_now", lambda: Clock().at)
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: SimpleNamespace(fetch=lambda *a, **kw: plan))
    monkeypatch.setattr(control, "run_settings_roundtrip", lambda: {
        "status": "passed", "forced_proof": forced, "green_proof": green, "restore_verified": restored})
    monkeypatch.setattr("scripts.kpnet_soc_api_probe.run_probe", lambda: {"status": "passed", "soc_percent": 14})
    assert control.main() == expected


@pytest.mark.parametrize("hour,upcoming_exists,expected_day", [
    (6, True, "2099-01-01"), (10, True, "2099-01-02"), (10, False, "2099-01-01")])
def test_release_probe_checks_the_plan_the_new_control_will_use_next(monkeypatch, hour, upcoming_exists, expected_day):
    """日中の配備では、予測が作る翌日の計画を確かめる。なければ当日の計画に戻る。"""
    now = datetime(2099, 1, 1, hour, tzinfo=JST)
    def fetch(day):
        if day == "2099-01-02" and not upcoming_exists:
            raise RuntimeError("published control plan could not be read")
        return PublishedPlan.from_bytes(raw_plan(day=day), target_date=day, charge_rate_info=RATE,
                                        producer_source_revision="a" * 40, inputs_verified=True)
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: SimpleNamespace(fetch=fetch))
    day, plan = control._release_probe_plan(now)
    assert (day, plan.target_date) == (expected_day, expected_day)


def test_release_probe_rejects_an_upcoming_plan_without_calculation_evidence(monkeypatch):
    plan = PublishedPlan.from_bytes(raw_plan(day="2099-01-02"), target_date="2099-01-02", charge_rate_info=RATE)
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: SimpleNamespace(fetch=lambda day: plan))
    with pytest.raises(ValueError, match="calculation evidence"):
        control._release_probe_plan(datetime(2099, 1, 1, 10, tzinfo=JST))


def test_soc_api_failure_prevents_live_probe_device_mutation(monkeypatch):
    plan = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE,
                                   producer_source_revision="a" * 40, inputs_verified=True)
    monkeypatch.setenv("CLOUD_JOB_SLOT", "settings-roundtrip")
    monkeypatch.setattr(control, "install_unknown_write_guard", lambda: None)
    monkeypatch.setattr(cloud_job, "_tokyo_now", lambda: Clock().at)
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: SimpleNamespace(fetch=lambda *a, **kw: plan))
    monkeypatch.setattr(control, "run_settings_roundtrip", lambda: pytest.fail("SOC failure must precede mutation"))
    def unavailable():
        raise RuntimeError("SOC API unavailable")
    monkeypatch.setattr("scripts.kpnet_soc_api_probe.run_probe", unavailable)
    with pytest.raises(RuntimeError, match="SOC API unavailable"):
        control.main()


def test_post_restore_soc_retry_does_not_repeat_device_mutation(monkeypatch):
    from app.kpnet.soc_api import SocApiError
    from app.runtime.soc_reading import SocReading
    from scripts import kpnet_soc_api_probe as probe
    plan = PublishedPlan.from_bytes(raw_plan(), target_date="2099-01-01", charge_rate_info=RATE,
                                   producer_source_revision="a" * 40, inputs_verified=True)
    monkeypatch.setenv("CLOUD_JOB_SLOT", "settings-roundtrip")
    monkeypatch.setattr(control, "install_unknown_write_guard", lambda: None)
    monkeypatch.setattr(cloud_job, "_tokyo_now", lambda: Clock().at)
    monkeypatch.setattr(control, "FirestorePlanStore", lambda: SimpleNamespace(fetch=lambda *a, **kw: plan))
    seconds = [0.0]
    mutations = []
    reads = []
    retry = probe.read_realtime_soc_with_retry
    monkeypatch.setattr(probe.time, "monotonic", lambda: seconds[0])
    def sleep(delay):
        seconds[0] += delay
    monkeypatch.setattr(probe, "read_realtime_soc_with_retry", lambda **kw: retry(sleep=sleep, **kw))
    def physical_roundtrip():
        mutations.append("one_roundtrip")
        return {"status": "passed", "forced_proof": "passed", "green_proof": "passed", "restore_verified": True}
    def read(*, deadline_monotonic):
        reads.append((len(mutations), deadline_monotonic))
        if len(mutations) and len(reads) < 4:
            raise SocApiError("refresh was not accepted")
        return SocReading(14, "realtime", None, Clock().at, Clock().at)
    monkeypatch.setattr(control, "run_settings_roundtrip", physical_roundtrip)
    monkeypatch.setattr(probe, "latest_realtime_soc_reading", read)
    assert control.main() == 0
    assert mutations == ["one_roundtrip"]
    assert reads == [(0, 60), (1, 60), (1, 60), (1, 60)]
    assert seconds[0] == 40
