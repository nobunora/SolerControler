from __future__ import annotations

import pytest

from app.energy_plan import env_values


@pytest.mark.parametrize(("raw", "expected"), [
    ("", True), ("  ", True), ("y", True), ("YES", True), ("on", True), ("1", True), ("0", False), ("typo", False),
])
def test_boolean_spellings_mean_the_same_in_every_planning_module(monkeypatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("PLAN_FLAG", raw)
    assert env_values._env_bool("PLAN_FLAG", True) is expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("", 5.0), (" 2.5 ", 2.5), ("typo", 5.0), ("nan", 5.0), ("inf", 5.0), ("99", 10.0), ("-1", 0.0),
])
def test_unusable_numbers_fall_back_before_clamping(monkeypatch, raw: str, expected: float) -> None:
    monkeypatch.setenv("PLAN_NUMBER", raw)
    assert env_values._env_float_clamped("PLAN_NUMBER", 5.0, min_value=0.0, max_value=10.0) == expected
