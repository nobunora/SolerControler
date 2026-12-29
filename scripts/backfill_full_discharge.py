"""過去日の「満充電から空までの放電量」を dashboard_daily_metrics に1回だけ書き足す。

計算はローカルの運用データ控え(SQLite)で行い、Firestoreは対象日(約70件)だけを読む。
控えと保存済みの日別放電量が一致しない日は、元データが違うので書かない。既定は確認だけ。
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dashboard.revision_full_check import rewriting_old_sources  # noqa: E402
from app.domain.battery_capacity import full_discharge_by_date  # noqa: E402
from app.parsing.numbers import to_float  # noqa: E402

MAX_DAYS = 400


def measure(database: Path) -> tuple[dict[str, float], dict[str, float]]:
    """控えから、日ごとの満充電→空の放電量と、照合に使う1日の放電量を求める。"""
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in connection.execute(
            "SELECT ts, charge_kwh, discharge_kwh, soc_percent FROM monitoring_samples ORDER BY ts")]
    finally:
        connection.close()
    measured = full_discharge_by_date(rows)
    if len(measured) > MAX_DAYS:
        raise ValueError("more days than expected; no write")
    totals: dict[str, float] = {}
    for row in rows:
        day = str(row["ts"])[:10]
        if day in measured:
            totals[day] = totals.get(day, 0.0) + (to_float(row["discharge_kwh"]) or 0.0)
    return measured, totals


def backfill(client: Any, measured: dict[str, float], totals: dict[str, float], *, apply: bool) -> dict[str, int]:
    collection = client.collection("dashboard_daily_metrics")
    counts: Counter[str] = Counter()
    for snapshot in client.get_all([collection.document(day) for day in sorted(measured)]):
        saved = snapshot.to_dict() or {} if snapshot.exists else {}
        discharge = to_float(saved.get("discharge_kwh"))
        if discharge is None or abs(discharge - totals[snapshot.id]) > 1e-6:
            counts["source_differs"] += 1
            continue
        current = to_float(saved.get("full_discharge_kwh"))
        if current is not None and abs(current - measured[snapshot.id]) <= 1e-9:
            counts["already_saved"] += 1
            continue
        counts["written" if apply else "to_write"] += 1
        if apply:
            # 読んだ後に別の処理が書き換えた文書は上書きしない。
            snapshot.reference.update({"full_discharge_kwh": measured[snapshot.id]},
                                      option=client.write_option(last_update_time=snapshot.update_time))
    return {"measured_days": len(measured), **counts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    from app.operations.firestore import open_firestore

    client = open_firestore()
    measured, totals = measure(args.database)
    # 更新時刻を変えない書込みなので、依頼がないと公開側は古い日付の変化に気付けない。
    # 書く日が残っていなくても依頼する。書込み済みの値が画面に届いていないときは、再実行で直せる。
    with rewriting_old_sources(client, "backfill_full_discharge") if args.apply else nullcontext():
        result = backfill(client, measured, totals, apply=args.apply)
    print(json.dumps({"event": "full_discharge_backfill", "applied": args.apply, **result}))


if __name__ == "__main__":
    main()
