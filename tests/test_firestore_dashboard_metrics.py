from __future__ import annotations

from typing import Any

import pytest

from app.operations.firestore import recalc_monitoring_daily_metrics
from test_incremental_monitoring_backends import _FirestoreClient


DAY = "2026-07-16"


def _daily_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    client = _FirestoreClient({"monitoring_samples": {row["ts"]: row for row in rows}})
    result = recalc_monitoring_daily_metrics(
        client, calendar_dates={DAY}, dashboard_affected_dates={DAY}, updated_at="2026-07-17T00:00:00Z",
    )
    assert result["dashboard"] == 1
    return client.data["dashboard_daily_metrics"][DAY]


def test_dashboard_metrics_materialize_review_night_window_and_morning_soc() -> None:
    metrics = _daily_metrics(
        [
            {"ts": "2026-07-15T23:00:00", "charge_kwh": 1.0, "buy_kwh": 2.0, "soc_percent": 20},
            {"ts": "2026-07-16T00:00:00", "charge_kwh": 2.0, "buy_kwh": 3.0, "soc_percent": 30},
            {"ts": "2026-07-16T06:30:00", "charge_kwh": 0.0, "buy_kwh": 0.0, "soc_percent": 75},
            {"ts": "2026-07-16T07:00:00", "buy_kwh": 4.0, "soc_percent": 80},
            {"ts": "2026-07-16T22:30:00", "buy_kwh": 5.0, "soc_percent": 40},
            # This window fixture contains measured zero buy, rather than an
            # absent value (source-quality tests cover missing energy separately).
            {"ts": "2026-07-16T23:00:00", "charge_kwh": 6.0, "buy_kwh": 0.0, "soc_percent": 35},
        ]
    )

    assert metrics["review_night_charge_kwh"] == pytest.approx(3.0)
    assert metrics["day_buy_kwh"] == pytest.approx(9.0)
    assert metrics["night_buy_kwh"] == pytest.approx(3.0)
    assert metrics["morning_soc_percent"] == pytest.approx(75.0)
    assert metrics["morning_soc_at"] == "2026-07-16T07:00:00+09:00"
    assert metrics["day_soc_max_percent"] == pytest.approx(80.0)
    assert metrics["first_sample_at"] == "2026-07-16T00:00:00"
    assert metrics["latest_sample_at"] == "2026-07-16T23:00:00"
    assert metrics["sample_count"] == pytest.approx(5.0)


def test_missing_exact_morning_state_is_not_replaced_by_later_csv_soc() -> None:
    metrics = _daily_metrics([{"ts": "2026-07-16T07:00:00", "soc_percent": 80}])
    assert metrics["morning_soc_percent"] is None
    assert metrics["morning_soc_at"] is None


def _monitoring(start: str, socs: list[float]) -> list[dict[str, Any]]:
    from datetime import datetime, timedelta
    first = datetime.fromisoformat(start)
    return [{"ts": (first + timedelta(minutes=30 * index)).isoformat(), "charge_kwh": 0.0, "soc_percent": soc,
             "discharge_kwh": (socs[index - 1] - soc) * 0.08 if index else 0.0} for index, soc in enumerate(socs)]


@pytest.mark.parametrize(("rows", "expected", "sample_reads"), [
    (_monitoring("2026-07-16T10:00:00", [100, 50, 0, 0]), 8.0, 1),
    # 前日から続く放電だけ、前日分を1回読み足す。
    (_monitoring("2026-07-15T21:00:00", [100, 90, 80, 70, 60, 40, 20, 0, 0]), 8.0, 2),
    (_monitoring("2026-07-15T22:00:00", [0] * 8), None, 1),
])
def test_full_discharge_is_stored_with_bounded_reads(rows, expected, sample_reads) -> None:
    client = _FirestoreClient({"monitoring_samples": {row["ts"]: row for row in rows}})
    recalc_monitoring_daily_metrics(client, calendar_dates={DAY}, dashboard_affected_dates={DAY}, updated_at="2026-07-17T00:00:00Z")
    saved = client.data["dashboard_daily_metrics"][DAY]["full_discharge_kwh"]
    assert saved == (None if expected is None else pytest.approx(expected))
    queries = [filters for name, filters in client.query_calls if name == "monitoring_samples"]
    assert len(queries) == sample_reads
    assert min(filters[0][2] for filters in queries) >= "2026-07-15T00:00:00"
