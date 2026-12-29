"""Immutable original reads tolerate transient failures, never unbounded retries."""
import time

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout

from scripts import validate_forecast_display_evidence as evidence
from scripts.validate_forecast_display_evidence import _read_original_with_retry, _reload_original_metadata


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    recorded = []
    monkeypatch.setattr(evidence.time, "sleep", recorded.append)
    return recorded


def test_one_read_timeout_recovers_without_sdk_retry_or_changed_request(capsys):
    calls = []
    class Blob:
        def reload(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise ReadTimeout()
    _reload_original_metadata(Blob(), deadline=time.monotonic() + 60)
    assert len(calls) == 2
    assert all(call == {"timeout": 10, "retry": None} for call in calls)
    assert "retry=1 cause=ReadTimeout" in capsys.readouterr().out


@pytest.mark.parametrize("error,expected", [(ReadTimeout, 3), (RequestsConnectionError, 3), (ValueError, 1)])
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


def test_two_failures_recover_with_backoff_and_one_log_line_each(waits, capsys):
    timeouts = []

    def read(timeout):
        timeouts.append(timeout)
        if len(timeouts) < 3:
            raise ReadTimeout()
        return b"original"

    assert _read_original_with_retry(read, stage="download", deadline=time.monotonic() + 60) == b"original"
    assert timeouts == [10, 10, 10]
    assert waits == [1.0, 2.0]
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[1] for line in lines] == ["retry=1", "retry=2"]
    assert all("stage=download" in line for line in lines)


def test_no_wait_when_the_total_budget_cannot_hold_another_attempt(waits):
    def read(_timeout):
        raise ReadTimeout()

    with pytest.raises(ReadTimeout):
        _read_original_with_retry(read, stage="metadata", deadline=time.monotonic() + 0.5)
    assert waits == []
