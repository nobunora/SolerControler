"""使われなくなったFirestoreのデータだけを消す。既定は件数の表示だけ。

対象は次の2つに固定する。ほかのコレクションや項目は指定できない。
1. soc_decision_feedback: 読み書きする処理を2026-12-27に削除した。
2. dashboard_actual_import_runs の publication_resume: 再開に使うのは、保存済みで表示の公開だけが
   失敗した実行の控えだけ。それ以外の控え(1件約60KB)を外す。実行記録そのものは残す。
   --include-checkpoints を付けたときだけ消す。
消す前の内容を artifacts/private/ へ書き出し、読み戻して件数とSHA-256を確かめてから消す。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RETIRED_COLLECTION = "soc_decision_feedback"
RUNS = "dashboard_actual_import_runs"
CHECKPOINT = "publication_resume"
BATCH = 100


def resumable(row: dict[str, Any]) -> bool:
    """この控えが、まだ再開に使われ得るか。実行中は判断せず残す。"""
    return row.get("status") == "running" or (
        row.get("status") == "failed" and row.get("stage") == "display_publication" and row.get("actuals_saved") is True)


def collect(client: Any) -> tuple[list[Any], list[Any]]:
    feedback = list(client.collection(RETIRED_COLLECTION).stream(timeout=30))
    runs = [snapshot for snapshot in client.collection(RUNS).stream(timeout=60)
            if CHECKPOINT in (row := snapshot.to_dict() or {}) and not resumable(row)]
    return feedback, runs


def save_copy(directory: Path, feedback: list[Any], runs: list[Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"retired-firestore-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json.gz"
    raw = json.dumps({RETIRED_COLLECTION: {item.id: item.to_dict() for item in feedback},
                      f"{RUNS}.{CHECKPOINT}": {item.id: (item.to_dict() or {})[CHECKPOINT] for item in runs}},
                     ensure_ascii=False, default=str).encode("utf-8")
    path.write_bytes(gzip.compress(raw))
    saved = gzip.decompress(path.read_bytes())
    content = json.loads(saved)
    if (hashlib.sha256(saved).digest() != hashlib.sha256(raw).digest()
            or len(content[RETIRED_COLLECTION]) != len(feedback) or len(content[f"{RUNS}.{CHECKPOINT}"]) != len(runs)):
        raise ValueError("saved copy does not match; nothing was deleted")
    return path


def prune(client: Any, feedback: list[Any], runs: list[Any], delete_field: Any) -> None:
    changes = [(item, None) for item in feedback] + [(item, {CHECKPOINT: delete_field}) for item in runs]
    for offset in range(0, len(changes), BATCH):
        batch = client.batch()
        for snapshot, update in changes[offset:offset + BATCH]:
            # 確認した後に書き換わった文書は消さない。その場合はまとまりごと失敗し、再実行で続きから消す。
            option = client.write_option(last_update_time=snapshot.update_time)
            if update is None:
                batch.delete(snapshot.reference, option=option)
            else:
                batch.update(snapshot.reference, update, option=option)
        batch.commit(timeout=30)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="控えを保存してから消す")
    parser.add_argument("--include-checkpoints", action="store_true", help="再開に使えない控えも対象にする")
    args = parser.parse_args()
    from google.cloud import firestore
    from app.operations.firestore import open_firestore

    client = open_firestore()
    feedback, runs = collect(client)
    print(json.dumps({"retired_feedback_documents": len(feedback), "unused_checkpoints": len(runs), "apply": args.apply,
                      "include_checkpoints": args.include_checkpoints}))
    if not args.include_checkpoints:
        runs = []
    if not args.apply or not (feedback or runs):
        return 0
    path = save_copy(ROOT / "artifacts" / "private" / "retired_firestore", feedback, runs)
    print(f"copy saved: {path.relative_to(ROOT).as_posix()}")
    prune(client, feedback, runs, firestore.DELETE_FIELD)
    left = collect(client)
    remaining = [*left[0], *(left[1] if args.include_checkpoints else [])]
    print(json.dumps({"remaining_feedback_documents": len(left[0]), "remaining_unused_checkpoints": len(left[1])}))
    return 1 if remaining else 0


if __name__ == "__main__":
    raise SystemExit(main())
