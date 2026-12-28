"""配備前に、このcheckoutの読取りコードを本物のFirestoreへ読み取り専用で通す。

模擬データベースでは分からない、索引不足・SDKの変換失敗・応答の形の違いを配備前に見つける。
標準出力には検査名・結果・読取り件数・例外の型と場所だけを出し、値や識別子は出さない。
終了コード: 0=成功、1=コードと本番の不整合、2=通信や認証のため未確認(成功として扱わない)。
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import grpc  # type: ignore[import-untyped]
from google.api_core import exceptions as api_errors
from google.api_core.retry import Retry
from google.auth.exceptions import GoogleAuthError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.dashboard import revision_window, snapshots  # noqa: E402
from app.dashboard.data import load_dashboard_slice  # noqa: E402
from app.dashboard.firestore_repository import (  # noqa: E402
    _firestore_bounds, _firestore_plans_by_date, _read_latest_pv_forecast_diagnostics_from_firestore,
)
from app.dashboard.revision_changes import (  # noqa: E402
    SOURCES, NativeRevisionChanges, RevisionResetRequired, RevisionState, timestamp,
)
from app.dashboard.revision_reader import RevisionReader  # noqa: E402
from app.operations.firestore import open_firestore  # noqa: E402

READ_LIMIT = 1000
TOTAL_SECONDS = 60.0
CALL_SECONDS = 10.0
READ_CALLS = ("run_query", "run_aggregation_query", "batch_get_documents")
TRANSIENT = (
    api_errors.ServiceUnavailable, api_errors.GatewayTimeout, api_errors.InternalServerError, api_errors.BadGateway,
    api_errors.TooManyRequests, api_errors.Aborted, api_errors.RetryError, api_errors.Unauthenticated,
    GoogleAuthError, ConnectionError, TimeoutError,
)
TRANSIENT_CODES = (
    grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.INTERNAL,
    grpc.StatusCode.RESOURCE_EXHAUSTED, grpc.StatusCode.ABORTED, grpc.StatusCode.UNAUTHENTICATED,
)


class ReadOnlyViolation(RuntimeError):
    """読取り以外の呼出し。送信前に止める。"""


class ReadBudgetExceeded(RuntimeError):
    """読取り件数の上限を超えた。"""


class UnexpectedShape(RuntimeError):
    """応答の形が違う。文言は固定の説明だけにする。"""


def is_transient(error: BaseException) -> bool:
    if isinstance(error, grpc.RpcError) and callable(getattr(error, "code", None)):
        return error.code() in TRANSIENT_CODES
    return isinstance(error, TRANSIENT)


class ReadGuard:
    """全ての通信が通る関所。読取りだけを許し、期限・課金件数・握りつぶされた例外を管理する。"""

    def __init__(self, *, read_limit: int = READ_LIMIT, seconds: float = TOTAL_SECONDS) -> None:
        self.read_limit = read_limit
        self.deadline = time.monotonic() + seconds
        self.reads = 0
        self.violation: RuntimeError | None = None
        self.failures: dict[str, BaseException] = {}
        self._lock = threading.Lock()

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("firestore read check deadline exceeded")
        return left

    def timeout(self) -> float:
        return min(4.0, self.remaining())

    def begin(self) -> None:
        self.failures = {}

    def reject(self, error: RuntimeError) -> RuntimeError:
        # 呼出し元が例外を握りつぶしても、不合格として残す。
        self.violation = self.violation or error
        return error

    def charge(self, count: int) -> None:
        with self._lock:
            self.reads += count
            exceeded = self.reads > self.read_limit
        if exceeded:
            raise self.reject(ReadBudgetExceeded("read budget exceeded"))

    def options(self, options: dict[str, Any]) -> dict[str, Any]:
        given = options.get("timeout")
        limit = float(given) if isinstance(given, (int, float)) else CALL_SECONDS
        # SDK内部の再試行は期限と件数を見えなくするため使わない。
        return {**options, "timeout": min(limit, CALL_SECONDS, self.remaining()), "retry": None}

    def watch(self, key: str, stream: Any) -> Iterator[Any]:
        """失敗を記録し、同じ要求が後で成功したら取り消す。"""
        try:
            yield from stream()
        except GeneratorExit:
            pass  # 先頭だけ読んで閉じる問い合わせは成功として扱う。
        except (ReadOnlyViolation, ReadBudgetExceeded):
            raise
        except Exception as error:
            self.failures[key] = error
            raise
        self.failures.pop(key, None)


class _GuardedStream:
    def __init__(self, rows: Iterator[Any], cancel: Callable[[], Any]) -> None:
        self.rows, self.cancel = rows, cancel

    def __iter__(self) -> Iterator[Any]:
        return self.rows


class GuardedTransport:
    """変更通知の受信だけを通す。"""

    def __init__(self, native: Any, guard: ReadGuard) -> None:
        self._native, self._guard = native, guard
        # SDKは再試行の判定のためだけにこの2つの_retryを見る。
        never = SimpleNamespace(_retry=Retry(predicate=lambda _error: False))
        self.run_query = self.run_aggregation_query = never

    def listen(self, requests: Any, *, timeout: float, metadata: Any) -> _GuardedStream:
        guard = self._guard

        def counted_requests() -> Iterator[Any]:
            for request in requests:
                with guard._lock:
                    guard.reads += 1  # 対象ごとに最低1件と見積もる。
                yield request

        native = self._native.listen(counted_requests(), timeout=min(timeout, guard.remaining()), metadata=metadata)

        def events() -> Iterator[Any]:
            for event in native:
                if "document_change" in event:
                    guard.charge(1)
                yield event

        return _GuardedStream(guard.watch("listen", events), native.cancel)

    def __getattr__(self, name: str) -> Any:
        raise self._guard.reject(ReadOnlyViolation("blocked transport call"))


class GuardedApi:
    """SDKの低レベルAPIの代わり。set・update・delete・batch・transactionはここで全て止まる。"""

    def __init__(self, native: Any, guard: ReadGuard) -> None:
        self._native, self._guard = native, guard
        self._transport = GuardedTransport(native._transport, guard)

    def __getattr__(self, name: str) -> Any:
        if name not in READ_CALLS:
            raise self._guard.reject(ReadOnlyViolation("blocked non-read call"))

        def call(request: Any = None, **options: Any) -> Iterator[Any]:
            def responses() -> Iterator[Any]:
                self._guard.charge(1)  # 0件の問い合わせも1件として課金される。
                free = 1
                native = getattr(self._native, name)
                for response in native(request=request, **self._guard.options(options)):
                    billed = _billed(name, response)
                    self._guard.charge(max(0, billed - free))
                    free = max(0, free - billed)
                    yield response

            return self._guard.watch(f"{name}:{request!r}", responses)

        return call


def _billed(name: str, response: Any) -> int:
    if name == "run_aggregation_query":
        # 件数の集計は、数えた索引1000件ごとに1件。
        fields = response.result.aggregate_fields if "result" in response else {}
        return max([1, *(-(-int(value.integer_value) // 1000) for value in fields.values())])
    if name == "batch_get_documents":
        return int("found" in response or "missing" in response)
    return int("document" in response)


def guard_client(client: Any, guard: ReadGuard) -> Any:
    """clientの通信口を差し替える。差し替わらないSDKなら、読まずに止める。"""
    guarded = GuardedApi(client._firestore_api, guard)
    client._firestore_api_internal = guarded
    if client._firestore_api is not guarded:
        raise guard.reject(ReadOnlyViolation("read-only guard could not be installed"))
    return client


def require(condition: bool, label: str) -> None:
    if not condition:
        raise UnexpectedShape(label)


def _number_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))


def check_dashboard_slice(client: Any, guard: ReadGuard) -> None:
    """実績がある最新の1日だけを、画面と同じ経路で読む。"""
    day = _newest_day(client)
    os.environ["DATA_BACKEND"] = "firestore"  # sqliteへ切り替わると検査にならない。
    result = load_dashboard_slice(ROOT / "unused.sqlite", end_date=day, window_days=1, include_static=False, client=client)
    rows = result.data.forecast_hourly
    require(bool(rows), "dashboard hourly rows are missing")
    require(all(isinstance(row.get("date"), str) and len(row["date"]) == 10 and str(row.get("hour")).isdigit() for row in rows),
            "dashboard hourly key types")
    require(all(_number_or_none(row.get(name)) for row in rows for name in ("forecast_pv_kwh", "actual_load_kwh")),
            "dashboard hourly value types")
    require(bool(result.data.energy_daily) and all("date" in row for row in result.data.energy_daily), "dashboard daily rows are missing")
    # include_staticの全件読みは避け、文書IDで読む2件だけを同じ関数で通す。
    require(isinstance(_firestore_plans_by_date(client, [day]), dict), "night plan documents")
    require(isinstance(_read_latest_pv_forecast_diagnostics_from_firestore(client), dict), "latest plan document")


def _newest_day(client: Any) -> str:
    oldest, newest = _firestore_bounds(client, "monitoring_samples", "ts")
    require(oldest is not None and newest is not None, "monitoring samples have no bounds")
    return str(newest)


class _CountedWindow(revision_window.RecentRevisionWindow):
    """空の土台と比べるため件数は合わない。件数集計が全対象で成立したことだけを確かめる。"""

    counts_checked = False

    def _verify_counts(self, state: RevisionState, reader: RevisionReader) -> None:
        with contextlib.suppress(RevisionResetRequired):
            super()._verify_counts(state, reader)
        self.counts_checked = True


@contextlib.contextmanager
def _one_recent_day() -> Iterator[None]:
    """読取り件数を抑えるため、検査の間だけ最近の範囲を4日から当日以降へ縮める。"""
    original = revision_window.RECENT_DAYS
    revision_window.RECENT_DAYS = 1
    try:
        yield
    finally:
        revision_window.RECENT_DAYS = original


def check_recent_window(client: Any, guard: ReadGuard) -> None:
    """実績取込みの照合と同じ問い合わせ・件数集計・変更通知を、空の土台から1回通す。"""
    now = datetime.now(timezone.utc)
    # 書込み時刻の下限を日本時間の表記でも未来に置き、直前の大量書込みで件数が増えないようにする。
    ahead = timestamp(now + timedelta(hours=12))
    empty: dict[str, dict[str, Any]] = {name: {} for name in SOURCES}
    base = RevisionState(empty, ahead, full_read_time=ahead, window_read_time=timestamp(now - timedelta(days=1)))
    window = _CountedWindow(client, guard.timeout)
    with _one_recent_day():
        state = window.start(base)
    require(window.counts_checked, "document counts were not checked")
    require(all(state.rows[name] for name in ("model_parameters", "settings_events")), "model or settings rows are missing")
    for name, rows in state.rows.items():
        root = SOURCES[name][0][0]
        require(all(isinstance(row["fields"].get(root), str) and row["updated"] for row in rows.values()), f"{name} projected fields")
    # コレクションをそのまま渡した過去の失敗は、実SDKで監視を始めるこの行で見つかる。
    refreshed, stats = NativeRevisionChanges(client).refresh(state, guard.deadline)
    require(stats["listen_targets"] == len(state.watch) and bool(refreshed.resume_token), "revision listen result")


def check_revision_epoch(client: Any, guard: ReadGuard) -> None:
    """公開前の版の確認で使うselect・順序・ページ読みを、1日分だけ通す。"""
    control = snapshots._EpochReadControl(guard.deadline)
    reader = RevisionReader(client, control.timeout)
    recorder = snapshots._EpochRecorder(control.timeout, frozenset(), None, read_count=1, cached_reads=0)
    bounds = snapshots._read_epoch_window(client, reader, control, recorder, history_scope=False)
    require(isinstance(bounds.end, date), "revision bounds")
    day = date.fromisoformat(_newest_day(client))
    window = snapshots._EpochWindow(day, day, day, None)
    # 上限付き・ページ分割・入れ子の項目の選択を1つずつ代表させる。
    for name in ("sunshine_daily", "forecast_hourly", "night_charge_plans"):
        pages, _analog, _repeated, _reused = snapshots._read_epoch_dated_source(
            name, client=client, reader=reader, window=window, revision_snapshot=None)
        for page in pages:
            recorder.record(name, page)
            require(all(isinstance((row.to_dict() or {}).get("date"), str) for row in page), f"{name} projected date")
    require(bool(recorder.components()), "revision components are missing")


Check = Callable[[Any, ReadGuard], None]
CHECKS: tuple[tuple[str, Check], ...] = (
    ("dashboard_slice", check_dashboard_slice),
    ("recent_window", check_recent_window),
    ("revision_epoch", check_revision_epoch),
)


def classify(error: Exception | None, guard: ReadGuard) -> tuple[str, BaseException | None]:
    """不整合はfailed、通信・認証・期限切れはinconclusive。途中で握りつぶされた例外も見る。"""
    if guard.violation is not None:
        return "failed", guard.violation
    observed = list(guard.failures.values())
    permanent = next((item for item in observed if not is_transient(item)), None)
    if permanent is not None:
        return "failed", permanent
    if observed:
        return "inconclusive", observed[0]
    if error is None:
        return "success", None
    if is_transient(error) or time.monotonic() >= guard.deadline:
        return "inconclusive", error
    return "failed", error


def describe(error: BaseException | None) -> str:
    """例外の文言には識別子や索引作成URLが入るため、型とリポジトリ内の場所だけを返す。"""
    if error is None:
        return ""
    places = [frame for frame in traceback.extract_tb(error.__traceback__)
              if Path(frame.filename).is_relative_to(ROOT) and Path(frame.filename) != Path(__file__)]
    place = f" at={Path(places[-1].filename).relative_to(ROOT).as_posix()}:{places[-1].lineno}" if places else ""
    label = f" detail={error}" if isinstance(error, (UnexpectedShape, ReadOnlyViolation, ReadBudgetExceeded)) else ""
    return f" error={type(error).__name__}{place}{label}"


def run_check(check: Check, client: Any, guard: ReadGuard) -> tuple[str, BaseException | None]:
    outcome: tuple[str, BaseException | None] = ("inconclusive", None)
    for _attempt in range(2):
        guard.begin()
        error: Exception | None = None
        # アプリのログには件数などの値が入るため、画面へ出さない。
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                check(client, guard)
            except Exception as caught:
                error = caught
        outcome = classify(error, guard)
        # 通信の失敗と、監視の途中終了だけを1回やり直す。
        retry = outcome[0] == "inconclusive" or isinstance(outcome[1], RevisionResetRequired)
        if not retry or time.monotonic() >= guard.deadline:
            break
    return outcome


def run_checks(client: Any, guard: ReadGuard, checks: tuple[tuple[str, Check], ...] = CHECKS) -> int:
    statuses = []
    for name, check in checks:
        before = guard.reads
        status, error = run_check(check, client, guard)
        statuses.append(status)
        print(f"[firestore-reads] {name}: {status} reads={guard.reads - before}{describe(error)}", flush=True)
        if guard.violation is not None:
            break
    overall = "failed" if "failed" in statuses else "inconclusive" if "inconclusive" in statuses else "success"
    print(f"[firestore-reads] result={overall} estimated_billed_reads={guard.reads} limit={guard.read_limit}", flush=True)
    return {"success": 0, "failed": 1, "inconclusive": 2}[overall]


def main() -> int:
    if os.getenv("FIRESTORE_EMULATOR_HOST"):
        print("[firestore-reads] result=inconclusive error=EmulatorConfigured", flush=True)
        return 2
    guard = ReadGuard()
    try:
        client = guard_client(open_firestore(), guard)
    except Exception as error:
        status, cause = classify(error, guard)
        print(f"[firestore-reads] result={status}{describe(cause)}", flush=True)
        return 2 if status == "inconclusive" else 1
    return run_checks(client, guard)


if __name__ == "__main__":
    raise SystemExit(main())
