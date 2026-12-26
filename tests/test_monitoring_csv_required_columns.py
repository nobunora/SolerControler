"""買電・売電の列がないCSVで、保存済みの値を空にしないことの回帰テスト。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.operations.monitoring_csv import iter_monitoring_points, missing_financial_columns
from app.operations.monitoring_sync import prepare_monitoring_csvs

_FULL_HEADER = (
    "年月日,時刻,発電電力量[kWh],消費電力量[kWh],売電電力量[kWh],買電電力量[kWh],"
    "充電電力量[kWh],放電電力量[kWh],蓄電残量(SOC)[%]"
)


def _write(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines), encoding="utf-8-sig")
    return path


def test_csv_with_all_columns_is_prepared_as_before(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path / "full.csv", _FULL_HEADER, "2026/12/25,12:00,1.2,2.5,0.3,1.6,0.1,0.2,40")

    prepared = prepare_monitoring_csvs([path], window=None)

    assert missing_financial_columns(path) == []
    assert len(prepared.rows) == 1
    assert prepared.rows[0]["buy_kwh"] == pytest.approx(1.6)
    assert prepared.rows[0]["sell_kwh"] == pytest.approx(0.3)
    assert capsys.readouterr().out == ""


def test_csv_without_buy_and_sell_columns_is_skipped_and_logged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = _write(
        tmp_path / "no_financial.csv",
        "年月日,時刻,発電電力量[kWh],消費電力量[kWh],充電電力量[kWh],放電電力量[kWh],蓄電残量(SOC)[%]",
        "2026/12/25,12:00,1.2,2.5,0.1,0.2,40",
    )

    assert prepare_monitoring_csvs([path], window=None).rows == ()

    event = json.loads(capsys.readouterr().out.strip())
    assert event["event"] == "monitoring_csv_skipped"
    assert event["reason_code"] == "required_columns_missing"
    assert event["missing_columns"] == ["買電電力量[kWh]", "売電電力量[kWh]"]
    assert event["file"] == "no_financial.csv"


def test_error_page_saved_as_csv_is_skipped(tmp_path: Path) -> None:
    path = _write(tmp_path / "error.csv", "<html><body>error</body></html>")

    assert prepare_monitoring_csvs([path], window=None).rows == ()


def test_basic_reader_still_returns_missing_values_as_missing(tmp_path: Path) -> None:
    # 基本の読取り関数の契約(ない値は欠損のまま返す)は変えない。飛ばすのは保存の準備だけ。
    path = _write(tmp_path / "partial.csv", "年月日,時刻,消費電力量[kWh]", "2026/12/25,12:00,1.5")

    points = list(iter_monitoring_points(path))

    assert [point.load_kwh for point in points] == [1.5]
    assert points[0].buy_kwh is None


def test_bad_file_does_not_stop_or_blank_the_rows_of_a_good_file(tmp_path: Path) -> None:
    # 列の欠けたファイルは空の値として保存対象に入らず、正常なファイルの行だけが残る。
    good = _write(tmp_path / "good.csv", _FULL_HEADER, "2026/12/25,12:00,1.2,2.5,0.3,1.6,0.1,0.2,40")
    bad = _write(
        tmp_path / "bad.csv",
        "年月日,時刻,発電電力量[kWh],消費電力量[kWh]",
        "2026/12/25,12:00,1.2,2.5",
        "2026/12/25,12:30,1.0,2.0",
    )

    prepared = prepare_monitoring_csvs([good, bad], window=None)

    assert [row["ts"] for row in prepared.rows] == ["2026-12-25T12:00:00"]
    assert prepared.rows[0]["buy_kwh"] == pytest.approx(1.6)
    assert prepared.duplicate_conflict == 0
