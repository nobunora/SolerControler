from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Iterator

from app.domain.monitoring import MonitoringPoint, validated_soc_percent
from app.parsing.numbers import to_float


# 計画の計算側(energy_plan.workflow._read_rows)が必須とする列と同じ。
REQUIRED_FINANCIAL_COLUMNS = ("買電電力量[kWh]", "売電電力量[kWh]")


def iter_monitoring_points(csv_path: Path) -> Iterator[MonitoringPoint]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        missing_columns = [
            column for column in REQUIRED_FINANCIAL_COLUMNS if column not in (reader.fieldnames or ())
        ]
        if missing_columns:
            # 買電・売電の列がないCSVを保存に使うと、保存済みの値が空で上書きされる。
            # このファイルだけを飛ばして記録し、ほかのCSVの処理は続ける。
            print(json.dumps({
                "event": "monitoring_csv_skipped", "severity": "WARNING",
                "reason_code": "required_columns_missing",
                "missing_columns": missing_columns, "file": csv_path.name,
            }, ensure_ascii=False), flush=True)
            return
        for row in reader:
            date_text = (row.get("年月日") or "").strip()
            time_text = (row.get("時刻") or "").strip()
            if not date_text or not time_text:
                continue
            try:
                timestamp = datetime.strptime(f"{date_text} {time_text}", "%Y/%m/%d %H:%M")
            except ValueError:
                continue
            yield MonitoringPoint(
                timestamp=timestamp,
                pv_kwh=to_float(row.get("発電電力量[kWh]")),
                load_kwh=to_float(row.get("消費電力量[kWh]")),
                sell_kwh=to_float(row.get("売電電力量[kWh]")),
                buy_kwh=to_float(row.get("買電電力量[kWh]")),
                charge_kwh=to_float(row.get("充電電力量[kWh]")),
                discharge_kwh=to_float(row.get("放電電力量[kWh]")),
                soc_percent=validated_soc_percent(row.get("蓄電残量(SOC)[%]")),
            )

