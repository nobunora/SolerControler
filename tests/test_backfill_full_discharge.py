from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from scripts import backfill_full_discharge
from scripts.backfill_full_discharge import backfill, measure


def _client(documents):
    updates = []

    def snapshot(day):
        return SimpleNamespace(id=day, exists=day in documents, update_time=f"time-{day}", to_dict=lambda: documents.get(day),
                               reference=SimpleNamespace(update=lambda values, option: updates.append((day, values, option))))
    return SimpleNamespace(collection=lambda _: SimpleNamespace(document=lambda day: day), get_all=lambda days: map(snapshot, days),
                           write_option=lambda last_update_time: last_update_time), updates


def test_measures_from_the_local_copy(tmp_path):
    database = tmp_path / "copy.db"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE monitoring_samples(ts TEXT, charge_kwh REAL, discharge_kwh REAL, soc_percent REAL)")
    connection.executemany("INSERT INTO monitoring_samples VALUES (?,?,?,?)", [
        ("2026-08-01T10:00:00", 0, 0.5, 100), ("2026-08-01T10:30:00", 0, 4, 50), ("2026-08-01T11:00:00", 0, 4, 0), ("2026-08-01T11:30:00", 0, 0, 0)])
    connection.commit()
    connection.close()
    assert measure(database) == ({"2026-08-01": pytest.approx(8)}, {"2026-08-01": pytest.approx(8.5)})


def test_writes_only_matching_days_and_only_when_applied():
    measured = {day: 8.0 for day in ("2026-08-01", "2026-08-02", "2026-08-03", "2026-08-04")}
    totals = {day: 8.5 for day in measured}
    client, updates = _client({"2026-08-01": {"discharge_kwh": 8.5}, "2026-08-02": {"discharge_kwh": 7.0},
                               "2026-08-03": {"discharge_kwh": 8.5, "full_discharge_kwh": 8.0}})
    assert backfill(client, measured, totals, apply=False) == {"measured_days": 4, "to_write": 1, "source_differs": 2, "already_saved": 1}
    assert updates == []
    assert backfill(client, measured, totals, apply=True)["written"] == 1
    assert updates == [("2026-08-01", {"full_discharge_kwh": 8.0}, "time-2026-08-01")]


@pytest.mark.parametrize("arguments,expected", [
    (["--apply"], ["request:backfill_full_discharge", "backfill:True", "request:backfill_full_discharge"]),
    ([], ["backfill:False"]),
])
def test_applying_asks_the_dashboard_to_reread_old_dates(monkeypatch, tmp_path, arguments, expected):
    # 書込みは更新時刻を変えないので、依頼がないと過去日の値が画面に届かない。
    calls = []
    monkeypatch.setattr("app.operations.firestore.open_firestore", lambda: object())
    monkeypatch.setattr("app.dashboard.revision_full_check.request_full_check", lambda _client, reason: calls.append(f"request:{reason}"))
    monkeypatch.setattr(backfill_full_discharge, "measure", lambda _database: ({}, {}))

    def record(_client, _measured, _totals, *, apply):
        calls.append(f"backfill:{apply}")
        return {"measured_days": 0}

    monkeypatch.setattr(backfill_full_discharge, "backfill", record)
    monkeypatch.setattr("sys.argv", ["backfill", "--database", str(tmp_path / "copy.db"), *arguments])
    backfill_full_discharge.main()
    assert calls == expected
