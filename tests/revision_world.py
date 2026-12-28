"""照合済みの読取りのテストで共有する、代用サーバーの初期データと保存先。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.dashboard import incremental_revisions, revision_changes
from app.dashboard.incremental_revisions import IncrementalRevisionClient
from firestore_billing_fake import BillingFirestore

NOW = datetime(2026, 12, 28, 3, tzinfo=timezone.utc)  # 日本時間 12:00
DAYS = 60
OLD_DAY = "2026-11-10"


def write(server, name, key, /, *, stamp=None, **value):
    """アプリの通常の書込み。書込み時刻の項目を必ず残す。"""
    field = {"monitoring_samples": "ingested_at", "forecast_hourly_snapshots": "ingested_at", "settings_events": "recorded_at",
             "forecast_hourly_reconstructed": "forecast_reconstructed_at"}.get(name, "updated_at")
    server.put(name, key, {**value, field: stamp or server.clock.isoformat()})


def seed(server, *, dense, days=DAYS):
    """denseは実際と同じ密度。件数を数えないテストは間引いて速くする。"""
    first = date(2026, 12, 29) - timedelta(days=days)
    for offset in range(days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        for name in ("sunshine_daily", "battery_daily_metrics", "forecast_plans", "dashboard_daily_metrics",
                     "night_charge_plans", "cost_daily"):
            write(server, name, day, date=day, **(dict(
                self_consumption_kwh=1.5, savings_yen=offset, cumulative_kwh=2.0, cumulative_yen=3) if name == "cost_daily" else {}))
        for hour in range(0, 24, 1 if dense else 12):
            write(server, "forecast_hourly", f"{day}-{hour:02d}", date=day, hour=hour, forecast_run_id=f"run-{day}",
                  forecast_pv_kwh=0.25, forecast_load_kwh=1, issued_at=f"{day}T00:00:00+00:00")
            write(server, "forecast_hourly_snapshots", f"run-{day}-{hour:02d}", date=day, hour=hour, forecast_run_id=f"run-{day}",
                  forecast_pv_kwh=0.25, forecast_load_kwh=1, issued_at=f"{day}T00:00:00+00:00")
        if day <= "2026-12-28":
            for slot in range(0, 48, 1 if dense else 12):
                ts = f"{day}T{slot // 2:02d}:{slot % 2 * 30:02d}:00"
                write(server, "monitoring_samples", ts, ts=ts, load_kwh=1.0)
    write(server, "night_charge_plans", "latest", date="2026-12-29")
    for index in range(12):
        write(server, "model_parameters", f"p{index}", name=f"p{index}", mean_value=1.0, variance=0.05, sample_count=index)
    for index in range(45):
        write(server, "settings_events", f"event-{index:02d}", profile="green", run_id="run", slot="23", status="applied",
              stamp=f"2026-12-{index // 2 + 1:02d}T00:00:0{index % 2}Z")


class Bucket:
    """GCSのcheckpointを1つだけ持つ。"""

    def __init__(self):
        self.saved = None

    def blob(self, _name):
        bucket = self

        class Blob:
            generation, size, metadata = 0, 0, None

            def reload(self, **_):
                if bucket.saved is None:
                    from google.api_core.exceptions import NotFound
                    raise NotFound("none")
                self.raw, self.metadata, self.generation = bucket.saved
                self.size = len(self.raw)

            def download_as_bytes(self, **_):
                return self.raw

            def upload_from_string(self, body, *, if_generation_match, **_):
                assert if_generation_match == (bucket.saved[2] if bucket.saved else 0)
                bucket.saved = (body, self.metadata, if_generation_match + 1)
        return Blob()


@pytest.fixture
def world(monkeypatch, request):
    server = BillingFirestore(NOW - timedelta(days=3))
    seed(server, dense=getattr(request, "param", False))
    server.clock = NOW
    bucket = Bucket()
    monkeypatch.setenv("DASHBOARD_SNAPSHOT_GCS_PREFIX", "gs://test-owned/dashboard")
    monkeypatch.setattr("google.cloud.storage.Client", lambda: SimpleNamespace(bucket=lambda _: bucket))
    for module in (revision_changes, incremental_revisions):
        monkeypatch.setattr(module, "age_seconds",
                            lambda value: (server.clock - revision_changes.parse_timestamp(value)).total_seconds())
    incremental_revisions._SHARED_READERS.clear()
    first = IncrementalRevisionClient(server)
    first.metadata_view()
    first.save_checkpoint()
    server.billed.clear()
    yield server, bucket
    incremental_revisions._SHARED_READERS.clear()
