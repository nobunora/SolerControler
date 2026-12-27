"""SOC判断フィードバックのFirestore書込み。

2026-08-30の役割分離(badd209)から呼出し元がない。戻すかどうかは利用者が検討中のため残す。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.energy_plan.decision_feedback import build_soc_decision_feedback


FirestoreOpener = Callable[[], Any | None]


def persist_previous_day_soc_feedback(
    *, target_date: str, csv_paths: list[Path], open_firestore: FirestoreOpener
) -> bool:
    enabled = os.getenv("SOC_DECISION_FEEDBACK_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return False
    client = open_firestore()
    if client is None:
        return False
    try:
        previous_date = (datetime.fromisoformat(target_date).date() - timedelta(days=1)).isoformat()
    except ValueError:
        print(f"[cloud_job_runner] SOC feedback skipped: invalid target_date={target_date}", flush=True)
        return False
    try:
        snapshot = client.collection("night_charge_plans").document(previous_date).get()
        if not snapshot.exists:
            print(f"[cloud_job_runner] SOC feedback skipped: previous plan missing date={previous_date}", flush=True)
            return False
        data = snapshot.to_dict() or {}
        plan_text = str(data.get("plan_json") or "").strip()
        plan = json.loads(plan_text) if plan_text else data
        feedback = build_soc_decision_feedback(
            plan=plan,
            csv_paths=csv_paths,
            target_date=previous_date,
            created_at=datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        if not feedback:
            print(f"[cloud_job_runner] SOC feedback skipped: insufficient actual data date={previous_date}", flush=True)
            return False
        client.collection("soc_decision_feedback").document(previous_date).set(feedback, merge=True)
        print(
            "[cloud_job_runner] persisted SOC decision feedback "
            f"date={previous_date} best={feedback.get('best_target_soc_percent')}%",
            flush=True,
        )
        return True
    except Exception as exc:
        print(f"[cloud_job_runner] SOC feedback persistence failed: {exc}", flush=True)
        return False
