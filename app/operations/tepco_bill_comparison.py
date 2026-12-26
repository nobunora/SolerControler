"""画面に出す昼夜別の買電量・電力量料金と、同じ請求期間のTEPCO明細との差を評価する。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from app.dashboard.firestore_repository import _billing_usage_summary, _daily_metric_is_complete
from app.energy_plan.soc_cost import TEPCO_NIGHT_GRID_METER_FACTOR

MONTHLY_TAB = "TEPCO_月次"
# 画面用の日別集計のうち、比較と完全日の判定に使う項目。
DAILY_FIELDS = ["day_buy_kwh", "night_buy_kwh", "sample_count", "first_sample_at", "latest_sample_at"]
# 明細の使用量は1kWh単位に丸められているため、小さな差は割合だけで判断しない。
_ROUNDING_KWH = 1.0
_ROUNDING_YEN = 50.0
_ITEMS = (("day_kwh", "昼間 kWh"), ("night_kwh", "夜間 kWh"), ("day_yen", "昼間 円"), ("night_yen", "夜間 円"))


@dataclass(frozen=True)
class TepcoBill:
    month: str
    start: str
    end: str
    day_kwh: float
    night_kwh: float
    # 基本料金・燃料費調整額・再エネ賦課金を含まない、画面と同じ範囲の金額。
    day_yen: float
    night_yen: float


def bills_from_monthly_sheet(values: list[list[Any]]) -> list[TepcoBill]:
    """月次タブから、昼夜の使用量と金額がそろった明細を請求月順に返す。"""
    if not values:
        raise ValueError("TEPCO monthly sheet is empty")
    header = [str(cell).strip() for cell in values[0]]
    columns = [header.index(name) for name in (
        "請求月", "使用開始日", "使用終了日", "昼間買電量(kWh)", "夜間買電量(kWh)", "昼間電力量料金(円)", "夜間電力量料金(円)")]
    bills: dict[str, TepcoBill] = {}
    for source in values[1:]:
        month, start, end, *numbers = [source[at] if at < len(source) else "" for at in columns]
        if not re.fullmatch(r"\d{4}-\d{2}", str(month)) or any(value in ("", None) for value in numbers):
            continue
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in numbers):
            raise ValueError(f"TEPCO {month} bill has a non-numeric usage or amount")
        if month in bills:
            raise ValueError(f"TEPCO {month} bill appears more than once")
        bills[str(month)] = TepcoBill(str(month), date.fromisoformat(str(start)).isoformat(),
                                      date.fromisoformat(str(end)).isoformat(), *(float(value) for value in numbers))
    return [bills[month] for month in sorted(bills)]


def _screen_values(bill: TepcoBill, rows: list[dict[str, Any]]) -> dict[str, float]:
    """締め日の予実レビューに出る累計と電力量料金を、画面と同じ関数で求める。"""
    summary = _billing_usage_summary(bill.end, rows)
    if (summary["billing_period_start"], summary["billing_period_end"]) != (bill.start, bill.end):
        raise ValueError(f"TEPCO {bill.month} billing period differs from the configured closing day")
    return {"day_kwh": summary["cumulative_day_buy_kwh"], "night_kwh": summary["cumulative_night_buy_kwh"],
            "day_yen": summary["projected_day_cost_yen"], "night_yen": summary["projected_night_cost_yen"]}


def compare_bill(bill: TepcoBill, daily_metrics: list[dict[str, Any]], *, warn_percent: float) -> dict[str, Any]:
    """1請求期間を比べる。実績がそろわない期間は推定で埋めずに対象外とする。"""
    rows = [row for row in daily_metrics if bill.start <= str(row.get("date") or "") <= bill.end]
    first = date.fromisoformat(bill.start)
    days = [(first + timedelta(days=offset)).isoformat() for offset in range((date.fromisoformat(bill.end) - first).days + 1)]
    complete = {str(row["date"]) for row in rows if _daily_metric_is_complete(row)}
    missing = [day for day in days if day not in complete]
    result: dict[str, Any] = {"month": bill.month, "start": bill.start, "end": bill.end, "missing_days": missing}
    if missing:
        return {**result, "status": "no_actuals" if not rows else "incomplete_actuals"}
    app = _screen_values(bill, rows)
    billed = {name: float(getattr(bill, name)) for name, _ in _ITEMS}
    # 明細の使用量に画面の単価を当てはめ、金額の差を計測の差と単価の差に分ける。
    repriced = _screen_values(bill, [{"date": bill.end, "day_buy_kwh": bill.day_kwh, "night_buy_kwh": bill.night_kwh}])
    total = app["day_yen"] + app["night_yen"]
    repriced_total = repriced["day_yen"] + repriced["night_yen"]
    review = [label for name, label in _ITEMS if abs(app[name] - billed[name]) > max(
        _ROUNDING_KWH if name.endswith("kwh") else _ROUNDING_YEN, billed[name] * warn_percent / 100)]
    return {**result, "status": "review" if review else "within", "review_items": review, "app": app, "bill": billed,
            "usage_effect_yen": total - repriced_total,
            "price_effect_yen": repriced_total - billed["day_yen"] - billed["night_yen"]}


def compare_bills(bills: list[TepcoBill], daily_metrics: list[dict[str, Any]], *,
                  expected_month: str, warn_percent: float = 2.0) -> dict[str, Any]:
    results = [compare_bill(bill, daily_metrics, warn_percent=warn_percent) for bill in bills]
    compared = [result for result in results if "app" in result]
    totals: dict[str, Any] | None = None
    if compared:
        totals = {side: {name: sum(result[side][name] for result in compared) for name, _ in _ITEMS} for side in ("app", "bill")}
        totals["usage_effect_yen"] = sum(result["usage_effect_yen"] for result in compared)
        totals["price_effect_yen"] = sum(result["price_effect_yen"] for result in compared)
        totals["night_meter_ratio"] = (
            totals["bill"]["night_kwh"] / totals["app"]["night_kwh"] if totals["app"]["night_kwh"] else None)
    return {
        "expected_month": expected_month, "warn_percent": warn_percent, "totals": totals,
        "pending_month": expected_month if expected_month not in {bill.month for bill in bills} else None,
        "months": [result for result in results if result["status"] != "no_actuals"],
        "bills_before_records": sum(result["status"] == "no_actuals" for result in results),
    }


def _gap(app: float, bill: float) -> str:
    percent = f"（{(app - bill) / bill * 100:+.2f}%）" if bill else ""
    return f"{app - bill:+,.1f}{percent}"


def _comparison_row(label: str, app: dict[str, float], bill: dict[str, float], unit: str, verdict: str) -> str:
    cells = [label]
    for app_value, bill_value in (
        (app[f"day_{unit}"], bill[f"day_{unit}"]), (app[f"night_{unit}"], bill[f"night_{unit}"]),
        (app[f"day_{unit}"] + app[f"night_{unit}"], bill[f"day_{unit}"] + bill[f"night_{unit}"]),
    ):
        cells += [f"{app_value:,.1f}", f"{bill_value:,.1f}", _gap(app_value, bill_value)]
    return "| " + " | ".join([*cells, verdict]) + " |"


def render_report(report: dict[str, Any]) -> str:
    compared = [result for result in report["months"] if "app" in result]
    lines = ["# SolerControlerとTEPCO明細の比較", "",
             "差は「SolerControler − TEPCO明細」です。料金は昼夜の電力量料金だけで、"
             "基本料金・燃料費調整額・再エネ賦課金は画面と同じく含みません。", ""]
    if report["pending_month"]:
        lines += [f"**{report['pending_month']} の明細はまだシートにありません。** 記入された後にもう一度実行してください。", ""]
    if not compared:
        return "\n".join([*lines, "比較できる請求月がありません。", ""])
    verdicts = {"within": "範囲内", "review": "要確認"}
    totals = report["totals"]
    for unit, title in (("kwh", "使用量（kWh）"), ("yen", "電力量料金（円）")):
        lines += [f"## {title}", "",
                  "| 請求月 | 昼 Soler | 昼 TEPCO | 昼の差 | 夜 Soler | 夜 TEPCO | 夜の差 | 計 Soler | 計 TEPCO | 計の差 | 判定 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
        lines += [_comparison_row(result["month"], result["app"], result["bill"], unit, verdicts[result["status"]])
                  for result in compared]
        lines += [_comparison_row("合計", totals["app"], totals["bill"], unit, ""), ""]
    lines += ["## 料金の差の内訳（円）", "", "| 請求月 | 計測した使用量の差 | 単価・段階計算の差 |", "| --- | ---: | ---: |"]
    lines += [f"| {result['month']} | {result['usage_effect_yen']:+,.1f} | {result['price_effect_yen']:+,.1f} |" for result in compared]
    lines += [f"| 合計 | {totals['usage_effect_yen']:+,.1f} | {totals['price_effect_yen']:+,.1f} |", ""]
    if totals["night_meter_ratio"] is not None:
        lines += [f"夜間の使用量は、TEPCO明細がSolerControlerの {totals['night_meter_ratio']:.4f} 倍です"
                  f"（充電計画の補正は {TEPCO_NIGHT_GRID_METER_FACTOR:.4f} 倍で、2026年6〜11月の明細から決めた値）。", ""]
    lines += [f"判定は、昼夜の使用量と料金のどれかが{report['warn_percent']:g}%（最小 {_ROUNDING_KWH:g} kWh・{_ROUNDING_YEN:g} 円）"
              "を超えてずれたとき「要確認」です。", ""]
    lines += [f"- {result['month']}：要確認の項目は {'、'.join(result['review_items'])}" for result in compared if result["review_items"]]
    lines += [f"- {result['month']}：実績がそろわない日が{len(result['missing_days'])}日あるため対象外"
              for result in report["months"] if result["status"] == "incomplete_actuals"]
    if report["bills_before_records"]:
        lines.append(f"- SolerControlerの記録開始前の明細 {report['bills_before_records']}件は対象外")
    return "\n".join([*lines, ""])
