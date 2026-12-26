from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest

from app.configuration import electricity_tariff as tariff
from app.operations import tepco_bill_comparison as comparison

HEADER = ["契約キー", "請求月", "使用開始日", "使用終了日", "昼間買電量(kWh)", "夜間買電量(kWh)", "昼間電力量料金(円)", "夜間電力量料金(円)"]
OCTOBER = ["key", "2026-10", "2026-09-15", "2026-10-14", 120, 300, 90 * 31.80 + 30 * 39.10, 300 * 28.85]


@pytest.fixture(autouse=True)
def fixed_settings(monkeypatch):
    monkeypatch.setenv("SOC_MONTHLY_TIER_CLOSE_DAY", "14")
    monkeypatch.setenv("DASHBOARD_AGGREGATION_CLOSE_DAY", "14")
    monkeypatch.setenv("NIGHT8_DAY_TIER1_UPPER_KWH", "90")
    monkeypatch.setenv("NIGHT8_DAY_TIER2_UPPER_KWH", "230")
    monkeypatch.setenv(tariff.TARIFF_SCHEDULE_ENV, json.dumps(tariff.schedule_to_rows(tariff.BUNDLED_TARIFF_SCHEDULE)))


def _days(start: str, count: int, *, day_kwh: float, night_kwh: float) -> list[dict[str, Any]]:
    days = [(date.fromisoformat(start) + timedelta(days=offset)).isoformat() for offset in range(count)]
    return [{"date": day, "day_buy_kwh": day_kwh, "night_buy_kwh": night_kwh, "sample_count": 48,
             "first_sample_at": f"{day}T00:00:00", "latest_sample_at": f"{day}T23:30:00"} for day in days]


def _bills(*rows: list[Any]) -> list[comparison.TepcoBill]:
    return comparison.bills_from_monthly_sheet([HEADER, *rows])


def test_matching_period_has_no_gap_and_uses_the_screen_calculation() -> None:
    # 期間外の前後の日は合計に入れない。
    rows = _days("2026-09-14", 32, day_kwh=4.0, night_kwh=10.0)
    report = comparison.compare_bills(_bills(OCTOBER), rows, expected_month="2026-10")
    month = report["months"][0]
    assert month["status"] == "within" and month["app"] == pytest.approx(month["bill"])
    assert month["usage_effect_yen"] == pytest.approx(0) and month["price_effect_yen"] == pytest.approx(0)
    assert report["pending_month"] is None and report["totals"]["night_meter_ratio"] == pytest.approx(1)


def test_gap_is_split_into_measured_usage_and_unit_price() -> None:
    rows = _days("2026-09-15", 30, day_kwh=4.0, night_kwh=9.0)
    cheaper_night = [*OCTOBER[:-1], 300 * 28.75]
    month = comparison.compare_bills(_bills(cheaper_night), rows, expected_month="2026-10")["months"][0]
    assert month["status"] == "review" and month["review_items"] == ["夜間 kWh", "夜間 円"]
    assert month["usage_effect_yen"] == pytest.approx(-30 * 28.85)
    assert month["price_effect_yen"] == pytest.approx(300 * 0.10)
    total_gap = sum(month["app"][name] - month["bill"][name] for name in ("day_yen", "night_yen"))
    assert month["usage_effect_yen"] + month["price_effect_yen"] == pytest.approx(total_gap)


def test_rounding_of_small_bills_is_not_reported_as_a_gap() -> None:
    small = ["key", "2026-10", "2026-09-15", "2026-10-14", 30, 300, 30 * 31.80, 300 * 28.85]
    rows = _days("2026-09-15", 30, day_kwh=30.9 / 30, night_kwh=10.0)
    assert comparison.compare_bills(_bills(small), rows, expected_month="2026-10")["months"][0]["status"] == "within"


def test_incomplete_actuals_are_excluded_instead_of_estimated() -> None:
    rows = _days("2026-09-15", 30, day_kwh=4.0, night_kwh=10.0)
    rows[3]["sample_count"] = 47
    del rows[7]
    september = ["key", "2026-09", "2026-08-15", "2026-09-14", 1, 1, 31.80, 28.85]
    report = comparison.compare_bills(_bills(september, OCTOBER), rows, expected_month="2026-11")
    assert [(month["month"], month["status"]) for month in report["months"]] == [("2026-10", "incomplete_actuals")]
    assert report["months"][0]["missing_days"] == ["2026-09-18", "2026-09-22"]
    assert report["bills_before_records"] == 1 and report["totals"] is None
    text = comparison.render_report(report)
    assert "2026-11 の明細はまだシートにありません" in text and "比較できる請求月がありません" in text


def test_report_shows_every_month_the_total_and_the_items_to_review() -> None:
    rows = _days("2026-09-15", 30, day_kwh=4.0, night_kwh=9.0)
    text = comparison.render_report(comparison.compare_bills(_bills(OCTOBER), rows, expected_month="2026-10"))
    assert "| 2026-10 | 120.0 | 120.0 | +0.0（+0.00%） | 270.0 | 300.0 | -30.0（-10.00%） |" in text
    assert text.count("| 合計 |") == 3 and "要確認の項目は 夜間 kWh、夜間 円" in text


@pytest.mark.parametrize("rows", [[], [HEADER, OCTOBER, OCTOBER], [HEADER, [*OCTOBER[:4], "120kWh", *OCTOBER[5:]]]])
def test_ambiguous_sheets_are_rejected(rows: list[list[Any]]) -> None:
    with pytest.raises(ValueError):
        comparison.bills_from_monthly_sheet(rows)


def test_bill_without_a_breakdown_is_skipped_and_another_closing_day_is_rejected() -> None:
    assert _bills([*OCTOBER[:6], "", ""]) == []
    shifted = ["key", "2026-10", "2026-09-10", "2026-10-09", *OCTOBER[4:]]
    with pytest.raises(ValueError, match="closing day"):
        comparison.compare_bills(_bills(shifted), _days("2026-09-10", 30, day_kwh=4.0, night_kwh=10.0), expected_month="2026-10")
