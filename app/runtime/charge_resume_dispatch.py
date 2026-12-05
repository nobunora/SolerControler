"""Bounded, optional Cloud Tasks handoff inside the existing 03 owner window."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from app.runtime.charge_resume_policy import fastest_night_rate, reserve_time
from app.runtime.night_soc_time_contract import FORCED_MONITOR_CUTOFF


def dispatch_resume(
    *, now: datetime, initial_soc: float, target_soc: float, plan_version: str,
    queue: str, job: str, service_account: str, fastest_rate: float,
    margin_seconds: float, session: Any = None,
    reference_at: datetime | None = None,
) -> bool:
    """Detach only after the primary task is confirmed and a fixed guard is configured.

    Creation failures/unknown outcomes retain the existing monitor. Any task
    already created can only resume monitoring: it must never force-start.
    """
    cutoff = now.replace(hour=FORCED_MONITOR_CUTOFF.hour, minute=FORCED_MONITOR_CUTOFF.minute,
                         second=0, microsecond=0)
    reference = now if reference_at is None else reference_at
    if reference > now or reference.date() != now.date():
        return False
    reservation = reserve_time(now=reference, monitor_cutoff=cutoff, plan_version=plan_version,
                               start_soc=initial_soc, target_soc=target_soc,
                               rate_percent_per_hour=fastest_rate, startup_margin_seconds=margin_seconds)
    latest_wake = cutoff - timedelta(minutes=5)
    if reservation is None or latest_wake <= now + timedelta(seconds=margin_seconds):
        return False
    if (reservation.wake_at - now).total_seconds() <= 60:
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
    payload = json.dumps({"date": now.date().isoformat(), "plan_version": plan_version}, separators=(",", ":"))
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
                      "fastest_rate_percent_per_hour": fastest_rate, "margin_seconds": margin_seconds}), flush=True)
    return True


def dispatch_from_env(*, now: datetime, initial_soc: float, target_soc: float, plan_version: str,
                      reference_at: datetime | None = None) -> bool:
    queue = os.getenv("CHARGE_RESUME_QUEUE", "")
    if not queue:
        return False
    try:
        if os.getenv("CHARGE_RESUME_DEADLINE_GUARD") != "configured":
            raise ValueError("independent deadline guard is not configured")
        evidence = json.loads(os.environ["CHARGE_RESUME_NIGHT_CURVES_JSON"])
        if evidence.get("schema_version") != 1:
            raise ValueError("unsupported night-curve evidence")
        rate = fastest_night_rate(evidence.get("curves"), start_soc=initial_soc, target_soc=target_soc)
        margin = float(os.getenv("CHARGE_RESUME_MARGIN_SECONDS", "300"))
        if not math.isfinite(rate) or rate <= 0 or not math.isfinite(margin) or margin < 300:
            raise ValueError("invalid measured rate or startup margin")
        return dispatch_resume(now=now, initial_soc=initial_soc, target_soc=target_soc,
                               plan_version=plan_version, queue=queue,
                               job=os.environ["CHARGE_RESUME_JOB_RESOURCE"],
                               service_account=os.environ["CHARGE_RESUME_TASK_SERVICE_ACCOUNT"],
                               fastest_rate=rate, margin_seconds=margin, reference_at=reference_at)
    except Exception as exc:
        print(json.dumps({"message": "03-monitor-handoff-fallback", "error_type": type(exc).__name__,
                          "action": "continue_existing_monitor"}), flush=True)
        return False
