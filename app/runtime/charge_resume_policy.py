"""Reservation timing and offline resume decisions, with no I/O.

Confirmations and exclusive execution must be supplied
by real adapters before this policy can authorize a production handoff.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from app.runtime import night_soc_time_contract as timing
from app.runtime.night_soc_time_contract import (
    may_start_final_standby,
    must_stop_forced_monitoring,
)

Ack = Literal["confirmed", "failed", "unknown"]
Action = Literal["poll", "stop", "expired", "reconcile", "finished"]
WAKE_SOC_FRACTION = 0.98
NIGHT_SIGMA_MARGIN = 0.5
NIGHT_PROGRESS_BANDWIDTH_SECONDS = 2400
FIRST_NIGHT_CHECK_SECONDS = 3600
MIN_HANDOFF_SECONDS = 120


def night_curve_limit_seconds() -> int:
    window = timing.minutes_of_day(timing.FORCED_MONITOR_CUTOFF) - timing.minutes_of_day(timing.NIGHT_CHARGE_START)
    return max(14400, window * 60 + 900)


def _finite(value: float, name: str, low: float, high: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"invalid {name}")


def _aware(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return value.astimezone(ZoneInfo("Asia/Tokyo"))


@dataclass(frozen=True)
class Reservation:
    plan_version: str
    start_soc: float
    target_soc: float
    wake_soc: float
    wake_at: datetime
    monitor_cutoff: datetime


def reserve_time(
    *, now: datetime, monitor_cutoff: datetime, plan_version: str,
    start_soc: float, target_soc: float, rate_percent_per_hour: float,
    startup_margin_seconds: float,
) -> Reservation | None:
    """Return None when continued in-process monitoring is preferable.

    Rate and margin are explicit assumptions, not a physical upper-bound proof.
    Verify the supplied monitor boundary with the production predicate. The
    external-I/O deadline is later and must not be used as a monitor deadline.
    """
    now, cutoff = _aware(now), _aware(monitor_cutoff)
    if (not must_stop_forced_monitoring(cutoff)
            or must_stop_forced_monitoring(cutoff - timedelta(microseconds=1))):
        raise ValueError("monitor cutoff must match the production monitor boundary")
    _finite(start_soc, "start SOC", 0, 100)
    _finite(target_soc, "target SOC", 0, 100)
    _finite(rate_percent_per_hour, "rate", math.nextafter(0.0, 1.0), 10000)
    _finite(startup_margin_seconds, "margin", 0, 86400)
    if not plan_version.strip():
        raise ValueError("immutable plan version required")
    if now.date() != cutoff.date() or cutoff <= now:
        return None
    if target_soc <= start_soc:
        return None
    wake_soc = WAKE_SOC_FRACTION * target_soc
    if wake_soc <= start_soc:
        return None
    # Clamp to before cutoff, also when the target cannot be reached that night.
    available = (cutoff - now).total_seconds()
    predicted = (wake_soc - start_soc) / rate_percent_per_hour * 3600
    delay = math.floor(min(predicted, available) - startup_margin_seconds)
    if delay <= 0:
        return None
    return Reservation(plan_version, start_soc, target_soc, wake_soc,
                       now + timedelta(seconds=delay), cutoff)


def validate_night_curves(curves: object) -> list[list[tuple[float, float]]]:
    if not isinstance(curves, list) or not 1 <= len(curves) <= 31:
        raise ValueError("bounded night curves required")
    result = []
    for curve in curves:
        if not isinstance(curve, list) or not 2 <= len(curve) <= 256:
            raise ValueError("invalid night curve")
        points: list[tuple[float, float]] = []
        for point in curve:
            if not isinstance(point, list) or len(point) != 2:
                raise ValueError("invalid night point")
            seconds, soc = point
            _finite(seconds, "curve seconds", 0, night_curve_limit_seconds())
            _finite(soc, "curve SOC", 0, 100)
            if points and (seconds <= points[-1][0] or soc < points[-1][1]):
                raise ValueError("non-monotone night curve")
            points.append((seconds, soc))
        result.append(points)
    return result


def adaptive_night_duration(
    curves: object, *, start_soc: float, current_soc: float, target_soc: float, elapsed_seconds: float,
) -> float:
    """Conditional mean minus uncertainty, selected by held-out runtime search.

    Weight nights whose progress resembles this night's measured SOC/time.
    A sparse checkpoint may re-park the job; the final job still monitors the
    original target. Missing coverage never permits extrapolation or a handoff.
    """
    _finite(start_soc, "start SOC", 0, 100)
    _finite(current_soc, "current SOC", 0, 100)
    _finite(target_soc, "target SOC", 0, 100)
    _finite(elapsed_seconds, "elapsed seconds", 0, night_curve_limit_seconds())
    goal = target_soc * WAKE_SOC_FRACTION
    if not start_soc <= current_soc < goal:
        raise ValueError("night curves do not support a handoff")
    samples = []
    for points in validate_night_curves(curves):
        if not points[0][1] <= start_soc <= current_soc < goal <= points[-1][1]:
            continue

        def crossing(level: float, *, last: bool) -> float:
            exact = [seconds for seconds, soc in points if soc == level]
            if exact:
                return max(exact) if last else min(exact)
            for (t0, s0), (t1, s1) in zip(points, points[1:]):
                if s0 < level < s1:
                    return t0 + (t1 - t0) * (level - s0) / (s1 - s0)
            raise ValueError("curve does not cover SOC")

        past_duration = crossing(current_soc, last=True) - crossing(start_soc, last=True)
        duration = crossing(goal, last=False) - crossing(current_soc, last=True)
        if duration > 0:
            error = (past_duration - elapsed_seconds) / NIGHT_PROGRESS_BANDWIDTH_SECONDS
            weight = max(0.02, math.exp(-0.5 * min(error * error, 100)))
            samples.append((duration, weight))
    if len(samples) < 2:
        raise ValueError("two complete night paths must cover requested SOC")
    total_weight = sum(weight for _, weight in samples)
    mean = sum(duration * weight for duration, weight in samples) / total_weight
    variance = sum(weight * (duration - mean) ** 2 for duration, weight in samples) / total_weight
    return max(0.0, mean - NIGHT_SIGMA_MARGIN * math.sqrt(variance))


def handoff_action(
    *, start: Ack, reservation: Ack, plan_snapshot: Ack, recovery: Ack,
) -> Literal["detach", "continue_monitoring", "reconcile"]:
    """Unknown start results require read-back; never authorize a blind restart."""
    statuses = (start, reservation, plan_snapshot, recovery)
    if any(status not in {"confirmed", "failed", "unknown"} for status in statuses):
        raise ValueError("invalid acknowledgement")
    if start != "confirmed":
        return "reconcile"
    if all(status == "confirmed" for status in statuses):
        return "detach"
    return "continue_monitoring"


@dataclass(frozen=True)
class MonitorState:
    failures: int = 0
    stop_requested: bool = False
    finished: bool = False


def resume_step(
    state: MonitorState, *, now: datetime, reservation: Reservation,
    plan_version: str, soc: float | None, charging_confirmed: bool,
    exclusive_execution: bool, max_soc_failures: int,
) -> tuple[Action, MonitorState]:
    """Decide one step; SOC must already pass the production freshness checks.

    There is deliberately no forced-start action. A stop request is not a
    confirmed stop: call confirm_stop only after successful device read-back.
    """
    now = _aware(now)
    if max_soc_failures < 1:
        raise ValueError("positive SOC failure limit required")
    if state.finished:
        return "finished", state
    if now.date() != _aware(reservation.monitor_cutoff).date():
        return "expired", state
    if not may_start_final_standby(now):
        return "expired", state
    if plan_version != reservation.plan_version or not exclusive_execution:
        return "reconcile", state
    if state.stop_requested:
        return "reconcile", state
    # Deadline takes priority over missing SOC and charging-mode confirmation.
    if now >= reservation.monitor_cutoff or must_stop_forced_monitoring(now):
        return "stop", MonitorState(state.failures, stop_requested=True)
    if not charging_confirmed:
        return "reconcile", state
    if soc is not None:
        _finite(soc, "SOC", 0, 100)
    failures = state.failures + 1 if soc is None else 0
    if (soc is not None and soc >= reservation.target_soc) or failures >= max_soc_failures:
        return "stop", MonitorState(failures, stop_requested=True)
    return "poll", MonitorState(failures)


def confirm_stop(state: MonitorState, *, readback: Ack) -> MonitorState:
    if readback not in {"confirmed", "failed", "unknown"}:
        raise ValueError("invalid acknowledgement")
    if not state.stop_requested:
        raise ValueError("stop was not requested")
    return MonitorState(state.failures, stop_requested=True, finished=readback == "confirmed")
