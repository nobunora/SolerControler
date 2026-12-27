"""累積バックアップを展開せずに書き写す処理の、同一性・破損検出・メモリの回帰テスト。"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import tracemalloc
from pathlib import Path
from typing import Any

import pytest
from httplib2 import Response

from app.backup import data_archive, drive
from app.backup.plan_snapshot import restore_snapshot_payload
from tests.test_drive_backup import _ExistingDriveFiles, _ExistingDriveService

GENERATION_ID = "20261227T000000000000Z-00000000"


def _dumps(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _snapshot(number: int, *, rows: int = 3) -> dict[str, Any]:
    plan = json.dumps({"forecast": {"date": f"2026-10-{number + 1:02d}"}, "note": '晴れ "引用" \\ \n 😀'}, ensure_ascii=False)
    samples = [{"ts": f"{number}-{i}", "pv_kwh": 0.1 + i, "soc_percent": None, "note": "😀{[\\\"]}", "ok": True,
                "tiny": 1e-07, "large": 1.5e+300, "_doc_id": str(i)} for i in range(rows)]
    return {
        "schema_version": 2,
        "backend": "firestore",
        "captured_at_utc": f"2026-10-{number + 1:02d}T00:00:00Z",
        "collections": {"monitoring_samples": samples, "empty": [], "night_plan_decisions": [
            {"plan_json": plan, "detail_sha256": hashlib.sha256(plan.encode()).hexdigest(), "_doc_id": "d"}]},
        "counts": {"monitoring_samples": rows, "empty": 0, "night_plan_decisions": 1},
        "plan_details_unavailable": 0,
    }


def _entry(number: int, **kwargs: Any) -> dict[str, Any]:
    snapshot = _snapshot(number, **kwargs)
    return {"generation_id": f"g{number}", "captured_at_utc": snapshot["captured_at_utc"], "counts": snapshot["counts"],
            "snapshot": snapshot, "source_manifest": {"generation_id": f"g{number}"}, "device_settings": {"soc": number}}


def _archive(numbers: range, **kwargs: Any) -> dict[str, Any]:
    return {"schema_version": 2, "backup_type": "data_generations", "backend": "firestore",
            "latest_generation_id": f"g{numbers[-1]}" if numbers else None,
            "generations": [_entry(n, **kwargs) for n in numbers]}


def _expand_everything(previous: dict[str, Any] | None, manifest: dict[str, Any], current: dict[str, Any],
                       max_generations: int = 14) -> dict[str, Any]:
    """2026-12-27以前の実装。全体を展開して組み立てた結果を、比較の基準にする。"""
    generations: list[dict[str, Any]] = []
    if previous is not None:
        if previous.get("backup_type") == "data_generations":
            generations = list(previous["generations"])
        else:
            captured_at = str(previous.get("captured_at_utc", "unknown"))
            generations = [{"generation_id": f"legacy-{captured_at.replace(':', '').replace('-', '')}",
                            "captured_at_utc": captured_at, "counts": previous.get("counts", {}), "snapshot": previous,
                            "source_manifest": manifest or {}, "device_settings": None}]
    generations = [*generations, current][-max_generations:]
    return {"schema_version": 2, "backup_type": "data_generations", "backend": "firestore",
            "latest_generation_id": current["generation_id"], "generations": generations}


def _build(tmp_path: Path, previous: bytes | None, manifest: dict[str, Any], **kwargs: Any) -> tuple[bytes, dict[str, Any], int]:
    """実際の累積処理を通し、展開後のバイト列・manifest・世代数を返す。"""
    files = _ExistingDriveFiles(previous or b"", manifest)
    if previous is None:
        files.list = lambda **_kwargs: _ExistingDriveFiles.list(files, q="")  # type: ignore[method-assign]
    current = _entry(30)
    out_path = tmp_path / "archive.json.gz"
    archive, manifest_artifact, count = drive._build_cumulative_data_archive(
        service=_ExistingDriveService(files), folder_id="folder", current_snapshot=current["snapshot"],
        current_generation_id=GENERATION_ID, current_manifest=current["source_manifest"],
        device_snapshot=current["device_settings"], out_path=out_path, **kwargs)
    assert files.updated == []
    assert archive.sha256 == hashlib.sha256(out_path.read_bytes()).hexdigest()
    assert archive.size_bytes == out_path.stat().st_size
    return gzip.decompress(out_path.read_bytes()), json.loads(manifest_artifact.path.read_text(encoding="utf-8")), count


def _current_entry() -> dict[str, Any]:
    return {**_entry(30), "generation_id": GENERATION_ID}


@pytest.mark.parametrize("read_chars", [1, 7, 61, data_archive.READ_CHARS])
@pytest.mark.parametrize("generations", [1, 13, 14, 16])
def test_streamed_archive_is_byte_identical_to_full_expansion(monkeypatch, tmp_path, read_chars, generations):
    # 読込みの切れ目がどこに来ても（多バイト文字・エスケープ・数値の途中でも）同じ結果になる。
    monkeypatch.setattr(data_archive, "READ_CHARS", read_chars)
    previous = _archive(range(generations))
    raw = gzip.compress(_dumps(previous))
    actual, manifest, count = _build(tmp_path, raw, {"archive_sha256": hashlib.sha256(raw).hexdigest()})

    expected = _expand_everything(previous, {}, _current_entry())
    assert actual == _dumps(expected)
    assert count == manifest["generation_count"] == min(generations + 1, 14)
    assert manifest["generations"] == [
        {key: entry[key] for key in ("generation_id", "captured_at_utc", "counts")} for entry in expected["generations"]]
    # 更新前の累積ファイルは、再圧縮せずDriveと同じバイト列で残す。
    assert (tmp_path / f"data_previous-{GENERATION_ID}.json.gz").read_bytes() == raw
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("max_generations", [1, 2, 3])
def test_generation_limit_drops_the_oldest(tmp_path, max_generations):
    previous = _archive(range(4))
    actual, _, count = _build(tmp_path, gzip.compress(_dumps(previous)), {}, max_generations=max_generations)
    assert actual == _dumps(_expand_everything(previous, {}, _current_entry(), max_generations))
    assert count == max_generations


@pytest.mark.parametrize("read_chars", [5, data_archive.READ_CHARS])
def test_old_single_generation_format_is_wrapped(monkeypatch, tmp_path, read_chars):
    monkeypatch.setattr(data_archive, "READ_CHARS", read_chars)
    previous, manifest = _snapshot(0), {"schema_version": 2, "backup_type": "data", "counts": {}}
    actual, _, count = _build(tmp_path, gzip.compress(_dumps(previous)), manifest)
    assert actual == _dumps(_expand_everything(previous, manifest, _current_entry()))
    assert count == 2


def test_first_archive_and_empty_archive_contain_only_the_current_generation(tmp_path):
    expected = _dumps(_expand_everything(None, {}, _current_entry()))
    assert _build(tmp_path, None, {})[0] == expected
    assert not list(tmp_path.glob("data_previous-*"))
    assert _build(tmp_path, gzip.compress(_dumps(_archive(range(0)))), {})[0] == expected


def test_indented_and_reordered_archive_keeps_its_values(tmp_path):
    previous = dict(reversed(list(_archive(range(3)).items())))
    raw = gzip.compress(("\n " + json.dumps(previous, indent=2) + "\r\n").encode())
    assert json.loads(_build(tmp_path, raw, {})[0]) == _expand_everything(previous, {}, _current_entry())


def _broken_archives() -> dict[str, bytes]:
    text = _dumps(_archive(range(3)))
    packed = gzip.compress(text)
    middle = text.index(b'"generation_id":"g1"')
    return {
        "truncated_gzip": packed[:-12],
        "bad_crc": packed[:-8] + bytes([packed[-8] ^ 1]) + packed[-7:],
        "damaged_deflate": packed[:200] + bytes(64) + packed[264:],
        "broken_json_in_the_middle": gzip.compress(text[:middle] + b"!" + text[middle + 1:]),
        "json_ends_early": gzip.compress(text[:middle]),
        "missing_closing_brace": gzip.compress(text[:-1]),
        "text_after_the_end": gzip.compress(text + b"{}"),
        "invalid_utf8": gzip.compress(text[:middle] + b"\xff" + text[middle + 1:]),
        "generations_is_an_object": gzip.compress(b'{"backup_type":"data_generations","generations":{}}'),
        "generations_missing": gzip.compress(b'{"backup_type":"data_generations"}'),
        "generation_is_not_an_object": gzip.compress(b'{"backup_type":"data_generations","generations":[1]}'),
        "generation_without_snapshot": gzip.compress(b'{"backup_type":"data_generations","generations":[{"snapshot":[]}]}'),
        "old_format_without_collections": gzip.compress(b'{"backend":"firestore","collections":[]}'),
        "empty_file": b"",
        "array_root": gzip.compress(b"[]"),
    }


@pytest.mark.parametrize("read_chars", [9, data_archive.READ_CHARS])
@pytest.mark.parametrize("name", list(_broken_archives()))
def test_no_generation_is_taken_from_a_broken_archive(monkeypatch, tmp_path, name, read_chars):
    monkeypatch.setattr(data_archive, "READ_CHARS", read_chars)
    broken = _broken_archives()[name]
    actual, _, count = _build(tmp_path, broken, {})
    assert actual == _dumps(_expand_everything(None, {}, _current_entry()))
    assert count == 1
    assert (tmp_path / f"data_corrupt-{GENERATION_ID}.json.gz").read_bytes() == broken


def test_local_read_failure_is_not_taken_for_a_corrupt_archive(monkeypatch, tmp_path):
    def fail(_path):
        raise PermissionError("local disk")

    monkeypatch.setattr(data_archive, "_open_gzip_text_reader", fail)
    with pytest.raises(PermissionError):
        data_archive.index_data_archive(tmp_path / "archive.json.gz")


def test_damage_does_not_pull_the_rest_of_the_archive_into_memory():
    # 「途中で切れただけ」と誤認すると、残り全体を1つの文字列に読み込んでしまう。
    stream = io.StringIO('{"a":!' + " " * (data_archive.READ_CHARS * 3))
    with pytest.raises(json.JSONDecodeError):
        data_archive._JsonTextReader(stream).value()
    assert stream.tell() == data_archive.READ_CHARS


def test_restore_reads_old_and_new_archives(tmp_path):
    previous = _archive(range(2))
    new = json.loads(_build(tmp_path, gzip.compress(_dumps(previous)), {})[0])
    plans = {n: _snapshot(n)["collections"]["night_plan_decisions"][0]["plan_json"].encode() for n in (0, 1, 30)}
    # 日付はsnapshot番号+1日。31日は存在するため30番も有効。
    assert {p.read_bytes() for p in restore_snapshot_payload(previous, tmp_path / "old")} == {plans[0], plans[1]}
    assert {p.read_bytes() for p in restore_snapshot_payload(new, tmp_path / "new")} == set(plans.values())


def test_write_gzip_json_matches_a_single_dump(tmp_path):
    for payload in (_snapshot(1), {}, {"collections": {"a": [{1: "数字キー"}, [], {}]}}):
        path = tmp_path / "snapshot.json.gz"
        artifact = drive.write_gzip_json(payload, path)
        assert gzip.decompress(path.read_bytes()) == _dumps(payload)
        assert artifact.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def test_peak_memory_does_not_grow_with_generations(monkeypatch, tmp_path):
    monkeypatch.setattr(data_archive, "READ_CHARS", 32 * 1024)

    def peak(generations: int) -> int:
        directory = tmp_path / str(generations)
        directory.mkdir()
        raw = gzip.compress(_dumps(_archive(range(generations), rows=1500)), compresslevel=1)
        tracemalloc.start()
        try:
            _build(directory, raw, {})
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    # _buildは比較用に完成品を展開するので、測定中は展開させない。
    monkeypatch.setattr(gzip, "decompress", lambda _raw: b"")
    few, many = peak(3), peak(13)
    assert many < few * 1.5, (few, many)


class _RangeHttp:
    def __init__(self, content: bytes, *, fail_after: int | None = None) -> None:
        self.content, self.fail_after, self.ranges = content, fail_after, []

    def request(self, _uri: str, method: str = "GET", headers: dict[str, str] | None = None, **_kwargs: object):
        assert method == "GET" and headers is not None
        if self.fail_after is not None and len(self.ranges) >= self.fail_after:
            raise ConnectionError("connection lost")
        first, last = map(int, headers["range"].removeprefix("bytes=").split("-"))
        self.ranges.append((first, last))
        part = self.content[first:last + 1]
        return Response({"status": "206", "content-range": f"bytes {first}-{first + len(part) - 1}/{len(self.content)}"}), part


class _MediaService:
    def __init__(self, http: _RangeHttp) -> None:
        self.http, self.uri, self.headers = http, "https://drive.invalid/file", {}

    def files(self) -> _MediaService:
        return self

    def get_media(self, **_kwargs: object) -> _MediaService:
        return self

    def execute(self) -> bytes:
        return self.http.content


@pytest.mark.parametrize("fail_after", [None, 0, 2])
def test_download_in_chunks_writes_the_exact_file(monkeypatch, tmp_path, fail_after):
    monkeypatch.setattr(drive, "DRIVE_DOWNLOAD_CHUNK_BYTES", 10)
    http = _RangeHttp(bytes(range(37)), fail_after=fail_after)
    with (tmp_path / "download").open("wb") as sink:
        drive._download_drive_file(_MediaService(http), file_id="f", sink=sink)
    # 途中で切れて全体取得へ切り替えても、先に書いた分が残らない。
    assert (tmp_path / "download").read_bytes() == http.content
    assert len(http.ranges) == (4 if fail_after is None else fail_after)
