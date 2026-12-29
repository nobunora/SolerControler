"""保存済みの照合結果を土台に、最近の範囲と新しい書込みだけを読み直す。

古い日付の文書は次の3つで変化を検出する。どれかが合わなければ、呼出し元が全件照合へ戻す。
- 書込み時刻の項目が前回の照合以降の文書(日付は問わない。アプリの通常の書込みはすべて該当する)
- コレクション全体の件数(追加・削除)
- 修復ツールが残す全件照合の依頼(revision_full_check)
どれにも現れない書換えは、FULL_VERIFICATION_SECONDSごとの全件照合で検出する。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
import json
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.dashboard.revision_changes import (
    SETTINGS_TAIL, SOURCES, VALUE_SOURCES, RevisionResetRequired, RevisionState, WatchTarget, source_row, timestamp,
)
from app.dashboard.revision_full_check import full_check_requested_after
from app.dashboard.revision_manifest import parse_timestamp, timestamp_key
from app.dashboard.revision_reader import PAGE_SIZE, RevisionReader, RevisionSnapshot

# 予測ジョブが書き直す監視実績は当日を含む4日分。それより新しい日付には上限を設けない。
RECENT_DAYS = 4
# 書込み時刻は処理の開始時に決まり、保存はその後になる。ジョブの制限時間より長く重ねて読む。
STAMP_OVERLAP = timedelta(hours=2)
# 1つの集まりの書換えがこれを超えたら、範囲の照合をやめて全件を照合する。
STAMP_LIMIT = 2000
WINDOW_LIMIT = 24 * 1096
# 最近の範囲の読み直しの間隔。この間も、アプリの書込みと件数の変化は毎回確かめる。
WINDOW_REREAD_SECONDS = 6 * 3600
# 1回の処理の中で件数を数え直す間隔。監視は毎回行う。
RECOUNT_SECONDS = 60
# 手で直した古い行のような、時刻も件数も変わらない書換えだけのための保険。1回約22,000件を読む。
# 急ぐときは修復の依頼(revision_full_check)を残せば、次の取込みで全件を照合する。
FULL_VERIFICATION_SECONDS = 30 * 24 * 3600
# これより新しい照合結果は、課金が増えないうちに全コレクションの監視を再開できる。
RESUME_SECONDS = 25 * 60

# 各コレクションへの書込みが必ず残す時刻の項目。
STAMP_FIELDS = {
    "sunshine_daily": "updated_at", "battery_daily_metrics": "updated_at", "forecast_hourly": "updated_at",
    "forecast_hourly_snapshots": "ingested_at", "forecast_hourly_reconstructed": "forecast_reconstructed_at",
    "forecast_plans": "updated_at", "dashboard_daily_metrics": "updated_at", "night_charge_plans": "updated_at",
    "monitoring_samples": "ingested_at", "cost_daily": "updated_at",
}


def _run_all(readers: list[Callable[[], Any]]) -> list[Any]:
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="dashboard-window") as executor:
        return [future.result() for future in [executor.submit(reader) for reader in readers]]


class RecentRevisionWindow:
    def __init__(self, client: Any, timeout: Callable[[], float]):
        self.client, self.timeout = client, timeout
        self.document_reads = 0
        self.billed_reads = 0
        self.counted_at: tuple[int, int] = (0, 0)

    def full_check_requested(self, state: RevisionState) -> bool:
        """修復ツールの依頼が前回の全件照合より新しければTrue。確かめられないときは普段の照合を続ける。"""
        self.billed_reads += 2  # 読取時刻を決める1件と、依頼の1件。
        try:
            return full_check_requested_after(self.client, RevisionReader(self.client, self.timeout), state.verified_at)
        except Exception as error:
            print(json.dumps({"event": "dashboard_revision_full_check_unavailable", "severity": "WARNING",
                              "error_type": type(error).__name__}), flush=True)
            return False

    def start(self, state: RevisionState) -> RevisionState:
        """前回の照合結果を1つの時点へ進める。証明できなければRevisionResetRequiredを出す。"""
        reader = RevisionReader(self.client, self.timeout)
        self.billed_reads += 1  # 読取時刻を決める1件。
        first_day = (reader.read_time.astimezone(ZoneInfo("Asia/Tokyo")).date() - timedelta(days=RECENT_DAYS - 1)).isoformat()
        stamp_floor = (parse_timestamp(state.read_time).astimezone(timezone.utc) - STAMP_OVERLAP).strftime("%Y-%m-%dT%H:%M:%S")
        read_window = (reader.read_time - parse_timestamp(state.window_verified_at)).total_seconds() >= WINDOW_REREAD_SECONDS
        bounds = [(name, SOURCES[name][0][0], first_day, WINDOW_LIMIT) for name in STAMP_FIELDS]
        stamps = [(name, stamp_field, stamp_floor, STAMP_LIMIT) for name, stamp_field in STAMP_FIELDS.items()]
        ranges = (bounds if read_window else []) + stamps
        readers: list[Callable[[], Any]] = [partial(self._range, reader, *item) for item in ranges]
        settings = self.client.collection("settings_events").order_by("recorded_at")
        readers.append(lambda: reader.query(self.client.collection("model_parameters").order_by("name").limit(PAGE_SIZE + 1)))
        readers.append((lambda: reader.query(settings.limit_to_last(SETTINGS_TAIL), last=True)) if read_window else
                       (lambda: reader.query(settings.where("recorded_at", ">=", stamp_floor).limit(PAGE_SIZE))))
        found = _run_all(readers)
        rows = {name: dict(values) for name, values in state.rows.items()}
        for (name, bound_field, bound, _), snapshots in zip(ranges, found):
            if bound == first_day:
                # 最近の範囲は読んだ内容へ丸ごと置き換える。消えた文書もここで外れる。
                rows[name] = {key: row for key, row in rows[name].items() if str(row["fields"].get(bound_field, "")) < bound}
            rows[name].update(self._documents(name, snapshots))
        if len(found[-2]) > PAGE_SIZE:
            raise RevisionResetRequired("model parameters exceed one page")
        rows["model_parameters"] = self._documents("model_parameters", found[-2])
        newest = self._documents("settings_events", found[-1])
        rows["settings_events"] = newest if read_window else {**rows["settings_events"], **newest}
        watch = [WatchTarget(name, self.client.collection(name).where(bound_field, ">=", bound),
                             frozenset(key for key, row in rows[name].items() if str(row["fields"].get(bound_field, "")) >= bound))
                 for name, bound_field, bound, _ in bounds]
        watch.extend(WatchTarget(name, self.client.collection(name).where(stamp_field, ">=", bound),
                                 frozenset(snapshot.id for snapshot in snapshots))
                     for (name, stamp_field, bound, _), snapshots in zip(stamps, found[len(ranges) - len(stamps):]))
        # 監視へ渡せるのは問い合わせだけ。コレクションのままでは変換できず、毎回全件照合へ戻っていた。
        watch.append(WatchTarget("model_parameters", self.client.collection("model_parameters").order_by("name"), frozenset(rows["model_parameters"])))
        oldest = min((str(row["fields"]["recorded_at"]) for row in rows["settings_events"].values()), default="")
        watch.append(WatchTarget("settings_events", self.client.collection("settings_events").where("recorded_at", ">=", oldest),
                                 frozenset(rows["settings_events"])))
        read_time = timestamp(reader.read_time)
        result = RevisionState(rows, read_time, full_read_time=state.verified_at,
                               window_read_time=read_time if read_window else state.window_verified_at, watch=tuple(watch))
        self._verify_counts(result, reader)
        return result

    def verify_counts(self, state: RevisionState) -> None:
        """監視範囲の外で文書が増減していないことを、監視と同じ時点の件数で確かめる。"""
        if timestamp_key(state.read_time)[0] - self.counted_at[0] < RECOUNT_SECONDS:
            return
        snapshot = RevisionSnapshot()
        stamp = parse_timestamp(state.read_time)
        # 件数の照会が受け付ける時刻はマイクロ秒まで。
        snapshot.read_time = datetime(stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second,
                                      stamp.microsecond, tzinfo=timezone.utc)
        self._verify_counts(state, RevisionReader(self.client, self.timeout, snapshot))

    def _verify_counts(self, state: RevisionState, reader: RevisionReader) -> None:
        def count(name: str) -> int:
            query = self.client.collection(name).count(alias="documents")
            result = reader.run(lambda: query.get(timeout=self.timeout(), retry=reader.retry, read_time=reader.read_time))
            return int(result[0][0].value)

        counts = _run_all([partial(count, name) for name in STAMP_FIELDS])
        self.billed_reads += sum(max(1, -(-value // 1000)) for value in counts)
        different = {name: [len(state.rows[name]), value] for name, value in zip(STAMP_FIELDS, counts)
                     if len(state.rows[name]) != value}
        if different:
            raise RevisionResetRequired(f"document count changed outside the window: {different}")
        self.counted_at = timestamp_key(state.read_time)

    def _range(self, reader: RevisionReader, name: str, bound_field: str, bound: str, limit: int) -> list[Any]:
        query = self.client.collection(name).where(bound_field, ">=", bound).order_by(bound_field).order_by("__name__")
        if name not in VALUE_SOURCES:
            query = query.select(list(dict.fromkeys([*SOURCES[name][0], bound_field])))
        pages, repeated = reader.pages(query, bound_field, max_documents=limit, label=f"recent {name}")
        self.document_reads += repeated
        self.billed_reads += repeated
        return [snapshot for page in pages for snapshot in page]

    def _documents(self, name: str, snapshots: list[Any]) -> dict[str, dict[str, Any]]:
        self.document_reads += len(snapshots)
        self.billed_reads += max(1, len(snapshots))
        return {snapshot.id: source_row(name, snapshot.to_dict() or {}, timestamp(snapshot.update_time)) for snapshot in snapshots}
