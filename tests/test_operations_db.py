from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.configuration.electricity_tariff import ElectricityRates
from app.operations.cost_daily import DailyCostPolicy
from app.operations import sqlite as ops
from app.domain.tariff import tiered_day_increment_cost
from app.operations.sqlite import (
    ensure_schema,
    ingest_settings_summary,
    ingest_sunshine_from_night_plan,
    open_db,
    recalc_battery_pv_charge_end_soc_for_dates,
    recalc_model_hit_rates,
    recalc_cost_daily_from,
    sync_monitoring_csvs,
    upsert_battery_daily_metrics,
    upsert_model_parameters_from_plan,
)


def test_ingest_settings_summary_adds_03_dynamic_schedule(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    summary_path = tmp_path / "kpnet_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "run_id": "run-03",
                "setting_results": [
                    {"profile": "night-green", "status": "applied", "changed_fields": ["chargeStartTimeH"]}
                ],
                "night_charge_plan": {
                    "forecast_date": "2026-07-08",
                    "charge_start_time": "06:56",
                    "charge_end_time": "07:00",
                    "soc_charge_mode": "10",
                    "battery_operating_mode_preference": "forced",
                    "estimated_charge_power_kw": 3.69,
                    "duration_minutes": 4,
                },
            }
        ),
        encoding="utf-8",
    )
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        ingest_settings_summary(
            conn,
            settings_summary_path=summary_path,
            slot="03",
            ingested_at="2026-07-07T19:04:39Z",
        )
        row = conn.execute("SELECT detail_json FROM settings_events").fetchone()
    finally:
        conn.close()

    detail = json.loads(row["detail_json"])
    assert detail["plan_date"] == "2026-07-08"
    assert detail["charge_start_time"] == "06:56"
    assert detail["schedule_source"] == "03-dynamic"


def test_ingest_and_cost_daily(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        csv_path = tmp_path / "m.csv"
        csv_path.write_text(
            "\n".join(
                [
                    "年月日,時刻,発電電力量[kWh],消費電力量[kWh],売電電力量[kWh],買電電力量[kWh],放電電力量[kWh],充電電力量[kWh],蓄電残量(SOC)[%]",
                    "2026/05/01,07:00,1.2,0.8,0.1,0.2,0.2,0.5,55",
                    "2026/05/01,07:30,1.0,0.7,0.0,0.1,0.1,0.4,56",
                ]
            ),
            encoding="utf-8",
        )
        count = sync_monitoring_csvs(conn, csv_paths=[csv_path], ingested_at="2026-05-02T00:00:00Z").changed_count
        assert count == 2
        recalc_cost_daily_from(conn, start_date="2026-05-01", end_ts="2026-05-02T00:00:00", policy=DailyCostPolicy(day_rate_yen_per_kwh=31.0), updated_at="2026-05-02T00:00:00Z")
        row = conn.execute("SELECT self_consumption_kwh, savings_yen FROM cost_daily WHERE date='2026-05-01'").fetchone()
        assert row is not None
        # self = (load-buy) = (0.8-0.2)+(0.7-0.1)=1.2
        assert float(row[0]) == pytest.approx(1.2)
        assert float(row[1]) == pytest.approx(37.2)
    finally:
        conn.close()


def test_recalc_cost_daily_night8_tiered(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        csv_path = tmp_path / "m_tiered.csv"
        csv_path.write_text(
            "\n".join(
                [
                    "年月日,時刻,発電電力量[kWh],消費電力量[kWh],売電電力量[kWh],買電電力量[kWh],放電電力量[kWh],充電電力量[kWh],蓄電残量(SOC)[%]",
                    "2026/05/01,07:00,0,50,0,50,0,0,50",
                    "2026/05/01,08:00,0,100,0,0,0,0,50",
                    "2026/05/01,23:30,0,10,0,2,0,0,50",
                    "2026/05/02,07:00,0,100,0,20,0,0,50",
                    "2026/05/02,23:30,0,0,0,10,0,0,50",
                ]
            ),
            encoding="utf-8",
        )
        count = sync_monitoring_csvs(conn, csv_paths=[csv_path], ingested_at="2026-05-02T00:00:00Z").changed_count
        assert count == 5

        recalc_cost_daily_from(
            conn,
            start_date="2026-05-01",
            end_ts="2026-05-03T00:00:00",
            policy=DailyCostPolicy(
                day_rate_yen_per_kwh=31.0,
                tariff_mode="night8_tiered",
                day_start_hhmm="07:00",
                day_end_hhmm="23:00",
                day_tier1_upper_kwh=90.0,
                day_tier2_upper_kwh=230.0,
            ),
            updated_at="2026-05-02T00:00:00Z",
        )

        rows = conn.execute(
            "SELECT date, self_consumption_kwh, savings_yen, cumulative_yen FROM cost_daily ORDER BY date"
        ).fetchall()
        assert len(rows) == 2

        assert rows[0][0] == "2026-05-01"
        assert float(rows[0][1]) == pytest.approx(108.0)
        assert float(rows[0][2]) == pytest.approx(3848.8, abs=1e-6)
        assert float(rows[0][3]) == pytest.approx(3848.8, abs=1e-6)

        assert rows[1][0] == "2026-05-02"
        assert float(rows[1][1]) == pytest.approx(80.0)
        assert float(rows[1][2]) == pytest.approx(3364.4, abs=1e-6)
        assert float(rows[1][3]) == pytest.approx(7213.2, abs=1e-6)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("previous_kwh", "delta_kwh", "expected_yen"),
    [
        (0.0, 90.0, 90.0),
        (0.0, 89.999, 89.999),
        (0.0, 90.001, 90.002),
        (90.0, 140.0, 280.0),
        (230.0, 0.001, 0.003),
    ],
)
def test_tiered_increment_cost_preserves_boundaries_and_float_precision(
    previous_kwh: float,
    delta_kwh: float,
    expected_yen: float,
) -> None:
    actual = tiered_day_increment_cost(
        previous_kwh=previous_kwh,
        delta_kwh=delta_kwh,
        tier1_upper_kwh=90.0,
        tier2_upper_kwh=230.0,
        rate_tier1_yen=1.0,
        rate_tier2_yen=2.0,
        rate_tier3_yen=3.0,
    )

    assert actual == pytest.approx(expected_yen)


def test_recalc_cost_daily_characterizes_missing_negative_and_day_boundaries(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "solar.db")
    try:
        ensure_schema(conn)
        rows = [
            ("2026-05-01T06:59:00+09:00", -1.0, -2.0),
            ("2026-05-01T07:00:00+09:00", 2.0, 1.0),
            ("2026-05-01T22:59:00+09:00", 0.0, 1.0),
            ("2026-05-01T23:00:00+09:00", 1.0, 0.0),
            ("2026-05-02T00:00:00+09:00", None, None),
            ("not-a-timestamp", 100.0, 0.0),
        ]
        conn.executemany(
            """
            INSERT INTO monitoring_samples (ts, load_kwh, buy_kwh, source_csv, ingested_at)
            VALUES (?, ?, ?, 'characterization', '2026-05-03T00:00:00Z')
            """,
            rows,
        )
        conn.commit()

        recalc_cost_daily_from(
            conn,
            start_date="2026-05-01",
            end_ts="2026-05-03T00:00:00",
            policy=DailyCostPolicy(
                day_rate_yen_per_kwh=31.0,
                tariff_mode="night8_tiered",
                tariff=(ElectricityRates("2000-01-01", 1.0, 2.0, 3.0, 4.0),),
            ),
            updated_at="2026-05-03T00:00:00Z",
        )

        actual = conn.execute(
            "SELECT date, self_consumption_kwh, savings_yen FROM cost_daily ORDER BY date"
        ).fetchall()
        assert [tuple(row) for row in actual] == [
            ("2026-05-01", 2.0, 5.0),
            ("2026-05-02", 0.0, 0.0),
        ]
    finally:
        conn.close()


def test_recalc_cost_daily_empty_input_writes_no_rows(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "solar.db")
    try:
        ensure_schema(conn)

        recalc_cost_daily_from(
            conn,
            start_date="2026-05-01",
            end_ts="2026-05-03T00:00:00",
            policy=DailyCostPolicy(day_rate_yen_per_kwh=31.0, tariff_mode="night8_tiered"),
            updated_at="2026-05-03T00:00:00Z",
        )

        assert conn.execute("SELECT COUNT(*) FROM cost_daily").fetchone()[0] == 0
    finally:
        conn.close()


def test_upsert_battery_daily_metrics_fallbacks_to_night_plan_result(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        summary_path = tmp_path / "kpnet_summary.json"
        summary_path.write_text(
            """
            {
              "night_charge_plan": {
                "forecast_date": "2026-05-03",
                "target_soc_7_percent_raw": 15.4,
                "required_night_charge_kwh": 0.0
              }
            }
            """.strip(),
            encoding="utf-8",
        )
        night_plan_path = tmp_path / "night_charge_plan.json"
        night_plan_path.write_text(
            """
            {
              "forecast": {"date": "2026-05-03"},
              "result": {
                "required_night_charge_kwh": 0.7668890711637568,
                "predicted_midday_surplus_kwh": 4.7620196164713535,
                "target_soc_7_percent": 10.0
              }
            }
            """.strip(),
            encoding="utf-8",
        )

        upsert_battery_daily_metrics(
            conn,
            summary_path=summary_path,
            updated_at="2026-05-03T00:00:00Z",
            night_plan_path=night_plan_path,
        )
        row = conn.execute(
            """
            SELECT date, setting_soc_target_percent, night_charge_kwh, pv_charge_end_soc_percent, pv_charge_end_at
            FROM battery_daily_metrics
            WHERE date='2026-05-03'
            """
        ).fetchone()
        assert row is not None
        # summary値が優先される
        assert float(row[1]) == pytest.approx(15.4)
        assert float(row[2]) == pytest.approx(0.0)
        # 太陽光充電終了時SOCは実測CSVから再計算するため、ここでは未設定
        assert row[3] is None
        assert row[4] is None
    finally:
        conn.close()


def test_upsert_battery_daily_metrics_records_source_provenance(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        summary_path = tmp_path / "20260705-010203" / "kpnet_summary.json"
        summary_path.parent.mkdir()
        summary_path.write_text(
            """
            {
              "run_id": "20260705-010203",
              "setting_results": [
                {"profile": "night-green", "status": "applied", "changed_fields": ["socChargeMode"]}
              ],
              "night_charge_plan": {
                "forecast_date": "2026-07-05",
                "target_soc_7_percent_raw": 44.0,
                "required_night_charge_kwh": 1.2
              }
            }
            """.strip(),
            encoding="utf-8",
        )
        night_plan_path = tmp_path / "night_charge_plan.json"
        night_plan_path.write_text(
            """
            {
              "forecast": {"date": "2026-07-05"},
              "plan_quality": {"status": "normal", "should_apply": true},
              "result": {
                "required_night_charge_kwh": 1.2,
                "predicted_midday_surplus_kwh": 2.3,
                "target_soc_7_percent": 44.0
              }
            }
            """.strip(),
            encoding="utf-8",
        )

        upsert_battery_daily_metrics(
            conn,
            summary_path=summary_path,
            updated_at="2026-07-05T01:10:00Z",
            night_plan_path=night_plan_path,
            slot="03",
        )
        row = conn.execute(
            """
            SELECT settings_run_id, source_doc_id, source_status, source_profile,
                   plan_quality_status, plan_should_apply
            FROM battery_daily_metrics
            WHERE date='2026-07-05'
            """
        ).fetchone()
        assert row is not None
        assert tuple(row) == (
            "20260705-010203",
            "20260705-010203-03-00-night-green",
            "applied",
            "night-green",
            "normal",
            1,
        )
    finally:
        conn.close()


def test_upsert_battery_daily_metrics_ignores_unsafe_night_plan_result(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        summary_path = tmp_path / "kpnet_summary.json"
        summary_path.write_text(
            """
            {
              "night_charge_plan": {
                "forecast_date": "2026-05-03"
              }
            }
            """.strip(),
            encoding="utf-8",
        )
        night_plan_path = tmp_path / "night_charge_plan.json"
        night_plan_path.write_text(
            """
            {
              "forecast": {"date": "2026-05-03"},
              "plan_quality": {"should_apply": false},
              "result": {
                "required_night_charge_kwh": 9.9,
                "predicted_midday_surplus_kwh": 8.8,
                "target_soc_7_percent": 77.0
              }
            }
            """.strip(),
            encoding="utf-8",
        )

        upsert_battery_daily_metrics(
            conn,
            summary_path=summary_path,
            updated_at="2026-05-03T00:00:00Z",
            night_plan_path=night_plan_path,
        )
        row = conn.execute(
            """
            SELECT setting_soc_target_percent, night_charge_kwh
            FROM battery_daily_metrics
            WHERE date='2026-05-03'
            """
        ).fetchone()
        assert row is not None
        assert row[0] is None
        assert row[1] is None
    finally:
        conn.close()


def test_recalc_battery_pv_charge_end_soc_uses_latest_solar_charge_sample_per_day(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO battery_daily_metrics(date, setting_soc_target_percent, night_charge_kwh, pv_charge_end_soc_percent, pv_charge_end_at, updated_at)
            VALUES
              ('2026-05-01', 20, 1.0, NULL, NULL, '2026-05-02T00:00:00Z'),
              ('2026-05-02', 10, 0.5, NULL, NULL, '2026-05-02T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO monitoring_samples(ts, pv_kwh, charge_kwh, soc_percent, ingested_at)
            VALUES
              ('2026-05-01T12:00:00', 1.0, 0.5, 60, 'x'),
              ('2026-05-01T15:00:00', 0.2, 0.1, 75, 'x'),
              ('2026-05-01T23:30:00', 0.0, 0.0, 55, 'x'),
              ('2026-05-02T10:00:00', 1.0, 0.0, 35, 'x'),
              ('2026-05-02T11:00:00', 1.2, 0.3, 45, 'x'),
              ('2026-05-02T23:59:00', 0.0, 0.0, 25, 'x')
            """
        )
        conn.commit()

        updated = recalc_battery_pv_charge_end_soc_for_dates(conn, dates={"2026-05-01", "2026-05-02"}, updated_at="2026-05-03T00:00:00Z")
        assert updated == 2
        rows = conn.execute(
            "SELECT date, pv_charge_end_soc_percent, pv_charge_end_at FROM battery_daily_metrics ORDER BY date"
        ).fetchall()
        assert float(rows[0][1]) == pytest.approx(75.0)
        assert rows[0][2] == "2026-05-01T15:00:00"
        assert float(rows[1][1]) == pytest.approx(45.0)
        assert rows[1][2] == "2026-05-02T11:00:00"
    finally:
        conn.close()


def test_forecast_daily_values_from_plan_prefers_final_pv_contract() -> None:
    values = ops._forecast_daily_values_from_plan(
        {
            "forecast": {"date": " 2026-05-03 ", "sun_hours": 3.5, "temp_c": 22.0},
            "result": {"final_pv_forecast_source": "physical_pv_forecast"},
            "pv_array_forecast": {
                "totals": {"total_kwh": 9.9},
                "calibration": {"factor": 0.8, "effective_factor": 0.9},
            },
            "daytime_soc_optimization": {"hourly_pv_forecast_kwh": {"7": 1.2}},
        }
    )

    assert values["forecast_date"] == "2026-05-03"
    assert values["pv_totals"]["total_kwh"] == 1.2
    assert values["pv_totals"]["morning_kwh"] == 1.2
    assert values["pv_totals"]["midday_kwh"] == 0.0
    assert values["pv_totals"]["evening_kwh"] == 0.0
    assert values["pv_calibration_factor"] == 0.9
    assert values["forecast_source"] == "physical_pv_forecast"


def test_hourly_forecast_rows_from_plan_adds_persistence_metadata() -> None:
    rows = ops._hourly_forecast_rows_from_plan(
        {
            "forecast": {"date": "2026-05-03"},
            "daytime_soc_optimization": {
                "hourly_pv_forecast_kwh": {"7": 1.2},
                "hourly_load_forecast_kwh": {"7": 0.8},
            },
        },
        ingested_at="2026-05-02T23:00:00Z",
    )

    assert rows == [
        {
            "date": "2026-05-03",
            "hour": 7,
            "forecast_pv_kwh": 1.2,
            "forecast_load_kwh": 0.8,
            "forecast_charge_kwh": 0.4,
            "forecast_weather_code": None,
            "forecast_precipitation_mm": None,
            "forecast_precipitation_probability": None,
            "forecast_cloud_cover": None,
            "forecast_shortwave_radiation_w_m2": None,
            "forecast_temp_c": None,
            "forecast_relative_humidity_percent": None,
            "forecast_dew_point_c": None,
            "forecast_wind_speed_10m": None,
            "source": "night-charge-plan-hourly",
            "updated_at": "2026-05-02T23:00:00Z",
            "interval_start": "2026-05-03T07:00:00+09:00",
            "interval_end": "2026-05-03T08:00:00+09:00",
            "forecast_soc_at": "2026-05-03T07:00:00+09:00",
        }
    ]


def test_ingest_sunshine_from_night_plan_persists_hourly_forecast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        night_plan_path = tmp_path / "night_charge_plan.json"
        night_plan_path.write_text(
            """
            {
              "forecast": {
                "date": "2026-05-03",
                "sun_hours": 3.5,
                "temp_c": 22.0,
                "hourly_weather": [
                  {
                    "time": "2026-05-03T07:00",
                    "hour": 7,
                    "weather_code": 61,
                    "precipitation_mm": 0.8,
                    "precipitation_probability": 92,
                    "cloud_cover": 100,
                    "shortwave_radiation_w_m2": 88
                  },
                  {
                    "time": "2026-05-03T08:00",
                    "hour": 8,
                    "weather_code": 3,
                    "precipitation_mm": 0,
                    "precipitation_probability": 30,
                    "cloud_cover": 80,
                    "shortwave_radiation_w_m2": 220
                  }
                ]
              },
              "result": {
                "final_pv_forecast_source": "physical_pv_forecast"
              },
              "pv_array_forecast": {
                "source": "open_meteo_gti",
                "totals": {
                  "total_kwh": 9.9,
                  "morning_kwh": 9.9,
                  "midday_kwh": 9.9,
                  "evening_kwh": 9.9
                }
              },
              "daytime_soc_optimization": {
                "hourly_pv_forecast_kwh": {"7": 1.2, "8": 0.3, "10": 2.0, "16": 0.5},
                "hourly_load_forecast_kwh": {"7": 0.8, "8": 0.9, "10": 0.4, "16": 0.2}
              }
            }
            """.strip(),
            encoding="utf-8",
        )

        ingest_sunshine_from_night_plan(
            conn,
            night_plan_path=night_plan_path,
            ingested_at="2026-05-02T23:00:00Z",
        )

        rows = conn.execute(
            """
            SELECT date, hour, forecast_pv_kwh, forecast_load_kwh, forecast_charge_kwh,
                   forecast_weather_code, forecast_precipitation_mm,
                   forecast_precipitation_probability, forecast_cloud_cover,
                   forecast_shortwave_radiation_w_m2
            FROM forecast_hourly
            ORDER BY hour
            """
        ).fetchall()
        assert [(r["date"], r["hour"]) for r in rows] == [
            ("2026-05-03", 7),
            ("2026-05-03", 8),
            ("2026-05-03", 10),
            ("2026-05-03", 16),
        ]
        assert rows[0]["forecast_pv_kwh"] == pytest.approx(1.2)
        assert rows[0]["forecast_load_kwh"] == pytest.approx(0.8)
        assert rows[0]["forecast_charge_kwh"] == pytest.approx(0.4)
        assert rows[0]["forecast_weather_code"] == 61
        assert rows[0]["forecast_precipitation_mm"] == pytest.approx(0.8)
        assert rows[0]["forecast_precipitation_probability"] == pytest.approx(92.0)
        assert rows[0]["forecast_cloud_cover"] == pytest.approx(100.0)
        assert rows[0]["forecast_shortwave_radiation_w_m2"] == pytest.approx(88.0)
        assert rows[1]["forecast_charge_kwh"] == pytest.approx(0.0)
        assert rows[1]["forecast_weather_code"] == 3
        daily = conn.execute(
            """
            SELECT forecast_pv_total_kwh, forecast_pv_morning_kwh,
                   forecast_pv_midday_kwh, forecast_pv_evening_kwh, source
            FROM sunshine_daily
            WHERE date = '2026-05-03'
            """
        ).fetchone()
        assert daily["forecast_pv_total_kwh"] == pytest.approx(4.0)
        assert daily["forecast_pv_morning_kwh"] == pytest.approx(1.5)
        assert daily["forecast_pv_midday_kwh"] == pytest.approx(2.0)
        assert daily["forecast_pv_evening_kwh"] == pytest.approx(0.5)
        assert daily["source"] == "physical_pv_forecast"
    finally:
        conn.close()


def test_recalc_model_hit_rates_updates_all_params(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        night_plan_path = tmp_path / "night_charge_plan.json"
        night_plan_path.write_text(
            """
            {
              "coefficients": {
                "pv_kwh_per_sunhour": 1.45,
                "battery_round_trip_efficiency": 0.93
              }
            }
            """.strip(),
            encoding="utf-8",
        )
        upsert_model_parameters_from_plan(conn, night_plan_path=night_plan_path, updated_at="2026-05-03T00:00:00Z")
        conn.execute(
            """
            INSERT INTO sunshine_daily(date, forecast_hours, actual_hours, source, updated_at)
            VALUES
              ('2026-05-01', 5.0, 4.0, 'test', '2026-05-03T00:00:00Z'),
              ('2026-05-02', 6.0, 6.0, 'test', '2026-05-03T00:00:00Z')
            """
        )
        conn.commit()

        hit = recalc_model_hit_rates(conn, updated_at="2026-05-03T00:01:00Z")
        assert hit is not None
        assert 0.0 <= hit <= 1.0
        assert hit == pytest.approx(0.9444444444)

        rows = conn.execute("SELECT hit_rate FROM model_parameters ORDER BY name").fetchall()
        assert len(rows) == 2
        assert rows[0][0] == pytest.approx(hit)
        assert rows[1][0] == pytest.approx(hit)
    finally:
        conn.close()


def test_recalc_model_hit_rates_does_not_collapse_on_low_actual_days(tmp_path: Path) -> None:
    db_path = tmp_path / "solar.db"
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        night_plan_path = tmp_path / "night_charge_plan.json"
        night_plan_path.write_text(
            """
            {
              "coefficients": {
                "pv_kwh_per_sunhour": 1.45
              }
            }
            """.strip(),
            encoding="utf-8",
        )
        upsert_model_parameters_from_plan(conn, night_plan_path=night_plan_path, updated_at="2026-05-03T00:00:00Z")
        conn.execute(
            """
            INSERT INTO sunshine_daily(date, forecast_hours, actual_hours, source, updated_at)
            VALUES
              ('2026-05-01', 1.0, 0.2, 'test', '2026-05-03T00:00:00Z'),
              ('2026-05-02', 1.2, 0.3, 'test', '2026-05-03T00:00:00Z')
            """
        )
        conn.commit()

        hit = recalc_model_hit_rates(conn, updated_at="2026-05-03T00:01:00Z")
        assert hit is not None
        assert hit == pytest.approx(0.3666666667)
        assert hit > 0.0
    finally:
        conn.close()
