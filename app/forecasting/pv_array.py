from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from app.forecasting.pv_array_adapters import fetch_open_meteo_hourly
from app.forecasting.pv_array_calibration import (
    PvCalibrationInput,
    PvCalibrationPolicy,
    calibrate_performance_ratio_for,
)
from app.parsing.numbers import parse_csv_float


__all__ = [
    "PVArrayConfig",
    "PvCalibrationInput",
    "PvCalibrationPolicy",
    "calibrate_performance_ratio_for",
    "fetch_open_meteo_hourly",
    "load_pv_array_configs",
]


@dataclass(frozen=True)
class PVArrayConfig:
    name: str
    azimuth_deg: float
    tilt_deg: float
    capacity_kw: float
    # 公称出力から配線・変換・実運用の損失を差し引くため、PVの性能比を既定で適用する。
    performance_ratio: float = 0.82
    shading_factor: float = 1.0
    temp_coeff_per_deg: float = -0.0035


def load_pv_array_configs(path: Path | None = None) -> list[PVArrayConfig]:
    config_path = path or Path(os.getenv("PV_ARRAY_CONFIG_PATH", "config/pv_arrays.json"))
    if not config_path.exists():
        return []

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    rows = raw.get("arrays", raw) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError(f"PV array config must contain an arrays list: {config_path}")

    arrays: list[PVArrayConfig] = []
    for idx, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or f"array_{idx + 1}").strip()
        capacity_kw = parse_csv_float(item.get("capacity_kw"), default=0.0)
        if capacity_kw <= 0:
            continue
        arrays.append(
            PVArrayConfig(
                name=name,
                azimuth_deg=parse_csv_float(item.get("azimuth_deg")),
                tilt_deg=parse_csv_float(item.get("tilt_deg")),
                capacity_kw=capacity_kw,
                performance_ratio=parse_csv_float(item.get("performance_ratio"), default=0.82),
                shading_factor=parse_csv_float(item.get("shading_factor"), default=1.0),
                temp_coeff_per_deg=parse_csv_float(item.get("temp_coeff_per_deg"), default=-0.0035),
            )
        )
    return arrays


def _array_hourly_kwh(
    rows: list[dict[str, Any]],
    *,
    array: PVArrayConfig,
    calibration_factor: float = 1.0,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    effective_pr = array.performance_ratio * calibration_factor
    for row in rows:
        dt = row.get("time")
        if not isinstance(dt, datetime):
            continue
        gti = max(0.0, parse_csv_float(row.get("gti_w_m2"), default=0.0))
        temp_c = parse_csv_float(row.get("temp_c"), default=25.0)
        temp_factor = max(0.0, 1.0 + array.temp_coeff_per_deg * (temp_c - 25.0))
        # Open-Meteo hourly GTI is a preceding-hour mean W/m2 value.
        # For a one-hour interval, W/m2 / 1000 is approximately kWh/m2.
        kwh = array.capacity_kw * (gti / 1000.0) * effective_pr * array.shading_factor * temp_factor
        out.append(
            {
                "time": dt,
                "kwh": max(0.0, kwh),
                "gti_w_m2": gti,
                "temp_c": temp_c,
            }
        )
    return out
