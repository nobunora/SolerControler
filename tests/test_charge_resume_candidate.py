"""Deterministic offline boundary tests, not cloud/device acceptance."""
from datetime import datetime, timedelta
from itertools import product
from zoneinfo import ZoneInfo

import pytest

from app.runtime.charge_resume_policy import (
    MonitorState, confirm_stop, handoff_action, reserve_time, resume_step,
)

JST = ZoneInfo("Asia/Tokyo")
START = datetime(2099, 1, 1, 3, tzinfo=JST)
CUTOFF = START.replace(hour=6, minute=45)


def reservation(**changes):
    args = dict(now=START, monitor_cutoff=CUTOFF, plan_version="immutable-v1",
                start_soc=20, target_soc=80, rate_percent_per_hour=30,
                startup_margin_seconds=300)
    args.update(changes)
    return reserve_time(**args)


def step(state=MonitorState(), **changes):
    args = dict(now=START, reservation=reservation(), plan_version="immutable-v1",
                soc=74, charging_confirmed=True, exclusive_execution=True,
                max_soc_failures=3)
    args.update(changes)
    return resume_step(state, **args)


def test_wake_at_98_percent_of_target_not_required_increase():
    planned = reservation()
    assert planned.wake_soc == pytest.approx(78.4)
    assert planned.wake_at == START.replace(hour=4, minute=51, second=48)
    assert planned.target_soc == 80


@pytest.mark.parametrize("initial,target", [(0, 0), (80, 80), (90, 80), (0, 100), (79, 80)])
def test_no_long_wait_for_already_reached_or_small_remaining(initial, target):
    planned = reservation(start_soc=initial, target_soc=target)
    if initial >= target or target - initial == 1:
        assert planned is None
    else:
        assert planned.wake_soc == 98


def test_unreachable_target_wakes_before_cutoff():
    planned = reservation(start_soc=0, target_soc=100, rate_percent_per_hour=10)
    assert planned.wake_at == CUTOFF - timedelta(minutes=5)


@pytest.mark.parametrize("field,value", [
    ("start_soc", -1), ("start_soc", True), ("target_soc", 101),
    ("target_soc", float("nan")), ("rate_percent_per_hour", 0),
    ("rate_percent_per_hour", float("inf")), ("startup_margin_seconds", -1),
    ("plan_version", ""), ("now", START.replace(tzinfo=None)),
])
def test_invalid_inputs_are_not_silently_clamped(field, value):
    with pytest.raises(ValueError):
        reservation(**{field: value})


@pytest.mark.parametrize("now", [START.replace(hour=2), CUTOFF, CUTOFF + timedelta(seconds=1)])
def test_no_new_handoff_outside_start_window(now):
    assert reservation(now=now) is None


@pytest.mark.parametrize("acks", list(product(("confirmed", "failed", "unknown"), repeat=4)))
def test_only_all_confirmed_allows_exit(acks):
    action = handoff_action(start=acks[0], reservation=acks[1], plan_snapshot=acks[2], recovery=acks[3])
    assert (action == "detach") == all(ack == "confirmed" for ack in acks)
    if acks[0] != "confirmed":
        assert action == "reconcile"
    elif action != "detach":
        assert action == "continue_monitoring"


@pytest.mark.parametrize("soc,action", [(60, "poll"), (74, "poll"), (79, "poll"), (80, "stop"), (90, "stop")])
def test_resume_uses_original_target_not_90_percent(soc, action):
    assert step(soc=soc)[0] == action


def test_transient_soc_failure_resets_and_three_failures_stop():
    state = MonitorState()
    for soc, expected, failures in [(None, "poll", 1), (60, "poll", 0),
                                    (None, "poll", 1), (None, "poll", 2), (None, "stop", 3)]:
        action, state = step(state, soc=soc)
        assert action == expected
        assert state.failures == failures


@pytest.mark.parametrize("now,expected", [
    (CUTOFF - timedelta(seconds=1), "poll"), (CUTOFF, "stop"),
    (CUTOFF.replace(minute=49, second=59), "stop"),
    (CUTOFF.replace(minute=50), "expired"),
    (CUTOFF.replace(minute=55), "expired"),
    (CUTOFF.replace(hour=7, minute=0), "expired"),
    (START + timedelta(days=1), "expired"),
])
def test_time_fences(now, expected):
    assert step(now=now)[0] == expected


@pytest.mark.parametrize("change", [dict(plan_version="other"), dict(exclusive_execution=False),
                                    dict(charging_confirmed=False)])
def test_duplicate_changed_plan_or_manual_mode_requires_reconciliation(change):
    assert step(**change)[0] == "reconcile"


@pytest.mark.parametrize("readback", ["confirmed", "failed", "unknown"])
def test_stop_is_not_complete_without_readback_and_not_blindly_repeated(readback):
    _, pending = step(soc=80)
    state = confirm_stop(pending, readback=readback)
    assert state.finished == (readback == "confirmed")
    assert step(state, soc=80)[0] == ("finished" if state.finished else "reconcile")


def test_model_grid_wakes_before_nominal_98_percent_without_target_change():
    checked = 0
    for start, target, rate in product(range(0, 101, 10), range(0, 101, 10), (10, 30, 50)):
        planned = reservation(start_soc=start, target_soc=target, rate_percent_per_hour=rate)
        if planned is not None:
            checked += 1
            elapsed_hours = (planned.wake_at - START).total_seconds() / 3600
            assert START < planned.wake_at < CUTOFF
            assert start + elapsed_hours * rate < 0.98 * target
            assert planned.target_soc == target
    assert checked == 165


def test_faster_than_estimate_demonstrates_no_physical_stop_guarantee():
    planned = reservation(rate_percent_per_hour=30)
    elapsed = (planned.wake_at - START).total_seconds() / 3600
    assert 20 + elapsed * 50 > planned.target_soc


def test_explicit_faster_rate_wakes_earlier():
    planned = reservation(rate_percent_per_hour=50)
    assert planned.wake_at == START.replace(hour=4, minute=5, second=4)
    assert planned.monitor_cutoff == CUTOFF
    assert planned.wake_at < START + timedelta(hours=(80 - 20) / 50)


def test_utc_input_and_month_boundary_keep_tokyo_night():
    from datetime import timezone

    start = START.replace(month=2)
    planned = reservation(now=start.astimezone(timezone.utc), monitor_cutoff=start.replace(hour=6, minute=45))
    assert planned.wake_at == start.replace(hour=4, minute=51, second=48)
    assert planned.monitor_cutoff == start.replace(hour=6, minute=45)


@pytest.mark.parametrize("soc", [-1, 101, float("nan"), float("inf"), True])
def test_bad_soc_never_becomes_a_stop_measurement(soc):
    with pytest.raises(ValueError):
        step(soc=soc)


@pytest.mark.parametrize("minute", [44, 50, 55])
def test_io_deadline_cannot_replace_monitor_deadline(minute):
    with pytest.raises(ValueError, match="monitor boundary"):
        reservation(monitor_cutoff=CUTOFF.replace(minute=minute))


@pytest.mark.parametrize("values", [[60, 79, 80], [None, 60, None, 80], [None, None, None]])
def test_resume_decisions_match_existing_monitor_stop_trace(tmp_path, monkeypatch, values):
    import json

    from app.runtime import cloud_job
    from app.runtime.soc_reading import SocReading

    class Clock:
        at = START

        def now(self, _zone):
            return self.at

        def sleep(self, seconds):
            self.at += timedelta(seconds=seconds)

    class Device:
        def __init__(self):
            self.readings = iter([20, *values])
            self.calls = []

        def read_soc(self, _paths):
            return SocReading(next(self.readings), "offline-fake", None, START, START)

        def apply_profile(self, *, profile, **_kwargs):
            self.calls.append(profile)

    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"forecast": {"date": "2099-01-01"}, "result": {
        "target_soc_7_percent": 80, "required_night_charge_kwh": 6,
        "effective_capacity_kwh": 10}}), encoding="utf-8")
    monkeypatch.setenv("ADJUST03_MAX_CONSECUTIVE_SOC_FAILURES", "3")
    device = Device()
    cloud_job._monitor_partial_forced_and_stop(
        path, clock=Clock(), device_port=device, charge_rate_info={"percent_per_hour": 30})
    state = MonitorState()
    candidate_modes = ["forced"]  # The start worker's existing responsibility.
    for soc in values:
        action, state = step(state, soc=soc)
        if action == "stop":
            candidate_modes.append("standby")
    assert candidate_modes == device.calls == ["forced", "standby"]
