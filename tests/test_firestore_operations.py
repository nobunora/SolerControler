from __future__ import annotations

from app.operations.cost_daily import DailyCostPolicy
from app.operations.firestore import recalc_cost_daily_from, recalc_monitoring_daily_metrics
from test_incremental_monitoring_backends import _FirestoreClient


def test_firestore_daily_cost_maps_domain_result_to_existing_document() -> None:
    client = _FirestoreClient(
        {"monitoring_samples": {"2026-05-01T07:00:00+09:00": {"load_kwh": 2.0, "buy_kwh": 0.5}}}
    )

    recalc_cost_daily_from(
        client,
        start_date="2026-05-01",
        end_ts="2026-05-02T00:00:00",
        policy=DailyCostPolicy(day_rate_yen_per_kwh=31.0),
        updated_at="2026-05-02T00:00:00Z",
    )

    assert client.writes == [
        (
            "cost_daily",
            "2026-05-01",
            {
                "date": "2026-05-01",
                "self_consumption_kwh": 1.5,
                "savings_yen": 46.5,
                "cumulative_kwh": 1.5,
                "cumulative_yen": 46.5,
                "updated_at": "2026-05-02T00:00:00Z",
            },
            True,
        )
    ]
    assert client.commits == 1


def test_pv_charge_end_recalculation_creates_missing_daily_metric() -> None:
    client = _FirestoreClient(
        {
            "monitoring_samples": {
                "2026-05-01T12:30:00+09:00": {"pv_kwh": 0.5, "charge_kwh": 0.2, "soc_percent": 63.0}
            }
        }
    )

    result = recalc_monitoring_daily_metrics(
        client,
        calendar_dates={"2026-05-01"},
        dashboard_affected_dates=set(),
        updated_at="2026-05-02T00:00:00Z",
    )

    assert result["pv_charge_end"] == 1
    assert client.writes == [
        (
            "battery_daily_metrics",
            "2026-05-01",
            {
                "date": "2026-05-01",
                "pv_charge_end_soc_percent": 63.0,
                "pv_charge_end_at": "2026-05-01T12:30:00+09:00",
                "updated_at": "2026-05-02T00:00:00Z",
            },
            True,
        )
    ]
