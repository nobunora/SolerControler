"""配備前のFirestore読取り検査が、書込みを止め、件数を数え、失敗を正しく分けることを確かめる。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import grpc
import pytest
from google.api_core import exceptions as api_errors
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from google.cloud.firestore_v1 import types

from app.dashboard import revision_window
from app.dashboard.revision_changes import RevisionResetRequired
from firestore_billing_fake import BillingFirestore
from revision_world import NOW, seed, write
from scripts import check_firestore_reads as reads

STAMP = datetime(2026, 12, 29, tzinfo=timezone.utc)


class NativeApi:
    """GAPICの代用。clientと問い合わせの組立ては実SDKをそのまま使う。"""

    def __init__(self):
        self.calls, self.documents, self.errors, self.count = [], 0, [], 0
        self._transport = SimpleNamespace(listen=lambda *_args, **_kwargs: None)

    def run_query(self, *, request, **options):
        self.calls.append(options)
        if self.errors:
            raise self.errors.pop(0)
        for index in range(self.documents):
            yield types.RunQueryResponse(read_time=STAMP, document=types.Document(
                name=f"{request['parent']}/items/{index}", create_time=STAMP, update_time=STAMP))
        if not self.documents:
            yield types.RunQueryResponse(read_time=STAMP)

    def batch_get_documents(self, *, request, **options):
        self.calls.append(options)
        for name in request["documents"]:
            yield types.BatchGetDocumentsResponse(missing=name, read_time=STAMP)

    def run_aggregation_query(self, *, request, **options):
        self.calls.append(options)
        yield types.RunAggregationQueryResponse(read_time=STAMP, result=types.AggregationResult(
            aggregate_fields={"documents": types.Value(integer_value=self.count)}))

    def commit(self, **_):
        raise AssertionError("a write reached the server")

    begin_transaction = batch_write = commit


def guarded(**limits):
    api, guard = NativeApi(), reads.ReadGuard(**limits)
    client = firestore.Client(project="test-owned", credentials=AnonymousCredentials())
    client._firestore_api_internal = api
    return reads.guard_client(client, guard), api, guard


@firestore.transactional
def _transaction(transaction, reference):
    transaction.set(reference, {"value": 1})


@pytest.mark.parametrize("write", [
    lambda client, ref: ref.set({"value": 1}),
    lambda client, ref: ref.create({"value": 1}),
    lambda client, ref: ref.update({"value": 1}),
    lambda client, ref: ref.delete(),
    lambda client, ref: client.collection("items").add({"value": 1}),
    lambda client, ref: client.batch().set(ref, {"value": 1}) or client.batch().commit(),
    lambda client, ref: _transaction(client.transaction(), ref),
])
def test_every_write_is_blocked_before_the_server(write):
    client, _, guard = guarded()
    # transactionは、開始を止められたSDKが後始末のValueErrorへ置き換える。
    with pytest.raises((reads.ReadOnlyViolation, ValueError)):
        write(client, client.collection("items").document("one"))
    assert isinstance(guard.violation, reads.ReadOnlyViolation)


def test_swallowed_write_still_fails_the_check(capsys):
    client, _, guard = guarded()

    def swallows(db, _guard):
        try:
            db.collection("items").document("one").set({"value": 1})
        except Exception:
            pass

    assert reads.run_checks(client, guard, (("swallows", swallows),)) == 1
    assert "error=ReadOnlyViolation" in capsys.readouterr().out


def test_reads_are_counted_as_they_are_billed_and_always_bounded():
    client, api, guard = guarded()
    assert list(client.collection("items").stream()) == []
    assert guard.reads == 1  # 0件でも1件。
    api.documents = 5
    assert len(client.collection("items").order_by("date").limit_to_last(5).get()) == 5
    assert guard.reads == 6
    list(client.get_all([client.collection("items").document(name) for name in ("a", "b")]))
    assert guard.reads == 8
    api.count = 22_001
    assert client.collection("items").count(alias="documents").get()[0][0].value == 22_001
    assert guard.reads == 31
    assert all(0 < options["timeout"] <= reads.CALL_SECONDS and options["retry"] is None for options in api.calls)


def test_budget_stops_an_unbounded_scan(capsys):
    client, api, guard = guarded(read_limit=10)
    api.documents = 1000
    checks = (("scan", lambda db, _guard: list(db.collection("items").stream())), ("next", lambda db, _guard: None))
    assert reads.run_checks(client, guard, checks) == 1
    output = capsys.readouterr().out
    assert guard.reads == 11 and "ReadBudgetExceeded" in output and "next:" not in output


def scan(db, _guard):
    list(db.collection("items").stream())


def swallowing_scan(db, _guard):
    try:
        scan(db, _guard)
    except Exception:
        pass


@pytest.mark.parametrize("check", [scan, swallowing_scan])
@pytest.mark.parametrize("errors,expected,calls", [
    ([], 0, 1),
    ([api_errors.ServiceUnavailable("private-project")], 0, 2),
    ([api_errors.ServiceUnavailable("private-project")] * 2, 2, 2),
    ([api_errors.DeadlineExceeded("private-project")] * 2, 2, 2),
    ([api_errors.FailedPrecondition("create index at private-project")], 1, 1),
    ([api_errors.InvalidArgument("private-project")], 1, 1),
])
def test_failures_are_classified_even_when_the_app_hides_them(check, errors, expected, calls, capsys):
    client, api, guard = guarded()
    api.errors = list(errors)
    assert reads.run_checks(client, guard, (("scan", check),)) == expected
    output = capsys.readouterr()
    assert len(api.calls) == calls
    assert "private-project" not in output.out + output.err
    assert ("result=success" in output.out) is (expected == 0)


def test_retry_inside_the_app_is_not_reported_as_a_problem():
    client, api, guard = guarded()
    api.errors = [api_errors.ServiceUnavailable("once")]

    def recovers(db, _guard):
        swallowing_scan(db, _guard)
        scan(db, _guard)

    assert reads.run_check(recovers, client, guard) == ("success", None)
    assert len(api.calls) == 2


def raises(error):
    def check(_client, _guard):
        raise error
    return check


@pytest.mark.parametrize("error,status", [
    (reads.UnexpectedShape("rows are missing"), "failed"),
    (AttributeError("_to_protobuf"), "failed"),
    (RevisionResetRequired("existence count mismatch"), "failed"),
    (TimeoutError("slow"), "inconclusive"),
])
def test_code_errors_fail_and_time_limits_are_inconclusive(error, status):
    assert reads.run_check(raises(error), object(), reads.ReadGuard())[0] == status


def test_total_time_limit_is_inconclusive():
    client, api, guard = guarded(seconds=0)
    assert reads.run_check(scan, client, guard)[0] == "inconclusive"
    assert api.calls == []


def test_listen_errors_use_the_grpc_status():
    class Broken(grpc.RpcError):
        def __init__(self, code):
            self.code = lambda: code

    assert reads.is_transient(Broken(grpc.StatusCode.UNAVAILABLE))
    assert not reads.is_transient(Broken(grpc.StatusCode.INVALID_ARGUMENT))


def test_listen_counts_targets_and_documents():
    _, _, guard = guarded()
    events = [types.ListenResponse(document_change={"document": {"name": "x"}, "target_ids": [1]}),
              types.ListenResponse(target_change={"target_ids": [1]})]

    def listen(requests, *, timeout, metadata):
        assert timeout <= 4 and len(list(requests)) == 2
        return _Stream(events)

    transport = reads.GuardedTransport(SimpleNamespace(listen=listen), guard)
    stream = transport.listen(iter(["a", "b"]), timeout=4, metadata=())
    assert list(stream) == events and guard.reads == 3
    stream.cancel()
    with pytest.raises(reads.ReadOnlyViolation):
        transport.commit


class _Stream(list):
    def cancel(self):
        pass


@pytest.fixture
def server(monkeypatch):
    world = BillingFirestore(NOW - timedelta(days=3))
    seed(world, dense=True, days=20)
    # 本番と同じく日別の実績を完成させ、監視実績への代替読みを起こさない。
    for day in list(world.history["dashboard_daily_metrics"]):
        write(world, "dashboard_daily_metrics", day, date=day, actual_pv_kwh=1.0, actual_load_kwh=48.0)
    world.clock = NOW
    # 本物の時計で範囲を決めるため、代用サーバーの「今」もテストの日付へ固定する。
    monkeypatch.setattr(reads, "datetime", SimpleNamespace(now=lambda _zone: NOW))
    monkeypatch.setattr("app.dashboard.revision_changes.age_seconds", lambda _value: 0.0)
    monkeypatch.setenv("DATA_BACKEND", "sqlite")
    world.billed.clear()
    return world


def test_real_checks_pass_within_the_read_budget(server, capsys):
    before = {name: len(rows) for name, rows in server.history.items()}
    guard = reads.ReadGuard()
    assert reads.run_checks(server, guard) == 0, capsys.readouterr().out
    assert len(server.listens) == 1
    assert server.total() < 600
    assert before == {name: len(rows) for name, rows in server.history.items()}
    assert revision_window.RECENT_DAYS == 4


def test_collection_passed_to_listen_is_a_failure(server, monkeypatch, capsys):
    # 2026-12-28の失敗: 監視へコレクションそのものを渡し、実SDKでだけ変換に失敗した。
    original = revision_window.WatchTarget
    monkeypatch.setattr(revision_window, "WatchTarget",
                        lambda name, _query, members: original(name, server.collection(name), members))
    assert reads.run_checks(server, reads.ReadGuard()) == 1
    assert "recent_window: failed reads=0 error=AttributeError" in capsys.readouterr().out


def test_missing_rows_are_a_failure(server, capsys):
    server.history.pop("model_parameters")
    assert reads.run_checks(server, reads.ReadGuard()) == 1
    assert "detail=model or settings rows are missing" in capsys.readouterr().out
