"""Adopt unit prices from the TEPCO bill details in the spreadsheet, once per billing month."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.configuration.billing_period import billing_period_for_target
from app.configuration.electricity_tariff import (
    RATE_FIELDS, TARIFF_SCHEDULE_ENV, ElectricityRates, TariffSchedule, current_tariff_schedule,
    schedule_from_rows, schedule_to_rows, validate_schedule,
)

TARIFF_TAB = "TEPCO_月次料金明細"
_ITEM_FIELDS = {"1段料金": "day_tier1_yen", "2段料金": "day_tier2_yen", "3段料金": "day_tier3_yen", "夜間時間": "night_yen"}
_REVISED = "料金改定後"
_REVISION_NOTE = re.compile(r"改定日\((\d{1,2})/(\d{1,2})\)")
# A larger step is more likely a misread cell than a real revision, so a person must look at it.
_MAX_CHANGE_RATIO = 0.5


def _text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).strip().lstrip("・")


def _bill_period(month: str) -> tuple[date, date]:
    year, number = (int(part) for part in month.split("-"))
    start, end, _ = billing_period_for_target(date(year, number, 1))
    return start, end


def schedule_from_bill_details(values: list[list[Any]]) -> tuple[TariffSchedule, str]:
    """Build the dated schedule and return it with the latest bill month found."""
    if not values:
        raise ValueError("tariff sheet is empty")
    header = [_text(cell) for cell in values[0]]
    month_at, item_at, scope_at, price_at, note_at = (
        header.index(name) for name in ("請求月", "料金項目", "適用区分", "単価", "備考")
    )
    prices: dict[str, dict[bool, dict[str, Any]]] = {}
    revisions: dict[str, date] = {}
    for source in values[1:]:
        row = [*source, *[""] * (len(header) - len(source))]
        month = _text(row[month_at])
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            continue
        bill = prices.setdefault(month, {False: {}, True: {}})
        note = _REVISION_NOTE.search(_text(row[note_at]))
        if note:
            start, end = _bill_period(month)
            days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
            revisions[month] = next(day for day in days if (day.month, day.day) == (int(note[1]), int(note[2])))
        field = _ITEM_FIELDS.get(_text(row[item_at]))
        if field is None:
            continue
        price = row[price_at]
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            raise ValueError(f"unit price is not a number in the {month} bill")
        bill[_text(row[scope_at]) == _REVISED][field] = float(price)

    bills = sorted(month for month, bill in prices.items() if bill[False] or bill[True])
    if not bills:
        raise ValueError("tariff sheet has no unit prices")
    schedule: list[ElectricityRates] = []
    for month in bills:
        if prices[month][False]:
            _apply_prices(schedule, _bill_period(month)[0], prices[month][False])
        if prices[month][True]:
            if month not in revisions:
                raise ValueError(f"revision date is missing in the {month} bill")
            _apply_prices(schedule, revisions[month], prices[month][True])
    return validate_schedule(tuple(schedule)), bills[-1]


def _apply_prices(schedule: list[ElectricityRates], start: date, printed: dict[str, Any]) -> None:
    if not schedule:
        if set(printed) != set(RATE_FIELDS):
            raise ValueError("the first bill must print every unit price")
        schedule.append(ElectricityRates(start.isoformat(), **printed))
        return
    current = schedule[-1]
    for name, price in printed.items():
        previous = getattr(current, name)
        if abs(price - previous) > previous * _MAX_CHANGE_RATIO:
            raise ValueError(f"implausible change of {name} from {previous} to {price}")
    # A price first printed after a revision has applied since that revision.
    late = {name: price for name, price in printed.items() if name in current.unconfirmed}
    current = replace(current, **late, unconfirmed=tuple(name for name in current.unconfirmed if name not in late))
    schedule[-1] = current
    if any(getattr(current, name) != price for name, price in printed.items()):
        schedule.append(replace(
            current, effective_from=start.isoformat(), **printed,
            unconfirmed=tuple(name for name in RATE_FIELDS if name not in printed),
        ))


def _read_sheet() -> list[list[Any]]:
    from app.forecasting.occupancy import _google_sheets_service

    spreadsheet_id = os.getenv("SHEETS_SPREADSHEET_ID", "").strip()
    if not spreadsheet_id:
        raise ValueError("SHEETS_SPREADSHEET_ID is not configured")
    result = _google_sheets_service(timeout_seconds=15.0).spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=f"'{TARIFF_TAB}'!A1:H5000", valueRenderOption="UNFORMATTED_VALUE",
    ).execute()
    values: list[list[Any]] = result.get("values", [])
    return values


def _log(event: str, **details: Any) -> None:
    print(json.dumps({"event": event, **details}, ensure_ascii=False), flush=True)


def activate_electricity_tariff(client: Any, *, now: datetime | None = None) -> TariffSchedule:
    """Use the newest adopted prices in this process and its children.

    The sheet is read only until the latest completed bill has been adopted, so a normal
    month needs one successful check. Any failure keeps the last adopted prices: a price
    lookup must never stop night charging.
    """
    if os.getenv(TARIFF_SCHEDULE_ENV, "").strip():
        return current_tariff_schedule()
    today = (now or datetime.now(ZoneInfo("Asia/Tokyo"))).astimezone(ZoneInfo("Asia/Tokyo")).date()
    expected_bill = (billing_period_for_target(today)[0] - timedelta(days=1)).strftime("%Y-%m")
    schedule = current_tariff_schedule()
    try:
        document = client.collection("electricity_tariff").document("current")
        saved = document.get(timeout=4, retry=None).to_dict() or {}
        if saved:
            schedule = schedule_from_rows(saved["periods"])
        if str(saved.get("latest_bill_month") or "") < expected_bill:
            adopted, latest_bill = schedule_from_bill_details(_read_sheet())
            if latest_bill < str(saved.get("latest_bill_month") or ""):
                raise ValueError("tariff sheet lost bills that were already adopted")
            if adopted != schedule or latest_bill != saved.get("latest_bill_month"):
                document.set({
                    "periods": schedule_to_rows(adopted), "latest_bill_month": latest_bill,
                    "adopted_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                }, timeout=4, retry=None)
            if adopted[-1] != schedule[-1]:
                _log("electricity_tariff_changed", before=schedule_to_rows(schedule)[-1], after=schedule_to_rows(adopted)[-1])
            schedule = adopted
            _log("electricity_tariff_checked", latest_bill_month=latest_bill, expected_bill_month=expected_bill,
                 status="confirmed" if latest_bill >= expected_bill else "bill_pending",
                 unconfirmed=list(schedule[-1].unconfirmed))
    except Exception as error:
        _log("electricity_tariff_check_failed", reason_code=type(error).__name__, detail=str(error)[:200],
             kept_effective_from=schedule[-1].effective_from)
    os.environ[TARIFF_SCHEDULE_ENV] = json.dumps(schedule_to_rows(schedule))
    return schedule
