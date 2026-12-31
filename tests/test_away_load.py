from dataclasses import make_dataclass, replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

from app.forecasting.away_load import away_hourly_minimum
from app.forecasting.occupancy import OccupancyScheduleEvent


def _event(**kwargs):
    return OccupancyScheduleEvent(True, date(2026, 12, 1), date(2026, 12, 31), "away", **kwargs)


def _day(day, value):
    return [{"dt": datetime.combine(day, time()) + timedelta(minutes=30 * slot), "load": value}
            for slot in range(48)]


def test_away_minimum_uses_complete_days_in_previous_30_calendar_days():
    rows = (_day(date(2026, 11, 30), 0.01) + _day(date(2026, 12, 1), 0.5)
            + _day(date(2026, 12, 20), 0.8) + _day(date(2026, 12, 25), 0.01)[:-1]
            + _day(date(2026, 12, 31), 0.01))
    hourly, evidence = away_hourly_minimum(rows, target_date="2026-12-31", event=_event(occupancy_factor=0.25))
    assert hourly == dict.fromkeys(range(24), 1.0)
    assert evidence["complete_days"] == 2


def test_away_minimum_preserves_explicit_aggregate_overrides_and_floors():
    rows = _day(date(2026, 12, 20), 0.5)
    hourly, _ = away_hourly_minimum(rows, target_date="2026-12-31", event=_event(
        morning_load_override_kwh=1.5, daytime_load_override_kwh=8.0))
    assert hourly is not None
    assert sum(hourly[h] for h in range(7, 10)) == 1.5
    assert sum(hourly[h] for h in range(7, 23)) == 8.0
    floored, _ = away_hourly_minimum(rows, target_date="2026-12-31", event=_event(standby_floor_morning_kwh=6.0))
    assert floored is not None and sum(floored[h] for h in range(7, 10)) == 6.0


def test_away_minimum_missing_history_and_normal_day():
    assert away_hourly_minimum([], target_date="2026-12-31", event=_event())[1]["reason"] == "no_complete_days"
    assert away_hourly_minimum([], target_date="2026-12-31", event=replace(_event(), status="normal"))[1]["reason"] == "not_away"


def test_workflow_selects_away_before_soc_optimization():
    from app.energy_plan.workflow import _select_away_load

    context = SimpleNamespace(consumption_rows=_day(date(2026, 12, 20), 0.5), target_date="2026-12-31")
    consumption = SimpleNamespace(occupancy_adjustment=SimpleNamespace(event=_event()))
    FakeBundle = make_dataclass("FakeBundle", [("hourly_load_kwh", dict), ("correction", dict)])
    selected = _select_away_load(context, consumption, FakeBundle(dict.fromkeys(range(24), 9.0), {"rationale": {}}))
    assert selected.hourly_load_kwh == dict.fromkeys(range(24), 1.0)
    assert selected.correction["rationale"]["final_load_source"] == "away_hourly_minimum"
