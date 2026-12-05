"""Immutable metadata reads tolerate one timeout, never unbounded retries."""
import time

import pytest
from requests.exceptions import ReadTimeout

from scripts.validate_forecast_display_evidence import _reload_original_metadata


def test_one_read_timeout_recovers_without_sdk_retry_or_changed_request(capsys):
    calls = []
    class Blob:
        def reload(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise ReadTimeout()
    _reload_original_metadata(Blob(), deadline=time.monotonic() + 60)
    assert len(calls) == 2
    assert all(call == {"timeout": 4, "retry": None} for call in calls)
    assert "retry=1 cause=ReadTimeout" in capsys.readouterr().out


@pytest.mark.parametrize("error,expected", [(ReadTimeout, 2), (ValueError, 1)])
def test_permanent_or_semantic_failure_remains_a_failure(error, expected):
    calls = []
    class Blob:
        def reload(self, **kwargs):
            calls.append(kwargs)
            raise error()
    with pytest.raises(error):
        _reload_original_metadata(Blob(), deadline=time.monotonic() + 60)
    assert len(calls) == expected


def test_expired_coordinator_budget_never_starts_another_request():
    class Blob:
        def reload(self, **_kwargs):
            pytest.fail("expired budget must not perform I/O")
    with pytest.raises(TimeoutError):
        _reload_original_metadata(Blob(), deadline=time.monotonic() - 1)
