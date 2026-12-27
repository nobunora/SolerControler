"""元データの版確認の読取順・回数・期限・ログ・結果を、関数分割の前後で固定する。

期待値は分割前のコードから採取した。読取の追加・順序変更・期限確認の増減・
ログの変更のどれが起きても、下の要約値が変わる。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from typing import Any

from google.api_core.exceptions import ServiceUnavailable
import pytest

from app.dashboard import incremental_revisions, revision_reader, snapshots
from app.dashboard.revision_reader import RevisionSnapshot
from test_dashboard_epoch_parallel import InlineExecutor, ObservedClient
from test_dashboard_publication_generation import RevisionDocument

STAMP = datetime(2026, 10, 11, 3, tzinfo=timezone.utc)
TICK = 0.001


class TracingClient(ObservedClient):
    """読取の形・順序・渡された期限をすべて記録する。"""

    def __init__(self) -> None:
        super().__init__()
        # 1ページ(512件)を超える最小限の件数で、ページ送りも通す。
        self.rows["monitoring_samples"] = self.rows["monitoring_samples"][:600]
        self.trace: list[Any] = []

    def read(self, query, kwargs):
        self.trace.append(["query", query.name, query.filters, query.field, query.cap, query.tail, query.after,
                           query.mask, round(kwargs["timeout"], 6), kwargs["read_time"].isoformat()])
        return super().read(query, kwargs)

    def get_all(self, refs, **kwargs):
        self.trace.append(["get_all", [ref.id for ref in refs], kwargs["field_paths"], round(kwargs["timeout"], 6)])
        return super().get_all(refs, **kwargs)


def _many(count: int, first: str = "2000-01-01") -> list[RevisionDocument]:
    start = datetime.fromisoformat(first)
    return [RevisionDocument(f"{index:05}", {"date": (start + timedelta(days=index)).date().isoformat()}, STAMP)
            for index in range(count)]


def _fail_source(client: TracingClient, name: str, error: Exception, times: int, *, bounds: bool = False) -> None:
    remaining = [times]

    def hook(query):
        # 範囲確認の読取(1件)と本体の読取を区別して失敗させる。
        if query.name == name and (query.cap == 1) == bounds and remaining[0]:
            remaining[0] -= 1
            raise error
    client.hook = hook


def _analog(client: TracingClient, value: str) -> None:
    client.rows["night_charge_plans"][1].value["decision_rationale"] = {
        "forecast_correction": {"recent_and_analog_hourly_floor": {"analog_day": value}}}


def _prepare(name: str, client: TracingClient) -> None:
    if name == "bounds_unavailable":
        for source in ("sunshine_daily", "cost_daily", "battery_daily_metrics", "forecast_hourly",
                       "monitoring_samples", "forecast_hourly_reconstructed"):
            client.rows[source] = []
    elif name == "native_revision_missing":
        client.rows["forecast_plans"][0].update_time = None
    elif name == "retry_recovers":
        _fail_source(client, "forecast_plans", ServiceUnavailable("一時障害"), 1)
    elif name == "retry_exhausted":
        _fail_source(client, "forecast_plans", ServiceUnavailable("継続障害"), 9)
    elif name == "bound_read_fails":
        _fail_source(client, "cost_daily", OSError("範囲読取の失敗"), 1, bounds=True)
    elif name == "source_read_fails":
        _fail_source(client, "monitoring_samples", OSError("本体読取の失敗"), 1)
    elif name == "unpaged_source_over_limit":
        client.rows["sunshine_daily"] = _many(3661)
    elif name == "cost_over_limit":
        client.rows["cost_daily"] = _many(3661)
    elif name == "no_analog":
        client.rows["night_charge_plans"][1].value.pop("decision_rationale")
    elif name == "invalid_analog":
        _analog(client, "日付ではない")
    elif name == "latest_plan_missing":
        client.rows["night_charge_plans"] = client.rows["night_charge_plans"][:2]


CASES: dict[str, list[dict[str, Any]]] = {
    "recent": [{"history_scope": False}],
    "recent_ignores_compare": [{"history_scope": False, "history_compare_before": "不正でも未使用"}],
    "history": [{"history_scope": True}],
    "history_compare": [{"history_scope": True, "history_compare_before": "2026-09-10"}],
    "history_excluded": [{"history_scope": True, "excluded_dates": frozenset({"2026-10-13", "2026-04-17"})}],
    "metrics_off": [{"history_scope": False, "emit_metrics": False}],
    "shared_snapshot": [{"history_scope": True, "history_compare_before": "2026-09-10"}, {"history_scope": False},
                        {"history_scope": True, "excluded_dates": frozenset({"2026-10-13"})}],
    "shared_snapshot_widens": [{"history_scope": False}, {"history_scope": True}],
    "incremental_manifest": [{"history_scope": True}],
    "incremental_fallback": [{"history_scope": True}],
    "no_analog": [{"history_scope": True}],
    "invalid_analog": [{"history_scope": True}],
    "latest_plan_missing": [{"history_scope": False}],
    "invalid_compare": [{"history_scope": True, "history_compare_before": "不正"}],
    "bounds_unavailable": [{"history_scope": True}],
    "native_revision_missing": [{"history_scope": True}],
    "retry_recovers": [{"history_scope": True}],
    "retry_exhausted": [{"history_scope": True}],
    "bound_read_fails": [{"history_scope": True}],
    "source_read_fails": [{"history_scope": True}],
    "unpaged_source_over_limit": [{"history_scope": True}],
    "cost_over_limit": [{"history_scope": False}],
    "deadline_already_over": [{"history_scope": True, "deadline": 0.0}],
    "deadline_not_finite": [{"history_scope": True, "deadline": float("nan")}],
    "deadline_during_bounds": [{"history_scope": True, "deadline": 100.0 + 12 * TICK}],
    "deadline_during_sources": [{"history_scope": True, "deadline": 100.0 + 45 * TICK}],
    "deadline_during_recording": [{"history_scope": True, "deadline": 100.0 + 100 * TICK}],
}


def observe(name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """逐次実行と、呼ぶたびに進む時計で、読取と期限確認の全順序を採取する。"""
    monkeypatch.setenv("DASHBOARD_AGGREGATION_CLOSE_DAY", "14")
    ticks = [0]

    def clock() -> float:
        ticks[0] += 1
        return 100.0 + ticks[0] * TICK

    sleeps: list[float] = []
    monkeypatch.setattr(snapshots, "ThreadPoolExecutor", InlineExecutor)
    monkeypatch.setattr(snapshots, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(incremental_revisions, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(revision_reader, "time", SimpleNamespace(sleep=lambda value: sleeps.append(round(value, 6))))
    traced = TracingClient()
    _prepare(name, traced)
    client: Any = traced
    if name.startswith("incremental_"):
        client = incremental_revisions.IncrementalRevisionClient.__new__(incremental_revisions.IncrementalRevisionClient)
        client.native, client.state = traced, None

        def metadata_view(_deadline):
            if name == "incremental_fallback":
                raise RuntimeError("差分読取の失敗")
            traced.documents_read = 0
            return traced, {"document_reads": 0, "mode": "delta"}
        client.metadata_view = metadata_view
    session = RevisionSnapshot() if name.startswith("shared_snapshot") else None
    results: list[Any] = []
    for view in CASES[name]:
        try:
            epoch = snapshots._read_dashboard_source_epoch(client, revision_snapshot=session, **view)
            # 辞書の並び順も含めて固定する。
            results.append(list(epoch.items()))
        except Exception as error:
            results.append([type(error).__name__, str(error)])
    return {"trace": traced.trace, "results": results, "logs": capsys.readouterr().out.splitlines(),
            "clock_reads": ticks[0], "sleeps": sleeps}


def summarize(observed: dict[str, Any]) -> tuple[int, int, int, str]:
    """(バックエンド読取回数, 期限確認回数, ログ行数, 全記録の要約値)。"""
    raw = json.dumps(observed, ensure_ascii=False, sort_keys=True).encode()
    return (len(observed["trace"]), observed["clock_reads"], len(observed["logs"]), hashlib.sha256(raw).hexdigest()[:16])


EXPECTED: dict[str, tuple[int, int, int, str]] = {
    "recent": (27, 105, 1, "56ebbfc379e58d41"),
    "recent_ignores_compare": (27, 105, 1, "56ebbfc379e58d41"),
    "history": (28, 109, 1, "e671129c142b31f0"),
    "history_compare": (28, 109, 1, "37e8e2e4411ca063"),
    "history_excluded": (28, 109, 1, "b336a9f3386dc49c"),
    "metrics_off": (27, 105, 0, "e9537a2dc803c3a7"),
    "shared_snapshot": (64, 272, 3, "660a3b44e18235aa"),
    "shared_snapshot_widens": (55, 212, 2, "50a132d43efe9d50"),
    "incremental_manifest": (28, 109, 1, "93d6d7a29e1a7b99"),
    "incremental_fallback": (28, 109, 2, "396563068fa4b2b6"),
    "no_analog": (27, 106, 1, "42a4f6cc67fba9bd"),
    "invalid_analog": (20, 67, 0, "e14a332c83986a11"),
    "latest_plan_missing": (27, 105, 1, "103982bc1abc2457"),
    "invalid_compare": (12, 40, 0, "65fc1925aaf5d154"),
    "bounds_unavailable": (12, 40, 0, "de333cd4a0e8f6e3"),
    "native_revision_missing": (28, 98, 0, "fe3ff2f4ad4f7f52"),
    "retry_recovers": (29, 112, 2, "b22a36b098ab260c"),
    "retry_exhausted": (20, 67, 3, "2b0bd5614fe27601"),
    "bound_read_fails": (3, 11, 0, "e30b095c0a8c95ed"),
    "source_read_fails": (22, 72, 0, "99b58a3b9682ef3f"),
    "unpaged_source_over_limit": (13, 43, 0, "cbfab02da43c120d"),
    "cost_over_limit": (27, 100, 0, "a6798644dd2dce83"),
    "deadline_already_over": (0, 1, 0, "0280575b5d9bc113"),
    "deadline_not_finite": (0, 0, 0, "e4d4fac2b78a57aa"),
    "deadline_during_bounds": (3, 12, 0, "7fddd955cd9a617f"),
    "deadline_during_sources": (13, 45, 0, "492586b2f8e6e09a"),
    "deadline_during_recording": (28, 100, 0, "800c7f8e63173676"),
}


@pytest.mark.parametrize("name", CASES)
def test_epoch_reads_deadlines_logs_and_results_are_unchanged(name, monkeypatch, capsys):
    assert summarize(observe(name, monkeypatch, capsys)) == EXPECTED[name]
