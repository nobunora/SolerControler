"""Compatibility exports for the PV-array forecast model.

New code should import from :mod:`app.forecasting.pv_array`.
"""

from app.forecasting.pv_array import (
    PVArrayConfig,
    PvCalibrationInput,
    PvCalibrationPolicy,
    calibrate_performance_ratio_for,
    fetch_open_meteo_hourly,
    load_pv_array_configs,
)

__all__ = [
    "PVArrayConfig", "PvCalibrationInput", "PvCalibrationPolicy",
    "calibrate_performance_ratio_for", "fetch_open_meteo_hourly", "load_pv_array_configs",
]
