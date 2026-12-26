"""TEPCO明細とSolerControlerの昼夜別の使用量・料金を比べる。シートと保存DBは読み取りだけ行う。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.configuration.billing_period import billing_period_for_target  # noqa: E402
from app.configuration.electricity_tariff import TARIFF_SCHEDULE_ENV, schedule_to_rows  # noqa: E402
from app.dashboard.firestore_repository import _firestore_rows_between  # noqa: E402
from app.operations.firestore import open_firestore  # noqa: E402
from app.operations.tariff_refresh import TARIFF_TAB, schedule_from_bill_details  # noqa: E402
from app.operations.tepco_bill_comparison import (  # noqa: E402
    DAILY_FIELDS, MONTHLY_TAB, bills_from_monthly_sheet, compare_bills, render_report,
)

SHEET_KEY = ROOT / "artifacts" / "private" / "solar-battery-job-sa.drive-key.json"


def read_tabs(key_path: Path) -> tuple[list[list[Any]], list[list[Any]]]:
    """読み取り専用の権限だけを要求し、設定済みのスプレッドシートだけを開く。"""
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    credentials = Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
        str(key_path), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    ranges = service.spreadsheets().values().batchGet(
        spreadsheetId=os.environ["SHEETS_SPREADSHEET_ID"], ranges=[f"'{MONTHLY_TAB}'!A1:AZ1000", f"'{TARIFF_TAB}'!A1:H5000"],
        valueRenderOption="UNFORMATTED_VALUE",
    ).execute()["valueRanges"]
    return ranges[0].get("values", []), ranges[1].get("values", [])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warn-percent", type=float, default=2.0, help="この割合を超える差を要確認とする")
    parser.add_argument("--sheet-key", type=Path, default=SHEET_KEY)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "artifacts" / "tepco_bill_comparison")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    monthly, details = read_tabs(args.sheet_key)
    bills = bills_from_monthly_sheet(monthly)
    if not bills:
        raise ValueError("TEPCO monthly sheet has no complete bill")
    # 画面と同じく、シートの単価で料金を計算する。
    os.environ[TARIFF_SCHEDULE_ENV] = json.dumps(schedule_to_rows(schedule_from_bill_details(details)[0]))
    daily = _firestore_rows_between(open_firestore(), collection_name="dashboard_daily_metrics",
                                    start_date=bills[0].start, end_date_iso=bills[-1].end, fields=DAILY_FIELDS)
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    expected = (billing_period_for_target(today)[0] - timedelta(days=1)).strftime("%Y-%m")
    report = compare_bills(bills, daily, expected_month=expected, warn_percent=args.warn_percent)
    text = render_report(report)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / f"tepco-bill-comparison-{bills[-1].month}.md"
    path.write_text(text, encoding="utf-8")
    path.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(text)
    print(f"保存先: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
