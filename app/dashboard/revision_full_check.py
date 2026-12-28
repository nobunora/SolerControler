"""過去の元データを書き換えるツールが、次の取込みへ全件照合を依頼する。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sys
from typing import Any

from app.dashboard.revision_manifest import timestamp_key
from app.dashboard.revision_reader import RevisionReader

FULL_CHECK_COLLECTION = "dashboard_revision_requests"
FULL_CHECK_DOCUMENT = "full_check"


def request_full_check(client: Any, reason: str) -> None:
    """依頼を残す。失敗しても修復は止めず、定期の全件照合に任せる。"""
    try:
        client.collection(FULL_CHECK_COLLECTION).document(FULL_CHECK_DOCUMENT).set(
            {"reason": reason, "requested_at": datetime.now(timezone.utc).isoformat()}, timeout=4, retry=None)
    except Exception as error:
        # 標準出力はツールの結果として読まれるため、標準エラーへ出す。
        print(json.dumps({"event": "dashboard_revision_full_check_request_failed", "severity": "WARNING",
                          "reason": reason, "error_type": type(error).__name__}), file=sys.stderr, flush=True)


@contextmanager
def rewriting_old_sources(client: Any, reason: str) -> Iterator[None]:
    """書換えの前後で依頼する。途中で取込みが走っても、終了後にもう一度全件を照合させる。"""
    request_full_check(client, reason)
    try:
        yield
    finally:
        request_full_check(client, reason)


def full_check_requested_after(client: Any, reader: RevisionReader, verified_at: str) -> bool:
    reference = client.collection(FULL_CHECK_COLLECTION).document(FULL_CHECK_DOCUMENT)
    for snapshot in reader.documents(client, [reference], ["requested_at"]):
        if snapshot.exists:
            stamp = snapshot.update_time
            rfc3339 = getattr(stamp, "rfc3339", None)
            return timestamp_key(rfc3339() if rfc3339 else stamp.astimezone(timezone.utc).isoformat()) >= timestamp_key(verified_at)
    return False
