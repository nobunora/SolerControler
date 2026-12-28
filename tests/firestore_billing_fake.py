"""課金件数を数える、Firestoreの問い合わせ・件数集計・変更通知の代用サーバー。

30分を超えた位置からの監視の再開は、対象全件の読取りとして数える(公式の課金規則)。
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import itertools
from types import SimpleNamespace
from typing import Any

from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.cloud.firestore_v1 import _helpers
from google.cloud.firestore_v1.types import ListenResponse

DB = "projects/test-owned/databases/test-owned"
OPERATORS = {">=": 4, "<=": 2, "<": 1, ">": 3, "==": 5}


def nanos(value: datetime) -> DatetimeWithNanoseconds:
    return DatetimeWithNanoseconds(value.year, value.month, value.day, value.hour, value.minute, value.second,
                                   value.microsecond, tzinfo=timezone.utc)


@dataclass
class Snapshot:
    id: str
    value: dict[str, Any] | None
    update_time: Any
    read_time: Any

    @property
    def exists(self) -> bool:
        return self.value is not None

    def to_dict(self) -> dict[str, Any] | None:
        return deepcopy(self.value)


@dataclass(frozen=True)
class Query:
    server: Any = field(repr=False)
    name: str = ""
    filters: tuple = ()
    orders: tuple = ()
    cap: int | None = None
    tail: bool = False
    after: tuple | None = None
    mask: tuple = ()

    def select(self, fields):
        return replace(self, mask=tuple(fields))

    def where(self, path=None, operator=None, value=None, *, filter=None):
        if filter is not None:
            path, operator, value = filter.field_path, {4: ">=", 2: "<=", 1: "<", 3: ">", 5: "=="}[int(filter.op_string)] if not isinstance(
                filter.op_string, str) else filter.op_string, filter.value
        return replace(self, filters=(*self.filters, (path, operator, value)))

    def order_by(self, path, direction="ASCENDING"):
        return replace(self, orders=(*self.orders, (path, direction)))

    def limit(self, count):
        return replace(self, cap=count, tail=False)

    def limit_to_last(self, count):
        return replace(self, cap=count, tail=True)

    def key(self, row):
        return tuple(row[0] if path == "__name__" else row[1].get(path) for path, _ in self.orders)

    def start_after(self, snapshot):
        return replace(self, after=self.key((snapshot.id, snapshot.value)))

    def rows(self, at=None):
        selected = []
        for key, (value, stamp) in self.server.at(self.name, at).items():
            tests = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, "<": lambda a, b: a < b, ">": lambda a, b: a > b,
                     "==": lambda a, b: a == b, "in": lambda a, b: a in b}
            if (all(value.get(path) is not None and tests[op](value[path], wanted) for path, op, wanted in self.filters)
                    and all(path == "__name__" or path in value for path, _ in self.orders)):
                selected.append((key, value, stamp))
        selected.sort(key=lambda row: row[0])
        for index in range(len(self.orders) - 1, -1, -1):
            path, direction = self.orders[index]
            selected.sort(key=lambda row: row[0] if path == "__name__" else row[1][path], reverse=direction == "DESCENDING")
        if self.after is not None:
            selected = [row for row in selected if self.key(row) > self.after]
        if self.cap is not None:
            selected = selected[-self.cap:] if self.tail else selected[:self.cap]
        return selected

    def stream(self, *, timeout=None, retry=None, read_time=None):
        self.server.before_query(self)
        found = self.rows(read_time)
        self.server.bill("query", self.name, max(1, len(found)))
        stamp = self.server.now()
        return iter([Snapshot(key, value, updated, stamp) for key, value, updated in found])

    def get(self, **kwargs):
        return list(self.stream(**kwargs))

    def count(self, alias=None):
        def get(*, timeout, retry, read_time):
            self.server.before_count(self.name)
            total = len(self.rows(read_time))
            self.server.bill("count", self.name, max(1, -(-total // 1000)))
            return [[SimpleNamespace(alias=alias, value=total)]]
        return SimpleNamespace(get=get)

    def document(self, key):
        return Reference(self.server, self.name, key)

    def _to_protobuf(self):
        if not self.filters and not self.orders and self.cap is None:
            # 実SDKのCollectionReferenceは問い合わせではなく、この変換を持たない。
            raise AttributeError("'CollectionReference' object has no attribute '_to_protobuf'")
        filters = [{"field_filter": {"field": {"field_path": path}, "op": OPERATORS[op], "value": {"string_value": value}}}
                   for path, op, value in self.filters]
        return {"from_": [{"collection_id": self.name}], **({"where": filters[0]} if filters else {}),
                "order_by": [{"field": {"field_path": path}, "direction": 2 if direction == "DESCENDING" else 1}
                             for path, direction in self.orders], **({"limit": {"value": self.cap}} if self.cap else {})}


@dataclass(frozen=True)
class Reference:
    server: Any = field(repr=False)
    name: str = ""
    id: str = ""

    def get(self, **_):
        self.server.bill("get", self.name, 1)
        value, stamp = self.server.at(self.name, None).get(self.id, (None, None))
        return Snapshot(self.id, deepcopy(value), stamp, self.server.now())

    def set(self, value, merge=False, **_):
        current = self.server.at(self.name, None).get(self.id, ({}, None))[0] if merge else {}
        self.server.put(self.name, self.id, {**current, **value})

    def delete(self, **_):
        self.server.delete(self.name, self.id)


class BillingFirestore:
    """clientの代わりに使う。履歴を残し、過去の時点の読取りと変更通知を再現する。"""

    _database_string = DB
    _rpc_metadata = ()

    def __init__(self, start: datetime):
        self.clock = start
        self.history: dict[str, dict[str, list[tuple[Any, dict | None]]]] = {}
        self.billed: list[tuple[str, str, int]] = []
        self.listens: list[int] = []
        self.before_query = self.before_count = lambda _: None
        self._firestore_api = SimpleNamespace(_transport=SimpleNamespace(listen=self._listen))

    def now(self):
        return nanos(self.clock)

    def advance(self, **delta):
        self.clock += timedelta(**delta)

    def bill(self, kind, name, count):
        self.billed.append((kind, name, count))

    def total(self, kind=None):
        return sum(count for row, _, count in self.billed if kind in (None, row))

    def put(self, name, key, value):
        self.clock += timedelta(milliseconds=1)
        self.history.setdefault(name, {}).setdefault(key, []).append((self.now(), deepcopy(value)))

    def delete(self, name, key):
        self.clock += timedelta(milliseconds=1)
        self.history[name][key].append((self.now(), None))

    def at(self, name, moment):
        rows = {}
        for key, versions in self.history.get(name, {}).items():
            known = [version for version in versions if moment is None or version[0] <= moment]
            if known and known[-1][1] is not None:
                rows[key] = (known[-1][1], known[-1][0])
        return rows

    def collection(self, name):
        return Query(self, name)

    def batch(self):
        writes = []
        return SimpleNamespace(set=lambda ref, value, merge=False: writes.append((ref, value, merge)),
                               commit=lambda **_: [ref.set(value, merge=merge) for ref, value, merge in writes])

    def get_all(self, refs, **_):
        return iter([ref.get() for ref in refs])

    def _target_rows(self, query, moment):
        built = Query(self, query.from_[0].collection_id)
        if query.where:
            item = query.where.field_filter
            built = built.where(item.field.field_path, {value: key for key, value in OPERATORS.items()}[int(item.op)],
                                item.value.string_value)
        for order in query.order_by:
            built = built.order_by(order.field.field_path, "DESCENDING" if int(order.direction) == 2 else "ASCENDING")
        if query.limit:
            built = built.limit(query.limit)
        return {key: (value, stamp) for key, value, stamp in built.rows(moment)}

    def _listen(self, requests, *, timeout, metadata):
        self.clock += timedelta(milliseconds=1)
        now, events, targets = self.now(), [], []
        for request in self._first_targets(requests):
            target = request.add_target
            since = (DatetimeWithNanoseconds.from_rfc3339(target.resume_token.decode()) if target.resume_token else target.read_time)
            query, target_id = target.query.structured_query, target.target_id
            name = query.from_[0].collection_id
            before, after = self._target_rows(query, since), self._target_rows(query, now)
            targets.append(target_id)
            if now - since > timedelta(minutes=30):
                self.bill("listen", name, max(1, len(after)))
            assert target.expected_count == len(before), (name, target.expected_count, len(before))
            for key, (value, stamp) in after.items():
                if key not in before or before[key][1] != stamp:
                    self.bill("listen", name, 1)
                    events.append(ListenResponse(document_change={"document": {
                        "name": f"{DB}/documents/{name}/{key}", "fields": _helpers.encode_dict(value), "update_time": stamp},
                        "target_ids": [target_id]}))
            for key in before.keys() - after.keys():
                exists = key in self.at(name, now)
                events.append(ListenResponse(**{"document_remove" if exists else "document_delete": {
                    "document": f"{DB}/documents/{name}/{key}", "removed_target_ids": [target_id], "read_time": now}}))
        self.listens.append(len(targets))
        events.append(ListenResponse(target_change={"target_change_type": 3, "target_ids": targets, "read_time": now}))
        events.append(ListenResponse(target_change={"target_change_type": 0, "read_time": now,
                                                    "resume_token": now.rfc3339().encode()}))
        return _Stream(events)

    @staticmethod
    def _first_targets(requests):
        # 最後の対象の後は終了通知まで待つため、対象の数だけ取り出す。
        return list(itertools.islice(requests, len(requests.gi_frame.f_locals["requests"])))


class _Stream(list):
    def cancel(self):
        pass
