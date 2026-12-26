"""充電計画の各モジュールで共有する、誤記に寛容な環境変数の読み取り。

app.configuration.environment と異なり、不明な真偽値は偽、不正または有限でない数値は
既定値として扱い、入力ミスで計画が止まらないようにする。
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
