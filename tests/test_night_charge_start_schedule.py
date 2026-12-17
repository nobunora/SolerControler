from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.energy_plan.night_soc_projection import build_night_soc_projection
from app.runtime import night_soc_time_contract as timing


@pytest.mark.parametrize(('start', 'forecast_cron', 'control_cron', 'timeout'), [
    (time(3), '30 2 * * *', '0 3 * * *', 14100),
    (time(2), '30 1 * * *', '0 2 * * *', 17700),
    (time(2, 30), '0 2 * * *', '30 2 * * *', 15900),
])
def test_single_start_preserves_time_for_continuous_monitoring(monkeypatch, start, forecast_cron, control_cron, timeout):
    monkeypatch.setattr(timing, 'NIGHT_CHARGE_START', start)
    schedule = timing.deployment_schedule()
    assert schedule['forecast_cron'] == forecast_cron
    assert schedule['control_cron'] == control_cron
    assert schedule['control_timeout_seconds'] == timeout
    assert timing.FORCED_MONITOR_CUTOFF == time(6, 45)
    assert timing.FINAL_STANDBY_START_CUTOFF == time(6, 50)
    assert timing.CONTROL_HARD_CUTOFF == time(6, 55)
    assert timing.GREEN_START == time(7)


def test_projection_keeps_energy_in_start_hour_already_in_progress(monkeypatch):
    monkeypatch.setattr(timing, 'NIGHT_CHARGE_START', time(2, 30))
    result = build_night_soc_projection(
        target_date='2026-12-17', timezone_name='Asia/Tokyo',
        generated_at=datetime(2026, 12, 17, 2, 10, tzinfo=ZoneInfo('Asia/Tokyo')),
        rows=[{'dt': datetime(2026, 12, 17, 1, 30), 'soc': 0}],
        target_soc=100, soc_per_kwh_charge=10, rate_info={'percent_per_hour': 20},
        hourly_load_kwh={h: 3 for h in range(2, 7)}, hourly_pv_kwh={h: 0 for h in range(2, 7)},
        first_half_shares={2: 1.0},
    )
    assert result['charge_start_time'] == '02:30'
    assert '2' not in result['hourly_soc_percent']
    assert result['hourly_grid_charge_kwh']['2'] == 1
    assert result['hourly_soc_percent']['3'] == 10
    assert result['estimated_soc_at_cutoff_percent'] == 85
