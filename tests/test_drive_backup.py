from __future__ import annotations

import gzip
import hashlib
import json
import re
import pytest
from pathlib import Path

from googleapiclient.errors import HttpError
from httplib2 import Response

from app.backup.drive import collect_source_files, export_data_backup, hash_source_tree, read_drive_json, _row_sort_key
from app.operations.sync import TABLE_SPECS


def test_collect_source_files_ignores_artifacts_and_env(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs").mkdir()

    keep_files = [
        tmp_path / "README.md",
        tmp_path / ".env.example",
        tmp_path / "app" / "main.py",
        tmp_path / "docs" / "guide.md",
    ]
    ignored_files = [
        tmp_path / ".env",
        tmp_path / ".env.local",
        tmp_path / "artifacts" / "backup.zip",
        tmp_path / ".git" / "config",
    ]
    for path in keep_files + ignored_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name, encoding="utf-8")

    files = collect_source_files(tmp_path)
    rels = [path.relative_to(tmp_path).as_posix() for path in files]

    assert "README.md" in rels
    assert ".env.example" in rels
    assert "app/main.py" in rels
    assert "docs/guide.md" in rels
    assert ".env" not in rels
    assert ".env.local" not in rels
    assert "artifacts/backup.zip" not in rels
    assert ".git/config" not in rels


def test_hash_source_tree_changes_when_file_changes(tmp_path: Path) -> None:
    a = tmp_path / "src" / "a.txt"
    b = tmp_path / "src" / "b.txt"
    a.parent.mkdir(parents=True, exist_ok=True)
    a.write_text("hello", encoding="utf-8")
    b.write_text("world", encoding="utf-8")

    first = hash_source_tree(tmp_path)
    a.write_text("hello updated", encoding="utf-8")
    second = hash_source_tree(tmp_path)

    assert first != second


def test_row_sort_key_handles_mixed_types() -> None:
    table_name = next(iter(TABLE_SPECS))
    spec = TABLE_SPECS[table_name]
    row = {key: ("1" if key != "hour" else "12") for key in spec["key_cols"]}
    key = _row_sort_key(table_name, row)

    assert isinstance(key, tuple)
    assert len(key) == len(spec["key_cols"])


class _EmptyFirestoreCollection:
    def stream(self):
        return []


class _EmptyFirestoreClient:
    def collection(self, _name: str) -> _EmptyFirestoreCollection:
        return _EmptyFirestoreCollection()


class _FakeRequest:
    def __init__(self, response: dict[str, str]) -> None:
        self.response = response

    def execute(self) -> dict[str, str]:
        return self.response


class _FakeDriveFiles:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []
        self.updated = 0
        self.payloads = {}

    def create(self, **kwargs: object) -> _FakeRequest:
        self.created.append(kwargs)
        media = kwargs['media_body']
        self.payloads[str(len(self.created))] = media.getbytes(0, media.size())
        return _FakeRequest({"id": str(len(self.created)), "name": str(kwargs["body"])})

    def get_media(self, *, fileId, **kwargs):
        return _Request(self.payloads[fileId])

    def update(self, **_kwargs: object) -> _FakeRequest:
        self.updated += 1
        return _FakeRequest({})


class _FakeDriveService:
    def __init__(self) -> None:
        self.file_api = _FakeDriveFiles()

    def files(self) -> _FakeDriveFiles:
        return self.file_api


def test_data_backup_creates_a_new_generation_each_time(tmp_path: Path) -> None:
    first = export_data_backup(service=None, folder_id=None, client=_EmptyFirestoreClient(), out_dir=tmp_path)
    second = export_data_backup(service=None, folder_id=None, client=_EmptyFirestoreClient(), out_dir=tmp_path)

    assert first["generation_id"] != second["generation_id"]
    assert first["snapshot"]["name"] != second["snapshot"]["name"]
    assert first["manifest_path"] != second["manifest_path"]
    assert len(list(tmp_path.glob("data_snapshot-*.json.gz"))) == 2
    assert len(list(tmp_path.glob("data_manifest-*.json"))) == 2
    manifest = json.loads(Path(second["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    assert manifest["generation_id"] == second["generation_id"]


def test_data_backup_uploads_new_files_without_update(tmp_path: Path) -> None:
    service = _FakeDriveService()
    result = export_data_backup(
        service=service,
        folder_id="folder",
        client=_EmptyFirestoreClient(),
        out_dir=tmp_path,
    )

    names = [str(call["body"]["name"]) for call in service.file_api.created]
    assert result["uploaded"] is True
    assert len(names) == 2
    assert all(result["generation_id"] in name for name in names)
    assert service.file_api.updated == 0


def test_data_backup_can_include_device_readback(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "app.backup.drive.build_device_settings_snapshot",
        lambda: {"schema_version": 1, "source": "kpnet_readback", "settings": {"socChargeMode": "50"}},
    )

    result = export_data_backup(
        service=None,
        folder_id=None,
        client=_EmptyFirestoreClient(),
        out_dir=tmp_path,
        include_device_readback=True,
    )

    device = result["device_readback"]
    assert device is not None
    assert result["generation_id"] in device["name"]
    assert (tmp_path / device["name"]).exists()


class _Request:
    def __init__(self, value: object) -> None:
        self.value = value

    def execute(self) -> object:
        return self.value


class _ExistingDriveFiles:
    def __init__(self, snapshot: bytes, manifest: dict[str, object]) -> None:
        self.snapshot = snapshot
        self.manifest = manifest
        self.updated: list[str] = []
        self.revision = 1
        # 固定した版の内容。上書き後も残ることを確かめる。
        self.pinned: dict[str, bytes] = {}

    def list(self, **kwargs: object) -> _Request:
        query = str(kwargs["q"])
        if "data_snapshot.json.gz" in query:
            files = [{"id": "snapshot", "name": "data_snapshot.json.gz", "headRevisionId": f"r{self.revision}",
                      "md5Checksum": hashlib.md5(self.snapshot, usedforsecurity=False).hexdigest()}]
        elif "data_manifest.json" in query:
            files = [{"id": "manifest", "name": "data_manifest.json"}]
        else:
            files = []
        return _Request({"files": files})

    def get_media(self, *, fileId: str, **_kwargs: object) -> _Request:
        value = self.snapshot if fileId == "snapshot" else json.dumps(self.manifest).encode()
        return _Request(value)

    def create(self, **_kwargs: object) -> _Request:
        raise HttpError(Response({"status": "403"}), b"Service Accounts do not have storage quota.")

    def update(self, *, fileId: str, **_kwargs: object) -> _Request:
        self.updated.append(fileId)
        media = _kwargs['media_body']
        raw = media.getbytes(0, media.size())
        if fileId == 'snapshot':
            self.snapshot = raw
            self.revision += 1
        else:
            self.manifest = json.loads(raw)
        return _Request({"id": fileId})


class _ExistingDriveRevisions:
    def __init__(self, files: _ExistingDriveFiles) -> None:
        self.file_api = files

    def update(self, *, fileId: str, revisionId: str, body: dict[str, object], fields: str) -> _Request:
        assert (fileId, revisionId, body) == ("snapshot", f"r{self.file_api.revision}", {"keepForever": True})
        self.file_api.pinned[revisionId] = self.file_api.snapshot
        return _Request({"id": revisionId, "keepForever": True})


class _ExistingDriveService:
    def __init__(self, files: _ExistingDriveFiles) -> None:
        self.file_api = files

    def files(self) -> _ExistingDriveFiles:
        return self.file_api

    def revisions(self) -> _ExistingDriveRevisions:
        return _ExistingDriveRevisions(self.file_api)


def test_data_backup_rejects_corrupt_drive_readback(monkeypatch, tmp_path):
    service = _FakeDriveService()
    monkeypatch.setattr(service.file_api, 'get_media', lambda **kwargs: _Request(b'corrupt'))
    with pytest.raises(ValueError, match='read-back mismatch'):
        export_data_backup(service=service, folder_id='folder', client=_EmptyFirestoreClient(), out_dir=tmp_path)
    # No manifest is published for an unverified snapshot.
    assert len(service.file_api.created) == 1


def _run_cumulative(files, out_dir):
    return export_data_backup(service=_ExistingDriveService(files), folder_id='folder',
                              client=_EmptyFirestoreClient(), out_dir=out_dir)


def _recovery_events(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"event": "drive_backup_')]
    return [line for line in lines if line['event'] != 'drive_backup_ledger_unavailable']


def _assert_archive_matches_manifest(files, generation_count):
    assert files.manifest['archive_sha256'] == hashlib.sha256(files.snapshot).hexdigest()
    assert files.manifest['generation_count'] == generation_count
    assert len(json.loads(gzip.decompress(files.snapshot))['generations']) == generation_count


@pytest.mark.parametrize('manifest', [{}, {'archive_sha256': 'wrong'}])
@pytest.mark.parametrize('previous', [b'broken-gzip', gzip.compress(b'[]'), gzip.compress(b'{"unexpected":true}'), gzip.compress(b'{}')],
                         # gzipは作成時刻を含む。名前に使うと並列のプロセスごとに変わり、収集に失敗する。
                         ids=['broken-gzip', 'list', 'unexpected-object', 'empty-object'])
def test_corrupt_archive_is_pinned_then_replaced_and_next_run_is_clean(tmp_path, capsys, previous, manifest):
    files = _ExistingDriveFiles(previous, dict(manifest))
    result = _run_cumulative(files, tmp_path / 'first')

    # 壊れた版は上書き前に固定し、今回の1世代だけで作り直す。
    assert files.pinned == {'r1': previous}
    assert files.updated == ['snapshot', 'manifest']
    assert result['drive_storage'] == {'mode': 'cumulative_existing_file', 'generation_count': 1}
    assert next((tmp_path / 'first').glob('data_corrupt-*')).read_bytes() == previous
    assert not list((tmp_path / 'first').glob('data_previous-*'))
    [event] = _recovery_events(capsys)
    assert (event['event'], event['severity']) == ('drive_backup_archive_corrupt', 'ERROR')
    assert event['preservation'] == 'pinned_revision'
    assert event['archive_size_bytes'] == len(previous)
    _assert_archive_matches_manifest(files, 1)

    _run_cumulative(files, tmp_path / 'second')
    assert _recovery_events(capsys) == []
    assert list(files.pinned) == ['r1']
    _assert_archive_matches_manifest(files, 2)


def _cloud_run_log_entry(line, job_name):
    """Cloud Runが標準出力の1行JSONを取り込んだ形。severityは本文から外れ、ログ自体の重要度になる。"""
    payload = json.loads(line)
    severity = payload.pop('severity')
    return {'resource': {'type': 'cloud_run_job', 'labels': {'job_name': job_name}}, 'severity': severity, 'jsonPayload': payload}


def _matches_log_filter(log_filter, entry):
    levels = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
    for term in log_filter.split(' AND '):
        parsed = re.fullmatch(r'([\w.]+)(=~|>=|=)"?([^"]*)"?', term.strip())
        assert parsed, term
        value = entry
        for part in parsed[1].split('.'):
            value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            return False
        matched = {'=': lambda: value == parsed[3], '=~': lambda: re.search(parsed[3], value) is not None,
                   '>=': lambda: levels.index(value) >= levels.index(parsed[3])}[parsed[2]]()
        if not matched:
            return False
    return True


def test_rebuild_alert_filter_matches_the_record_the_backup_emits(tmp_path, capsys):
    script = (Path(__file__).resolve().parents[1] / 'scripts/setup_failure_alerts_from_env.ps1').read_text(encoding='utf-8')
    policy = script[script.index("name = 'solar-controller-drive-backup-rebuilt'"):]
    log_filter = ''.join(re.findall(r"'([^']*)'", policy[policy.index('filter = '):policy.index('labels = ')]))

    # 実際の作り直しの処理が標準出力へ書いた行を、そのまま照合する。
    _run_cumulative(_ExistingDriveFiles(b'broken-gzip', {}), tmp_path / 'corrupt')
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith('{"event"')]
    matched = [line for line in lines if _matches_log_filter(log_filter, _cloud_run_log_entry(line, 'solar-drive-backup'))]
    assert [json.loads(line)['event'] for line in matched] == ['drive_backup_archive_corrupt']
    assert _matches_log_filter(log_filter, _cloud_run_log_entry(matched[0], 'solar-drive-backup-manual-20261228000000-1'))
    assert not _matches_log_filter(log_filter, _cloud_run_log_entry(matched[0], 'solar-forecast-daily'))

    # 自動で復旧したmanifestの食い違い(WARNING)では知らせない。
    archive = gzip.compress(json.dumps({'backup_type': 'data_generations', 'generations': []}).encode())
    _run_cumulative(_ExistingDriveFiles(archive, {'archive_sha256': 'wrong'}), tmp_path / 'mismatch')
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith('{"event"')]
    assert 'drive_backup_manifest_mismatch_recovered' in [json.loads(line)['event'] for line in lines]
    assert not any(_matches_log_filter(log_filter, _cloud_run_log_entry(line, 'solar-drive-backup')) for line in lines)


def test_corrupt_archive_recovers_even_when_the_revision_cannot_be_pinned(monkeypatch, tmp_path, capsys):
    def refuse(_self, **_kwargs):
        raise HttpError(Response({'status': '403'}), b'pin refused')

    monkeypatch.setattr(_ExistingDriveRevisions, 'update', refuse)
    files = _ExistingDriveFiles(b'broken-gzip', {})
    _run_cumulative(files, tmp_path)
    [event] = _recovery_events(capsys)
    assert event['preservation'] == 'drive_default_30_days'
    _assert_archive_matches_manifest(files, 1)


@pytest.mark.parametrize('raw', [b'', b'{', b'[]', b'\xff'])
def test_unreadable_manifest_is_treated_as_missing(monkeypatch, raw):
    # 読めないmanifestで毎晩止まらないよう、ない場合と同じに扱う。
    monkeypatch.setattr('app.backup.drive.download_drive_file_bytes', lambda *_args, **_kwargs: raw)
    service = _ExistingDriveService(_ExistingDriveFiles(b'', {}))
    assert read_drive_json(service, folder_id='folder', file_name='data_manifest.json') is None


def test_damaged_download_is_not_taken_for_a_corrupt_archive(monkeypatch, tmp_path, capsys):
    # Drive上の内容は正常なので、手元のコピーが壊れただけで作り直してはいけない。
    files = _ExistingDriveFiles(b'', {})
    _run_cumulative(files, tmp_path / 'first')
    original, media = files.snapshot, files.get_media
    monkeypatch.setattr(files, 'get_media', lambda *, fileId, **kwargs: _Request(original[:-9]) if fileId == 'snapshot'
                        else media(fileId=fileId, **kwargs))
    files.updated.clear()
    files.pinned.clear()
    capsys.readouterr()
    with pytest.raises(ValueError, match='download mismatch'):
        _run_cumulative(files, tmp_path / 'second')
    assert (files.snapshot, files.updated, files.pinned) == (original, [], {})
    assert _recovery_events(capsys) == []


def test_interrupted_manifest_update_recovers_on_the_next_run(monkeypatch, tmp_path, capsys):
    files = _ExistingDriveFiles(b'', {})
    _run_cumulative(files, tmp_path / 'first')
    capsys.readouterr()
    real_update = files.update

    def stop_before_manifest(*, fileId, **kwargs):
        if fileId == 'manifest':
            raise ConnectionError('killed between the two updates')
        return real_update(fileId=fileId, **kwargs)

    monkeypatch.setattr(files, 'update', stop_before_manifest)
    with pytest.raises(ConnectionError):
        _run_cumulative(files, tmp_path / 'interrupted')
    monkeypatch.setattr(files, 'update', real_update)
    interrupted = files.snapshot
    old_manifest = dict(files.manifest)
    assert old_manifest['archive_sha256'] != hashlib.sha256(interrupted).hexdigest()

    _run_cumulative(files, tmp_path / 'recovered')
    [event] = _recovery_events(capsys)
    assert event == {
        'event': 'drive_backup_manifest_mismatch_recovered', 'severity': 'WARNING', 'generation_count': 2,
        'manifest_size_bytes': old_manifest['archive_size_bytes'], 'archive_size_bytes': len(interrupted),
        'manifest_generation_count': 1,
    }
    assert next((tmp_path / 'recovered').glob('data_previous-*')).read_bytes() == interrupted
    assert 'r1' in files.pinned and len(files.pinned) == 1
    _assert_archive_matches_manifest(files, 3)

    _run_cumulative(files, tmp_path / 'clean')
    assert _recovery_events(capsys) == []
    _assert_archive_matches_manifest(files, 4)


def test_corrupted_upload_is_rolled_back_to_the_previous_archive(monkeypatch, tmp_path, capsys):
    files = _ExistingDriveFiles(b'', {})
    _run_cumulative(files, tmp_path / 'first')
    good, manifest = files.snapshot, dict(files.manifest)
    real_update, damage = files.update, [True]

    def damage_first_upload(**kwargs):
        response = real_update(**kwargs)
        if damage:
            damage.pop()
            files.snapshot = b'damaged in transit'
        return response

    monkeypatch.setattr(files, 'update', damage_first_upload)
    capsys.readouterr()
    with pytest.raises(ValueError, match='read-back mismatch'):
        _run_cumulative(files, tmp_path / 'second')
    assert (files.snapshot, files.manifest) == (good, manifest)
    assert [event['event'] for event in _recovery_events(capsys)] == ['drive_backup_upload_rolled_back']

    _run_cumulative(files, tmp_path / 'third')
    assert _recovery_events(capsys) == []
    _assert_archive_matches_manifest(files, 2)


def test_data_backup_falls_back_to_cumulative_existing_files_for_service_account_quota(tmp_path: Path) -> None:
    previous = {
        "schema_version": 1,
        "backend": "firestore",
        "captured_at_utc": "2026-08-22T00:00:00Z",
        "collections": {},
        "counts": {},
    }
    previous_manifest = {"schema_version": 1, "backup_type": "data", "counts": {}}
    files = _ExistingDriveFiles(gzip.compress(json.dumps(previous).encode()), previous_manifest)

    result = export_data_backup(
        service=_ExistingDriveService(files),
        folder_id="folder",
        client=_EmptyFirestoreClient(),
        out_dir=tmp_path,
    )

    assert result["drive_storage"] == {"mode": "cumulative_existing_file", "generation_count": 2}
    assert files.updated == ["snapshot", "manifest"]
    archive_path = next(tmp_path.glob("data_snapshot-archive-*.json.gz"))
    archive = json.loads(gzip.open(archive_path, "rb").read())
    assert len(archive["generations"]) == 2
