"""照合済みの文書の内容を、Firestoreと同じ問い合わせの形で返す。

内容は、照合で得た更新時刻(update_time)と対になっている。対応していない形の問い合わせ、
内容を保持していないコレクション、個々の文書の取得と書込みは、すべてFirestoreへ直接行う。
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterator

from app.dashboard.revision_changes import SETTINGS_TAIL, VALUE_SOURCES
from app.dashboard.revision_manifest import parse_timestamp

_OPERATORS: dict[str, Callable[[Any, Any], bool]] = {
    "==": lambda left, right: bool(left == right), "in": lambda left, right: left in right,
    ">=": lambda left, right: bool(left >= right), "<=": lambda left, right: bool(left <= right),
    ">": lambda left, right: bool(left > right), "<": lambda left, right: bool(left < right),
}


@dataclass(frozen=True)
class VerifiedSnapshot:
    id: str
    reference: Any
    row: dict[str, Any]
    mask: tuple[str, ...] | None = None
    exists: bool = True

    @property
    def update_time(self) -> Any:
        return parse_timestamp(self.row["updated"])

    def to_dict(self) -> dict[str, Any]:
        value = self.row["value"]
        return deepcopy(value if self.mask is None else {key: value[key] for key in self.mask if key in value})


@dataclass(frozen=True)
class VerifiedQuery:
    """同じ条件のFirestoreの問い合わせを並べて持ち、答えられないときはそちらを使う。"""

    native: Any
    collection: Any
    name: str
    rows: dict[str, dict[str, Any]]
    supported: bool = True
    filters: tuple[tuple[str, str, Any], ...] = ()
    orders: tuple[tuple[str, bool], ...] = ()
    cap: int | None = None
    tail: bool = False
    mask: tuple[str, ...] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.native, name)

    def where(self, field_path: str | None = None, op_string: str | None = None, value: Any = None, *,
              filter: Any = None) -> VerifiedQuery:
        if filter is None:
            native = self.native.where(field_path, op_string, value)
            condition = (str(field_path), str(op_string), value)
        else:
            native = self.native.where(filter=filter)
            condition = (str(getattr(filter, "field_path", "")), str(getattr(filter, "op_string", "")), getattr(filter, "value", None))
        path, operator, wanted = condition
        texts = wanted if operator == "in" and isinstance(wanted, list) else [wanted]
        known = operator in _OPERATORS and bool(path) and "." not in path and path != "__name__" and all(isinstance(text, str) for text in texts)
        return replace(self, native=native, filters=(*self.filters, condition), supported=self.supported and known)

    def order_by(self, field_path: str, direction: str = "ASCENDING") -> VerifiedQuery:
        return replace(self, native=self.native.order_by(field_path, direction=direction),
                       orders=(*self.orders, (field_path, direction == "DESCENDING")),
                       supported=self.supported and "." not in field_path)

    def select(self, field_paths: list[str]) -> VerifiedQuery:
        return replace(self, native=self.native.select(field_paths), mask=tuple(field_paths),
                       supported=self.supported and not any("." in path or path == "__name__" for path in field_paths))

    def limit(self, count: int) -> VerifiedQuery:
        return replace(self, native=self.native.limit(count), cap=count, tail=False)

    def limit_to_last(self, count: int) -> VerifiedQuery:
        return replace(self, native=self.native.limit_to_last(count), cap=count, tail=True)

    def start_after(self, position: Any) -> VerifiedQuery:
        return replace(self, native=self.native.start_after(position), supported=False)

    def _answer(self) -> list[VerifiedSnapshot] | None:
        if not self.supported:
            return None
        if self.name == "settings_events" and not (
                self.orders == (("recorded_at", False),) and self.tail and not self.filters and (self.cap or 0) <= SETTINGS_TAIL):
            # 設定は最新の40件だけを保持している。
            return None
        orders = self.orders
        if not orders:
            # 並び順の指定がない範囲検索は、Firestoreではその項目の昇順になる。
            ranged = [path for path, operator, _ in self.filters if operator not in ("==", "in")]
            orders = ((ranged[0], False),) if ranged else ()
        selected: list[tuple[str, dict[str, Any]]] = []
        for key, row in self.rows.items():
            value = row["value"]
            if not all(isinstance(value.get(path), str) and _OPERATORS[operator](value[path], wanted)
                       for path, operator, wanted in self.filters):
                continue
            ordered = [value[path] for path, _ in orders if path != "__name__" and path in value]
            if len(ordered) != sum(path != "__name__" for path, _ in orders):
                continue
            if not all(isinstance(item, str) for item in ordered):
                return None
            selected.append((key, row))
        # 同じ値の中では文書IDの順。向きは最後に指定した並び順に従う。
        if "__name__" not in [path for path, _ in orders]:
            orders = (*orders, ("__name__", bool(orders) and orders[-1][1]))
        for path, descending in reversed(orders):
            selected.sort(key=lambda item: item[0] if path == "__name__" else item[1]["value"][path], reverse=descending)
        if self.cap is not None:
            selected = selected[-self.cap:] if self.tail else selected[:self.cap]
        return [VerifiedSnapshot(key, self.collection.document(key), row, self.mask) for key, row in selected]

    def stream(self, **kwargs: Any) -> Iterator[Any]:
        answer = self._answer()
        return iter(answer if answer is not None else self.native.stream(**kwargs))

    def get(self, **kwargs: Any) -> list[Any]:
        answer = self._answer()
        return answer if answer is not None else list(self.native.get(**kwargs))


class VerifiedReadClient:
    def __init__(self, native: Any, rows: dict[str, dict[str, dict[str, Any]]]):
        self.native = native
        self.rows = {name: values for name, values in rows.items()
                     if name in VALUE_SOURCES and all("value" in row for row in values.values())}

    def __getattr__(self, name: str) -> Any:
        return getattr(self.native, name)

    def collection(self, name: str) -> Any:
        collection = self.native.collection(name)
        return VerifiedQuery(collection, collection, name, self.rows[name]) if name in self.rows else collection
