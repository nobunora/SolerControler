from __future__ import annotations

import json
import os
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.configuration import electricity_tariff as tariff
from app.operations import tariff_refresh

HEADER = ["請求月", "明細行", "料金項目", "適用区分", "単価", "kVA/kW/kWh", "金額（円）", "備考", "出典URL"]
OLD = {"・１段料金": 31.80, "・２段料金": 39.10, "・３段料金": 43.62, "・夜間時間": 28.85}
NEW = {"・１段料金": 31.85, "・２段料金": 39.15, "・夜間時間": 28.90}
AFTER_BILL = datetime(2026, 12, 25, 1, 30, tzinfo=ZoneInfo("Asia/Tokyo"))


def _bill(month: str, prices: dict[str, float], scope: str = "") -> list[list[Any]]:
    return [[month, 1, name, scope, price] for name, price in prices.items()]


def _revision_month() -> list[list[Any]]:
    before = {name: price for name, price in OLD.items() if name != "・３段料金"}
    note = ["2026-11", 9, "", "", "", "", "", "改定日（１１／１）前後で適用が異なります"]
    return [*_bill("2026-11", before, "料金改定前"), *_bill("2026-11", NEW, "料金改定後"), note]


SHEET = [HEADER, *_bill("2024-12", OLD), *_bill("2026-10", OLD), *_revision_month()]


class _Client:
    def __init__(self, saved: dict[str, Any] | None = None) -> None:
        self.saved, self.writes = saved, []

    def collection(self, name: str):
        assert name == "electricity_tariff"
        return self

    def document(self, name: str):
        assert name == "current"
        return self

    def get(self, **_kwargs):
        return SimpleNamespace(to_dict=lambda: self.saved)

    def set(self, payload: dict[str, Any], **_kwargs) -> None:
        self.saved = payload
        self.writes.append(payload)


@pytest.fixture(autouse=True)
def isolated_schedule(monkeypatch):
    monkeypatch.setenv(tariff.TARIFF_SCHEDULE_ENV, "")
    yield


def test_bill_details_reproduce_the_bundled_schedule() -> None:
    schedule, latest = tariff_refresh.schedule_from_bill_details(SHEET)
    assert schedule == tariff.BUNDLED_TARIFF_SCHEDULE and latest == "2026-11"


def test_first_printed_tier3_price_corrects_the_whole_revised_period() -> None:
    december = {**NEW, "・３段料金": 43.70}
    schedule, latest = tariff_refresh.schedule_from_bill_details([*SHEET, *_bill("2026-12", december)])
    assert latest == "2026-12" and len(schedule) == 2
    assert (schedule[-1].effective_from, schedule[-1].day_tier3_yen, schedule[-1].unconfirmed) == ("2026-11-01", 43.70, ())


def test_tier3_price_is_reused_only_from_a_period_with_the_same_first_two_tiers() -> None:
    # 夜間だけの改定では、1段目と2段目が同じ前の期間の3段単価をそのまま使える。
    night_only = {"・１段料金": 31.80, "・２段料金": 39.10, "・夜間時間": 29.50}
    schedule, _ = tariff_refresh.schedule_from_bill_details([HEADER, *_bill("2026-09", OLD), *_bill("2026-10", night_only)])
    assert (schedule[-1].day_tier3_yen, schedule[-1].unconfirmed) == (43.62, ())

    # 新料金の3段単価が後の期間で分かれば、間に別の料金があっても同じ料金の期間へ使う。
    later = [*_bill("2026-12", {**OLD, "・３段料金": 43.62}), *_bill("2027-01", {**NEW, "・３段料金": 43.70})]
    schedule, _ = tariff_refresh.schedule_from_bill_details([*SHEET, *later])
    assert [(rates.day_tier1_yen, rates.day_tier3_yen, rates.unconfirmed) for rates in schedule] == [
        (31.80, 43.62, ()), (31.85, 43.70, ()), (31.80, 43.62, ()), (31.85, 43.70, ()),
    ]

    # 2段目が印字されていない期間は、同じ料金と確認できないので使わない。
    unprinted = {"・１段料金": 31.80, "・夜間時間": 29.50}
    schedule, _ = tariff_refresh.schedule_from_bill_details([HEADER, *_bill("2026-09", OLD), *_bill("2026-10", unprinted)])
    assert schedule[-1].unconfirmed == ("day_tier2_yen", "day_tier3_yen")


def test_change_without_a_split_bill_starts_with_its_billing_period() -> None:
    schedule, _ = tariff_refresh.schedule_from_bill_details([*SHEET, *_bill("2027-05", {**NEW, "・夜間時間": 29.50})])
    assert (schedule[-1].effective_from, schedule[-1].night_yen) == ("2027-04-15", 29.50)


@pytest.mark.parametrize("rows", [
    [], [HEADER], [HEADER, *_bill("2026-10", NEW)],
    [*SHEET, *_bill("2026-12", {"・夜間時間": 289.0})],
    [*SHEET, *_bill("2026-12", {"・夜間時間": "28.90円"})],  # type: ignore[dict-item]
    [HEADER, *_bill("2024-12", OLD), *_bill("2026-11", NEW, "料金改定後")],
])
def test_unusable_sheets_are_rejected(rows: list[list[Any]]) -> None:
    with pytest.raises(ValueError):
        tariff_refresh.schedule_from_bill_details(rows)


def test_new_price_is_adopted_for_this_process_and_its_children(monkeypatch, capsys) -> None:
    december = _bill("2026-12", {**NEW, "・夜間時間": 29.50})
    monkeypatch.setattr(tariff_refresh, "_read_sheet", lambda: [*SHEET, *december])
    client = _Client()
    tariff_refresh.activate_electricity_tariff(client, now=AFTER_BILL)
    assert tariff.rates_on("2026-12-25").night_yen == 29.50
    assert json.loads(os.environ[tariff.TARIFF_SCHEDULE_ENV]) == client.writes[0]["periods"]
    output = capsys.readouterr().out
    assert "electricity_tariff_changed" in output and '"status": "confirmed"' in output


def test_readable_sheet_always_wins_over_the_saved_prices(monkeypatch) -> None:
    # 今月の請求を取り込んだ後にシートの単価が訂正されても、次の実行で反映する。
    client = _Client({"periods": tariff.schedule_to_rows(tariff.BUNDLED_TARIFF_SCHEDULE), "latest_bill_month": "2026-12"})
    corrected = _bill("2026-12", {**NEW, "・夜間時間": 28.95})
    monkeypatch.setattr(tariff_refresh, "_read_sheet", lambda: [*SHEET, *corrected])
    tariff_refresh.activate_electricity_tariff(client, now=AFTER_BILL)
    assert tariff.rates_on("2026-12-25").night_yen == 28.95
    assert client.writes[0]["periods"][-1]["night_yen"] == 28.95

    # 同じ内容なら保存し直さない。
    monkeypatch.setenv(tariff.TARIFF_SCHEDULE_ENV, "")
    tariff_refresh.activate_electricity_tariff(client, now=AFTER_BILL)
    assert len(client.writes) == 1 and tariff.rates_on("2026-12-25").night_yen == 28.95


@pytest.mark.parametrize("failing", ["get", "set"])
def test_sheet_prices_are_used_even_when_the_saved_copy_is_unavailable(monkeypatch, capsys, failing) -> None:
    def unavailable(*_args, **_kwargs):
        raise TimeoutError("firestore")

    client = _Client()
    monkeypatch.setattr(client, failing, unavailable)
    monkeypatch.setattr(tariff_refresh, "_read_sheet", lambda: [*SHEET, *_bill("2026-12", {**NEW, "・夜間時間": 29.50})])
    tariff_refresh.activate_electricity_tariff(client, now=AFTER_BILL)
    assert tariff.rates_on("2026-12-25").night_yen == 29.50
    assert client.writes == [] and "TimeoutError" in capsys.readouterr().out


@pytest.mark.parametrize("sheet", [TimeoutError("sheet"), [*SHEET, *_bill("2026-12", {"・夜間時間": 289.0})]])
def test_failed_or_implausible_check_keeps_the_last_adopted_prices(monkeypatch, capsys, sheet) -> None:
    def read():
        if isinstance(sheet, Exception):
            raise sheet
        return sheet

    adopted = tariff.schedule_to_rows(tariff.BUNDLED_TARIFF_SCHEDULE)
    adopted.append({**adopted[-1], "effective_from": "2026-12-01", "night_yen": 29.0})
    client = _Client({"periods": adopted, "latest_bill_month": "2026-11"})
    monkeypatch.setattr(tariff_refresh, "_read_sheet", read)
    tariff_refresh.activate_electricity_tariff(client, now=AFTER_BILL)
    assert client.writes == [] and tariff.rates_on("2026-12-25").night_yen == 29.0
    assert "electricity_tariff_check_failed" in capsys.readouterr().out
