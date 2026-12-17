"""Bounded, optional Cloud Tasks handoff inside the existing 03 owner window."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from app.runtime.charge_resume_policy import (
    FIRST_NIGHT_CHECK_SECONDS, MIN_HANDOFF_SECONDS, WAKE_SOC_FRACTION, adaptive_night_duration, reserve_time,
)
from app.runtime.night_soc_time_contract import FORCED_MONITOR_CUTOFF
from app.runtime import night_soc_time_contract as timing


def dispatch_resume(
    *, now: datetime, initial_soc: float, target_soc: float, plan_version: str,
    queue: str, job: str, service_account: str, fastest_rate: float,
    margin_seconds: float, session: Any = None,
    reference_at: datetime | None = None,
    charge_started_at: datetime | None = None, charge_start_soc: float | None = None,
) -> bool:
    """Detach only after the primary task is confirmed and a fixed guard is configured.

    Creation failures/unknown outcomes retain the existing monitor. Any task
    already created can only resume monitoring: it must never force-start.
    The legacy fastest_rate parameter also accepts the adaptive projection's
    equivalent rate; it is not a physical fastest-rate assertion.
    """
    cutoff = now.replace(hour=FORCED_MONITOR_CUTOFF.hour, minute=FORCED_MONITOR_CUTOFF.minute,
                         second=0, microsecond=0)
    if reference_at is not None and reference_at.utcoffset() is None:
        return False
    reference = now if reference_at is None else reference_at.astimezone(now.tzinfo)
    if reference > now or reference.date() != now.date():
        return False
    reservation = reserve_time(now=reference, monitor_cutoff=cutoff, plan_version=plan_version,
                               start_soc=initial_soc, target_soc=target_soc,
                               rate_percent_per_hour=fastest_rate, startup_margin_seconds=margin_seconds)
    latest_wake = cutoff - timedelta(minutes=5)
    if reservation is None or latest_wake <= now + timedelta(seconds=margin_seconds):
        return False
    if (reservation.wake_at - now).total_seconds() <= MIN_HANDOFF_SECONDS:
        return False
    if not (queue.startswith("projects/") and "/locations/" in queue and "/queues/" in queue
            and job.startswith("projects/") and "/locations/" in job and "/jobs/" in job
            and service_account.endswith(".iam.gserviceaccount.com")):
        raise ValueError("invalid charge resume resources")
    if session is None:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        session = cast(Any, AuthorizedSession)(credentials, refresh_timeout=5)
    at = min(reservation.wake_at, latest_wake)
    payload = json.dumps({"date": now.date().isoformat(), "plan_version": plan_version,
                          "charge_started_at": (charge_started_at or reference).isoformat(),
                          "charge_start_soc": initial_soc if charge_start_soc is None else charge_start_soc}, separators=(",", ":"))
    run_body = {"overrides": {"containerOverrides": [{"env": [
        {"name": "CHARGE_RESUME_REQUEST", "value": payload}]}]}}
    encoded = base64.b64encode(json.dumps(run_body).encode()).decode()
    identity = hashlib.sha256(f"{plan_version}:{now.isoformat()}".encode()).hexdigest()
    name = queue + "/tasks/charge-" + identity
    task = {"name": name, "scheduleTime": at.astimezone(timezone.utc).isoformat(),
            "httpRequest": {"httpMethod": "POST", "url": "https://run.googleapis.com/v2/" + job + ":run",
                            "headers": {"Content-Type": "application/json"}, "body": encoded,
                            "oauthToken": {"serviceAccountEmail": service_account,
                                           "scope": "https://www.googleapis.com/auth/cloud-platform"}}}
    response = session.post("https://cloudtasks.googleapis.com/v2/" + queue + "/tasks",
                            json={"task": task}, timeout=(3, 5), max_allowed_time=5)
    # A conflict or timeout is not evidence that this newly requested handoff
    # exists and will execute. In those cases the original worker stays alive.
    if response.status_code not in (200, 201) or response.json().get("name") != name:
        print(json.dumps({"message": "03-monitor-handoff-fallback", "reason": "task_not_confirmed",
                          "http_status": response.status_code, "action": "continue_existing_monitor"}), flush=True)
        return False
    print(json.dumps({"message": "03-monitor-handoff", "plan_version": plan_version,
                      "wake_at": at.isoformat(), "deadline_guard_at": cutoff.isoformat(),
                      "equivalent_projection_rate_percent_per_hour": fastest_rate,
                      "wake_soc_fraction": WAKE_SOC_FRACTION, "margin_seconds": margin_seconds,
                      "charge_started_at": (charge_started_at or reference).isoformat(),
                      "charge_start_soc": initial_soc if charge_start_soc is None else charge_start_soc}), flush=True)
    return True


def dispatch_from_env(*, now: datetime, initial_soc: float, target_soc: float, plan_version: str,
                      reference_at: datetime | None = None, charge_started_at: str | None = None,
                      charge_start_soc: float | None = None) -> bool:
    queue = os.getenv("CHARGE_RESUME_QUEUE", "")
    if not queue:
        return False
    try:
        if os.getenv("CHARGE_RESUME_DEADLINE_GUARD") != "configured":
            raise ValueError("independent deadline guard is not configured")
        evidence = json.loads(os.environ["CHARGE_RESUME_NIGHT_CURVES_JSON"])
        if evidence.get("schema_version") != 1:
            raise ValueError("unsupported night-curve evidence")
        if reference_at is not None and reference_at.utcoffset() is None:
            raise ValueError("aware SOC timestamp required")
        reference = reference_at.astimezone(now.tzinfo) if reference_at else now
        origin = datetime.fromisoformat(charge_started_at) if charge_started_at else reference
        if origin.utcoffset() is None:
            raise ValueError("invalid charge origin")
        origin = origin.astimezone(now.tzinfo)
        if origin.date() != now.date() or (charge_started_at is None and origin.time() < timing.NIGHT_CHARGE_START):
            raise ValueError("invalid charge origin")
        start_soc = initial_soc if charge_start_soc is None else charge_start_soc
        elapsed = (reference - origin).total_seconds()
        duration = adaptive_night_duration(evidence.get("curves"), start_soc=start_soc,
            current_soc=initial_soc, target_soc=target_soc, elapsed_seconds=elapsed)
        margin = float(os.getenv("CHARGE_RESUME_MARGIN_SECONDS", "300"))
        if elapsed == 0:
            duration = min(duration, FIRST_NIGHT_CHECK_SECONDS + margin)
        if duration <= margin:
            return False
        rate = (target_soc * WAKE_SOC_FRACTION - initial_soc) * 3600 / duration
        if not math.isfinite(rate) or rate <= 0 or not math.isfinite(margin) or margin < 300:
            raise ValueError("invalid measured rate or startup margin")
        return dispatch_resume(now=now, initial_soc=initial_soc, target_soc=target_soc,
                               plan_version=plan_version, queue=queue,
                               job=os.environ["CHARGE_RESUME_JOB_RESOURCE"],
                               service_account=os.environ["CHARGE_RESUME_TASK_SERVICE_ACCOUNT"],
                               fastest_rate=rate, margin_seconds=margin, reference_at=reference,
                               charge_started_at=origin, charge_start_soc=start_soc)
    except Exception as exc:
        print(json.dumps({"message": "03-monitor-handoff-fallback", "error_type": type(exc).__name__,
                          "action": "continue_existing_monitor"}), flush=True)
        return False
