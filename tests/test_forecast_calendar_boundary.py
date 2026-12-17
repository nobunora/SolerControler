from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.runtime.forecast_job import _target_date
from app.energy_plan.night_charge_capacity import simulate_night_charge_capacity


@pytest.mark.parametrize(("stamp", "expected"), [
    ("2026-12-05T02:59:59.999999+09:00", "2026-12-05"),
    ("2026-12-05T03:00:00+09:00", "2026-12-05"),
    ("2026-12-05T03:05:00+09:00", "2026-12-05"),
    ("2026-12-05T06:44:59.999999+09:00", "2026-12-05"),
    ("2026-12-05T06:45:00+09:00", "2026-12-06"),
    ("2026-12-05T07:00:00+09:00", "2026-12-06"),
    ("2026-12-05T23:39:38+09:00", "2026-12-06"),
    ("2026-12-05T23:59:59.999999+09:00", "2026-12-06"),
    ("2026-12-06T00:00:00+09:00", "2026-12-06"),
    ("2026-12-06T02:30:00+09:00", "2026-12-06"),
    ("2026-12-05T17:59:59.999999+00:00", "2026-12-06"),
    ("2026-12-05T18:00:00+00:00", "2026-12-06"),
    ("2026-12-05T21:45:00+00:00", "2026-12-07"),
    ("2026-12-31T23:59:59+09:00", "2027-01-01"),
    ("2028-02-28T23:59:59+09:00", "2028-02-29"),
    ("2028-02-29T00:00:00+09:00", "2028-02-29"),
    ("2028-02-29T03:00:00+09:00", "2028-02-29"),
    ("2028-02-29T06:45:00+09:00", "2028-03-01"),
])
def test_forecast_targets_the_recoverable_or_upcoming_night(stamp, expected):
    assert _target_date(datetime.fromisoformat(stamp)) == expected


def test_forecast_date_rejects_ambiguous_timezone():
    with pytest.raises(ValueError, match="timezone"):
        _target_date(datetime(2026, 12, 5, 23, 39))


def test_late_generation_preserves_the_upcoming_night_charge_opportunity():
    from app.runtime import night_soc_time_contract as timing

    now = datetime.fromisoformat("2026-12-05T23:39:38+09:00")
    def project(day):
        start = datetime.combine(day, timing.NIGHT_CHARGE_START, tzinfo=ZoneInfo("Asia/Tokyo"))
        elapsed = max(0.0, (now - start).total_seconds() / 3600)
        return simulate_night_charge_capacity(
            initial_soc_percent=0, target_soc_percent=86, rate_percent_per_hour=30,
            charge_soc_per_kwh=10, hourly_load_kwh={h: 1 for h in range(24)},
            hourly_pv_kwh={h: 0 for h in range(24)}, start_offset_hours=elapsed,
        )
    expired = project(now.date())
    upcoming = project(datetime.fromisoformat(_target_date(now)).date())
    assert expired.end_soc_percent == 0 and expired.charge_kwh == 0
    assert upcoming.end_soc_percent == 86 and upcoming.charge_kwh > 0
