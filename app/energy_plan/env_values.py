"""Tolerant environment parsing shared by Energy Plan modules.

Unlike app.configuration.environment, an unknown boolean means false and a malformed
or non-finite number falls back to its default, so planning never stops on a typo.
"""

from __future__ import annotations

import math
import os

from app.configuration.environment import TRUE_VALUES


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    return default if not raw else raw in TRUE_VALUES


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def _env_float_clamped(name: str, default: float, *, min_value: float, max_value: float) -> float:
    return max(min_value, min(max_value, _env_float(name, default)))
