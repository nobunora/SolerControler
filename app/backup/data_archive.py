"""累積データバックアップを、全体を展開せずに読み書きする。

累積ファイルは14世代分のJSONを1つのgzipに持つ。全体を一度に展開すると
Cloud Runの2Giを超えるため、世代を1件ずつ検証し、元の文字列のまま書き写す。
"""
from __future__ import annotations

import gzip
import json
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

READ_CHARS = 4 * 1024 * 1024
# 途中で切れた数値・true/false・\uXXXXは、切れ目からこの文字数以内でエラーになる。
_INCOMPLETE_TAIL_CHARS = 16
_WHITESPACE = " \t\r\n"
_DECODER = json.JSONDecoder()


@dataclass(frozen=True)
class ArchivedGeneration:
    """世代1件の見出し。本文は持たず、展開後の文字位置だけを持つ。"""

    generation_id: Any
    captured_at_utc: Any
    counts: Any
    start: int
    end: int


@dataclass
class DataArchiveIndex:
    start: int
    end: int = 0
    # generationsとcollectionsの中身は大きいため、ここには残さない。
    fields: dict[str, Any] = field(default_factory=dict)
    has_collections: bool = False
    generations: list[ArchivedGeneration] | None = None


def dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def iter_json_text(value: Any, *, depth: int) -> Iterator[str]:
    """dump_jsonと同じ文字列を、指定した深さまでの要素ごとに分けて返す。"""
    if depth and isinstance(value, dict) and value and all(isinstance(key, str) for key in value):
        prefix = "{"
        for key, item in value.items():
            yield f"{prefix}{dump_json(key)}:"
            yield from iter_json_text(item, depth=depth - 1)
            prefix = ","
        yield "}"
    elif depth and isinstance(value, (list, tuple)) and value:
        prefix = "["
        for item in value:
            yield prefix
            yield from iter_json_text(item, depth=depth - 1)
            prefix = ","
        yield "]"
    else:
        yield dump_json(value)


def open_gzip_text_writer(path: Path) -> TextIO:
    # newline=""で改行の変換を止め、WindowsでもLinuxでも同じバイト列にする。
    return gzip.open(path, "wt", compresslevel=9, encoding="utf-8", newline="")


def _open_gzip_text_reader(path: Path) -> TextIO:
    return gzip.open(path, "rt", encoding="utf-8", newline="")


def _corrupt() -> ValueError:
    return ValueError("existing Drive data archive is corrupt")


class _JsonTextReader:
    """必要な分だけ読み足しながら、JSONの値を1つずつ取り出す。"""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._buffer = ""
        self._position = 0
        self._discarded = 0
        self._last_value_chars = 0

    @property
    def offset(self) -> int:
        return self._discarded + self._position

    def _fill(self, size: int) -> bool:
        more = self._stream.read(size)
        self._discarded += self._position
        self._buffer = self._buffer[self._position:] + more
        self._position = 0
        return bool(more)

    def peek(self) -> str:
        """空白を飛ばした次の1文字。終端なら空文字。"""
        while True:
            while self._position < len(self._buffer):
                char = self._buffer[self._position]
                if char not in _WHITESPACE:
                    return char
                self._position += 1
            if not self._fill(READ_CHARS):
                return ""

    def take(self, expected: str) -> None:
        if self.peek() != expected:
            raise _corrupt()
        self._position += 1

    def value(self) -> Any:
        self.peek()
        # 世代の大きさは近いので、前回分を先に読んで解析のやり直しを減らす。
        missing = self._last_value_chars - (len(self._buffer) - self._position)
        if missing > 0:
            self._fill(missing + READ_CHARS)
        while True:
            try:
                value, end = _DECODER.raw_decode(self._buffer, self._position)
            except json.JSONDecodeError as error:
                # 読み足せば直る「途中切れ」だけを続ける。破損で残り全体を読み込まない。
                if not error.msg.startswith("Unterminated string") and error.pos < len(self._buffer) - _INCOMPLETE_TAIL_CHARS:
                    raise
            else:
                following = self._buffer[end:end + 1]
                # 数値は続きの桁が次の読込みに残り得るため、区切りが見えるまで確定しない。
                if isinstance(value, (dict, list, str)) or (following and following in ",]}" + _WHITESPACE):
                    self._last_value_chars = end - self._position
                    self._position = end
                    return value
                if end < len(self._buffer) - _INCOMPLETE_TAIL_CHARS:
                    raise _corrupt()
            if not self._fill(max(READ_CHARS, len(self._buffer) - self._position)):
                raise _corrupt()


def _read_generations(reader: _JsonTextReader) -> list[ArchivedGeneration]:
    generations: list[ArchivedGeneration] = []
    reader.take("[")
    while reader.peek() != "]":
        if generations:
            reader.take(",")
            reader.peek()
        start = reader.offset
        entry = reader.value()
        if not isinstance(entry, dict) or not isinstance(entry.get("snapshot"), dict):
            raise ValueError("invalid existing backup generations")
        generations.append(ArchivedGeneration(
            generation_id=entry.get("generation_id"),
            captured_at_utc=entry.get("captured_at_utc"),
            counts=entry.get("counts", {}),
            start=start,
            end=reader.offset,
        ))
        # 次の世代を読む前に手放し、常に1世代分だけを保持する。
        del entry
    reader.take("]")
    return generations


def index_data_archive(path: Path) -> DataArchiveIndex:
    """終端まで読んで構造とgzipの検査値を確かめ、各世代の位置を返す。"""
    try:
        with _open_gzip_text_reader(path) as stream:
            reader = _JsonTextReader(stream)
            first = reader.peek()
            if first and first != "{":
                raise ValueError("existing Drive data archive is not an object")
            index = DataArchiveIndex(start=reader.offset)
            reader.take("{")
            separator_needed = False
            while reader.peek() != "}":
                if separator_needed:
                    reader.take(",")
                separator_needed = True
                key = reader.value()
                if not isinstance(key, str):
                    raise _corrupt()
                reader.take(":")
                if key == "generations":
                    if reader.peek() != "[":
                        raise ValueError("invalid existing backup generations")
                    index.generations = _read_generations(reader)
                elif key == "collections":
                    index.has_collections = isinstance(reader.value(), dict)
                else:
                    index.fields[key] = reader.value()
            reader.take("}")
            index.end = reader.offset
            # 終端まで読むと、gzip側の長さ・CRCも検査される。
            if reader.peek():
                raise _corrupt()
            return index
    # 端末側の読取り失敗(ほかのOSError)は、累積ファイルの破損と区別してそのまま伝える。
    except (gzip.BadGzipFile, EOFError, zlib.error, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _corrupt() from error


def copy_archive_text(path: Path, *, start: int, end: int, target: TextIO) -> None:
    """展開後の[start, end)を、解析せず元の文字列のまま書き写す。"""
    with _open_gzip_text_reader(path) as stream:
        position = 0
        while position < end:
            boundary = start if position < start else end
            text = stream.read(min(READ_CHARS, boundary - position))
            if not text:
                raise _corrupt()
            if position >= start:
                target.write(text)
            position += len(text)
