import base64
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def module():
    path=Path(__file__).resolve().parents[1]/'scripts/backup_complete_remote.py'
    spec=importlib.util.spec_from_file_location('complete_backup',path)
    loaded=importlib.util.module_from_spec(spec);spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture
def backup(module,tmp_path,monkeypatch):
    monkeypatch.setenv('GCP_PROJECT_ID','test-project')
    monkeypatch.setenv('SOLAR_BACKUP_READ_TOKEN','fake-not-a-real-token')
    return module.Backup(tmp_path)


def test_missing_ancestor_subcollection_and_typed_values_are_preserved(backup,monkeypatch):
    root='projects/test-project/databases/(default)/documents'
    child=root+'/parents/missing/children/one'
    document={'name':child,'createTime':'2026-01-01T00:00:00Z','updateTime':'2026-01-02T00:00:00Z',
              'fields':{'large':{'integerValue':'9007199254740993'},'bytes':{'bytesValue':base64.b64encode(b'\0\xff').decode()},
                        'time':{'timestampValue':'2026-01-01T00:00:00.123456789Z'},'empty':{'nullValue':None},
                        'nested':{'mapValue':{'fields':{'ref':{'referenceValue':child}}}}}}
    def items(url,key,**kwargs):
        if key=='databases':return [{'name':'projects/test-project/databases/(default)'}]
        assert kwargs['body']['readTime']
        return {root:['parents'],root+'/parents/missing':['children'],child:[]}[url.removeprefix('https://firestore.googleapis.com/v1/').removesuffix(':listCollectionIds')]
    def pages(url,key,**kwargs):
        assert kwargs['params']['showMissing']=='true'
        if url.endswith('/parents'):yield [{'name':root+'/parents/missing'}]
        else:yield [document]
    monkeypatch.setattr(backup,'items',items);monkeypatch.setattr(backup,'pages',pages)
    monkeypatch.setattr(backup,'optional',lambda *a,**k:{})
    result=backup.firestore()
    assert result['documents']==1 and result['collections']==2
    with gzip.open(backup.output/'firestore/database-0-documents.jsonl.gz','rt',encoding='utf-8') as stream:
        assert json.loads(stream.read())==document
    backup.manifest['stages']['firestore']={'result':result}
    assert backup.verify_local_restore()['firestore_documents_rehydrated']==1


def test_pagination_never_drops_later_page(backup,monkeypatch):
    seen=[]
    def request(url,**kwargs):
        token=kwargs['params'].get('pageToken');seen.append(token)
        return SimpleNamespace(json=lambda:{'items':[2]} if token else {'items':[1],'nextPageToken':'second'})
    monkeypatch.setattr(backup,'request',request)
    assert backup.items('unused','items')==[1,2]
    assert seen==[None,'second']


def test_corrupt_download_never_replaces_existing_good_file(backup,module,monkeypatch,tmp_path):
    path=tmp_path/'blob';path.write_bytes(b'old')
    response=SimpleNamespace(raw=SimpleNamespace(stream=lambda *a,**k:iter([b'corrupt'])),close=lambda:None)
    monkeypatch.setattr(backup,'request',lambda *a,**k:response)
    with pytest.raises(module.ReadFailure,match='SHA256'):
        backup.download('unused',path,digest='0'*64)
    assert path.read_bytes()==b'old'


def test_changed_cached_gcs_object_is_redownloaded(backup,monkeypatch,tmp_path):
    path=tmp_path/'object';path.write_bytes(b'bad')
    response=SimpleNamespace(raw=SimpleNamespace(stream=lambda *a,**k:iter([b'good'])),close=lambda:None)
    monkeypatch.setattr(backup,'request',lambda *a,**k:response)
    backup.download('unused',path,md5=base64.b64encode(hashlib.md5(b'good').digest()).decode())
    assert path.read_bytes()==b'good'


def test_recovery_secrets_are_plaintext_without_machine_keys(backup):
    original={'recovery':'private recovery material'}
    path=backup.write('secrets/value.private.json',original,secret=True)
    assert json.loads(path.read_bytes())==original
    assert b'private recovery material' in path.read_bytes()


def test_partial_stage_is_retried_and_never_reported_complete(backup,monkeypatch):
    calls=[]
    for name in ['local','firestore','firestore_settings','storage','configuration','secrets','logs','registry']:
        monkeypatch.setattr(backup,name,lambda:{})
    def drive():
        calls.append('drive')
        backup.manifest['gaps'].append({'category':'drive_archive','reason':'test authorization gap'})
        return {'copied':False}
    monkeypatch.setattr(backup,'drive',drive)
    assert backup.run()==2
    assert backup.run()==2
    assert calls==['drive','drive']
    assert backup.manifest['stages']['drive']['status']=='partial'
    assert len(backup.manifest['gaps'])==1


def test_secret_manager_bytes_can_be_restored_without_decryption(backup,monkeypatch):
    raw=b'plain recovery value\n'
    monkeypatch.setattr(backup,'items',lambda url,key,**kwargs:
                        [{'name':'projects/test-project/secrets/one'}] if key=='secrets'
                        else [{'name':'projects/test-project/secrets/one/versions/1','state':'ENABLED'}])
    monkeypatch.setattr(backup,'request',lambda *a,**k:SimpleNamespace(json=lambda:
                        {'payload':{'data':base64.b64encode(raw).decode()}}))
    monkeypatch.setattr(backup,'optional',lambda *a,**k:{})
    result=backup.secrets()
    inventory=json.loads((backup.output/'secrets/secret_versions.private.json').read_bytes())
    path=backup.output/inventory[0]['versions'][0]['recovery_file']
    assert path.read_bytes()==raw and result['encrypted'] is False
    assert backup.verify_local_restore()['plaintext_secret_read_verified'] is True


def test_resume_rejects_changed_successful_checkpoint(backup,module):
    path=backup.output/'copied-file';path.write_bytes(b'good')
    backup.manifest['stages']['local']={'status':'success','files':{'copied-file':module.sha256(path)}}
    path.write_bytes(b'corrupted')
    with pytest.raises(module.ReadFailure,match='checkpoint checksum mismatch'):
        backup.run()


def test_cached_image_export_requires_explicit_authorization(backup,module,monkeypatch):
    monkeypatch.setattr(backup,'request',lambda *a,**k:pytest.fail('Export must not make a request'))
    with pytest.raises(module.ReadFailure,match='not authorized'):
        backup.recover_cloud_run_image('unused',[])
    assert backup.manifest['remote_writes']==0


def test_seed_reuses_only_verified_immutable_bytes_and_retains_original(backup,module,tmp_path,monkeypatch):
    seed=tmp_path/'seed';seed.mkdir()
    relative='registry/oci/blobs/sha256/'+'a'*64
    original=seed/relative;original.parent.mkdir(parents=True);original.write_bytes(b'original')
    (seed/'manifest.private.json').write_text(json.dumps({'project':'test-project','files':{
        relative:{'sha256':module.sha256(original)},'configuration/cloud_run_jobs.json':{'sha256':'unused'}}}))
    backup.seed_immutable_files(seed)
    assert (backup.output/relative).read_bytes()==b'original'
    assert not (backup.output/'configuration/cloud_run_jobs.json').exists()
    response=SimpleNamespace(raw=SimpleNamespace(stream=lambda *a,**k:iter([b'new'])),close=lambda:None)
    monkeypatch.setattr(backup,'request',lambda *a,**k:response)
    backup.download('unused',backup.output/relative,digest=hashlib.sha256(b'new').hexdigest())
    assert original.read_bytes()==b'original'
    assert (backup.output/relative).read_bytes()==b'new'


@pytest.mark.parametrize('short_execution_name',[False,True])
def test_cached_image_export_records_replacement_and_resumes_without_reposting(backup,monkeypatch,short_execution_name):
    backup.recover_required_images=True
    uri='testregion-docker.pkg.dev/test-project/testrepo/runner@sha256:original'
    restored='testregion-docker.pkg.dev/test-project/testrepo/recovered@sha256:recovered'
    job='projects/test-project/locations/testregion/jobs/one'
    execution=job+'/executions/last'
    backup.write('configuration/cloud_run_jobs.json',{'jobs':[{'name':job,'template':{'template':{'containers':[{'image':uri}]}}}]})
    calls=[]
    def request(url,**kwargs):
        calls.append((url,kwargs))
        if url.endswith(':exportImage'):
            assert kwargs['retry'] is False
            assert kwargs['body']=={'destinationRepo':'testregion-docker.pkg.dev/test-project/testrepo'}
            result={'operationId':'export-one'}
        elif url.endswith(':exportStatus'):
            result={'operationState':'FINISHED','imageExportStatuses':[{'exportedImageDigest':'sha256:recovered','status':{'code':0}}]}
        elif url.endswith('/executions/last'):result={'template':{'containers':[{'image':uri}]}}
        else:result={'latestCreatedExecution':{'name':'last' if short_execution_name else execution}}
        return SimpleNamespace(json=lambda:result)
    monkeypatch.setattr(backup,'request',request)
    monkeypatch.setattr(backup,'items',lambda *a,**k:[{'uri':restored}])
    repos=[{'name':'projects/test-project/locations/testregion/repositories/testrepo'}]
    assert backup.recover_cloud_run_image(uri,repos)==restored
    assert backup.recover_cloud_run_image(uri,repos)==restored
    assert len([url for url,_ in calls if url.endswith(':exportImage')])==1
    assert backup.manifest['remote_writes']==1


def test_cached_image_export_refuses_cross_project_destination(backup,module,monkeypatch):
    backup.recover_required_images=True
    monkeypatch.setattr(backup,'request',lambda *a,**k:pytest.fail('Cross-project export must not make a request'))
    with pytest.raises(module.ReadFailure,match='project mismatch'):
        backup.recover_cloud_run_image('testregion-docker.pkg.dev/other-project/testrepo/runner@sha256:original',[])


def test_offline_restore_detects_duplicate_document_path(backup,module):
    directory=backup.output/'firestore';directory.mkdir()
    row={'name':'same','fields':{'a':{'integerValue':'1'}}}
    with gzip.open(directory/'database-0-documents.jsonl.gz','wt',encoding='utf-8') as stream:
        stream.write(json.dumps(row)+'\n'+json.dumps(row)+'\n')
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):backup.verify_local_restore()


OTHER_STAGES=['local','firestore','firestore_settings','configuration','secrets','drive','logs','registry']


def fake_storage(backup,monkeypatch,*,objects,soft):
    """GCSの一覧だけを差し替え、storage()本体は実物を動かす。"""
    listings=[]
    for name in OTHER_STAGES:monkeypatch.setattr(backup,name,lambda:{})
    def items(url,key,params=None,**kwargs):
        if '/b?project=' in url:
            listings.append('buckets');return [{'name':'private-bucket'}]
        return [dict(row) for row in (soft if 'softDeleted' in params else objects)]
    def download(url,path,**kwargs):
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'live')
    monkeypatch.setattr(backup,'items',items);monkeypatch.setattr(backup,'download',download)
    monkeypatch.setattr(backup,'optional',lambda *a,**k:{})
    return listings


LIVE={'name':'private-plan.json','generation':'2','md5Hash':'live','size':'4'}
OLDER={'name':'private-plan.json','generation':'1','md5Hash':'older','size':'4'}
ORPHAN={'name':'private-temporary.txt','generation':'1','md5Hash':'orphan','size':'4'}


def test_unreadable_soft_deleted_generation_is_a_note_and_backup_is_complete(backup,monkeypatch,capsys):
    same_content={**LIVE,'name':'private-copy.json'}
    fake_storage(backup,monkeypatch,objects=[LIVE],soft=[OLDER,same_content])
    assert backup.run()==0
    assert backup.manifest['status']=='complete' and backup.manifest['gaps']==[]
    assert backup.manifest['stages']['storage']['status']=='success'
    [note]=backup.manifest['notes']
    assert (note['category'],note['stage'],note['live_version_exists'])==('soft_deleted_object','storage',True)
    summary=json.loads((backup.output/'summary.safe.json').read_bytes())
    assert summary['notes']=={'soft_deleted_objects':1,'soft_deleted_without_live_version':0}
    assert 'WARNING' not in capsys.readouterr().out


def test_soft_deleted_names_without_live_version_warn_without_changing_status(backup,monkeypatch,capsys):
    # バージョニングで残った旧世代は現行版ではない。
    noncurrent={**ORPHAN,'name':'private-versioned.txt','md5Hash':'noncurrent','timeDeleted':'2026-01-01T00:00:00Z'}
    versioned={**ORPHAN,'name':'private-versioned.txt','generation':'0'}
    fake_storage(backup,monkeypatch,objects=[LIVE,noncurrent],soft=[OLDER,ORPHAN,versioned])
    assert backup.run()==0
    assert [note['live_version_exists'] for note in backup.manifest['notes']]==[True,False,False]
    output=capsys.readouterr().out
    assert [line for line in output.splitlines() if 'WARNING' in line]==[
        'WARNING: soft-deleted objects with no live version were not captured; count 2']
    summary=(backup.output/'summary.safe.json').read_text(encoding='utf-8')
    assert json.loads(summary)['notes']=={'soft_deleted_objects':3,'soft_deleted_without_live_version':2}
    for text in [output,summary]:
        assert 'private-' not in text
        assert not any(note['object_hash'] in text for note in backup.manifest['notes'])


def test_other_storage_gap_still_makes_backup_incomplete(backup,monkeypatch):
    fake_storage(backup,monkeypatch,objects=[LIVE],soft=[OLDER])
    def optional(category,url,**kwargs):
        backup.manifest['gaps'].append({'category':category,'reason':'HTTP 403 read failed'});return {}
    monkeypatch.setattr(backup,'optional',optional)
    assert backup.run()==2
    assert backup.manifest['status']=='incomplete'
    assert backup.manifest['stages']['storage']['status']=='partial'
    assert [gap['category'] for gap in backup.manifest['gaps']]==['storage_iam']
    assert len(backup.manifest['notes'])==1


def test_resume_moves_legacy_soft_deleted_gaps_to_notes_then_skips_storage(backup,module,monkeypatch):
    legacy=backup.manifest
    del legacy['notes']
    # stageの有無どちらの旧記録も、手作業なしで解消される。
    legacy['gaps']=[{'category':'soft_deleted_object','reason':'old','stage':'storage'},{'category':'soft_deleted_object','reason':'old'}]
    legacy['stages']['storage']={'status':'partial','result':{},'files':{}}
    backup.save()
    resumed=module.Backup(backup.output)
    listings=fake_storage(resumed,monkeypatch,objects=[LIVE],soft=[OLDER])
    assert resumed.run()==0
    assert resumed.manifest['gaps']==[] and len(resumed.manifest['notes'])==1
    assert listings==['buckets']
    again=module.Backup(backup.output)
    listings=fake_storage(again,monkeypatch,objects=[LIVE],soft=[OLDER])
    assert again.run()==0
    assert listings==[] and len(again.manifest['notes'])==1


def test_redone_storage_stage_does_not_duplicate_notes(backup,monkeypatch):
    fake_storage(backup,monkeypatch,objects=[LIVE],soft=[OLDER])
    assert backup.run()==0
    backup.manifest['stages']['storage']['status']='failed'
    assert backup.run()==0
    assert len(backup.manifest['notes'])==1


@pytest.mark.parametrize(('gaps','expected'),[([],0),([{'category':'drive_archive','reason':'test gap'}],2)])
def test_verify_only_reports_notes_but_judges_by_gaps(backup,module,monkeypatch,capsys,gaps,expected):
    fake_storage(backup,monkeypatch,objects=[LIVE],soft=[OLDER,ORPHAN])
    def drive():
        backup.manifest['gaps'].extend(gaps);return {}
    monkeypatch.setattr(backup,'drive',drive)
    assert backup.run()==expected
    capsys.readouterr()
    monkeypatch.setattr('sys.argv',['backup','--output',str(backup.output),'--verify-only'])
    assert module.main()==expected
    result=json.loads(capsys.readouterr().out)
    assert (result['gaps'],result['notes'])==(len(gaps),2)


def test_drive_impersonation_passes_the_scope_as_a_separate_argument() -> None:
    # pwsh -File は「--scopes=https://...」を「:」で分割し、代理トークンの取得が必ず失敗した(2026-12-27)。
    source = (Path(__file__).resolve().parents[1] / "scripts" / "backup_complete_remote.py").read_text(encoding="utf-8")
    assert "'--scopes','https://www.googleapis.com/auth/drive.readonly'" in source
    assert "--scopes=https://" not in source


def test_drive_checksum_is_converted_from_hex_before_comparing() -> None:
    # Driveは16進、GCSはbase64でMD5を返す。変換しないとDriveの取得が必ず照合不一致になった(2026-12-27)。
    import base64
    import hashlib
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "backup_complete_remote.py"
    spec = importlib.util.spec_from_file_location("backup_complete_remote_md5", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    digest = hashlib.md5(b"drive")
    assert module._drive_md5({"md5Checksum": digest.hexdigest()}) == base64.b64encode(digest.digest()).decode()
    assert module._drive_md5({}) is None
    assert "md5=item.get('md5Checksum')" not in path.read_text(encoding="utf-8")


# --- 外部境界の固定(コマンド引数・checksum形式・gap/note記録・Drive取得の共通化) ---

GCLOUD = ['pwsh', '-NoProfile', '-File', 'scripts/gcloud.ps1']
ACCOUNT = 'runner@example.invalid'
TOKEN_COMMAND = GCLOUD + ['auth', 'print-access-token', '--impersonate-service-account', ACCOUNT,
                          '--scopes', 'https://www.googleapis.com/auth/drive.readonly']


def assert_no_colon_in_joined_flags(command):
    """pwsh -File は「--flag=a:b」を分割するため、その形を禁止する。"""
    assert not [part for part in command if part.startswith('-') and '=' in part and ':' in part]


def record_commands(module, monkeypatch, *, returncode=0, stdout=''):
    """subprocess.runを差し替え、外部プロセスを起動せずに引数を控える。"""
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout)

    monkeypatch.setattr(module.subprocess, 'run', run)
    return calls


def test_registry_passes_exact_repository_list_arguments(backup, module, monkeypatch):
    calls = record_commands(module, monkeypatch, stdout='[]')
    backup.registry()
    [(command, kwargs)] = calls
    assert command == GCLOUD + ['artifacts', 'repositories', 'list', '--project', 'test-project', '--format=json']
    assert kwargs == {'capture_output': True, 'text': True, 'encoding': 'utf-8'}
    assert_no_colon_in_joined_flags(command)


def test_local_stage_passes_exact_git_arguments(backup, module, monkeypatch, tmp_path):
    work = tmp_path / 'work'
    for name in ['.env', 'scripts/backup_complete_remote.py', 'docs/current/ops/COMPLETE_LOCAL_RECOVERY_BACKUP_JA.md',
                 'tests/test_complete_remote_backup.py', 'artifacts/solar_monitor.db']:
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'')
    monkeypatch.chdir(work)
    calls = record_commands(module, monkeypatch, stdout=b'')
    # revisionの取得だけは文字列を読むため、bytesでもstripできる値で足りる。
    backup.local()
    bundle = str(backup.output / 'local' / 'source.bundle')
    commands = [command for command, _ in calls]
    assert commands == [['git', 'bundle', 'create', bundle, '--all'], ['git', 'bundle', 'verify', bundle],
                        ['git', 'diff', '--binary'], ['git', 'diff', '--binary', '--cached'],
                        ['git', 'rev-parse', 'HEAD']]
    for command in commands:
        assert_no_colon_in_joined_flags(command)


def test_drive_checksum_formats(module):
    digest = hashlib.md5(b'drive')
    encoded = base64.b64encode(digest.digest()).decode()
    assert module._md5_base64(digest.digest()) == encoded
    assert module._drive_md5({'md5Checksum': digest.hexdigest().upper()}) == encoded
    assert module._drive_md5({'md5Checksum': ''}) is None
    with pytest.raises(ValueError):
        module._drive_md5({'md5Checksum': encoded})


def test_existing_file_and_download_verification_use_base64_md5(module, tmp_path):
    path = tmp_path / 'blob'
    assert not module._existing_file_matches(path, digest=None, md5=None)
    path.write_bytes(b'data')
    raw = hashlib.md5(b'data')
    encoded = base64.b64encode(raw.digest()).decode()
    assert module._existing_file_matches(path, digest=None, md5=encoded)
    assert module._existing_file_matches(path, digest=hashlib.sha256(b'data').hexdigest(), md5=None)
    assert not module._existing_file_matches(path, digest=None, md5=raw.hexdigest())
    assert not module._existing_file_matches(path, digest=None, md5=None)
    module._verify_download(path, raw.digest(), digest=None, md5=encoded)
    with pytest.raises(module.ReadFailure, match='Downloaded object MD5 mismatch'):
        module._verify_download(path, raw.digest(), digest=None, md5=raw.hexdigest())
    with pytest.raises(module.ReadFailure, match='Downloaded SHA256 mismatch'):
        module._verify_download(path, raw.digest(), digest='0' * 64, md5=encoded)


def test_soft_deleted_note_format(module):
    note = module._soft_deleted_note({'name': 'private-a'}, bucket_index=3, live_names={'private-a'})
    assert list(note.items()) == [
        ('category', 'soft_deleted_object'), ('stage', 'storage'), ('live_version_exists', True),
        ('reason', 'Provider does not permit reading soft-deleted content without a remote restore'),
        ('bucket_index', 3), ('object_hash', hashlib.sha256(b'private-a').hexdigest())]


def test_gap_record_format_and_clearing(backup):
    backup._record_gap('drive_archive', 'first')
    backup._record_gap('deployed_image_unavailable', 'second', reference_hash='abc')
    assert [list(gap) for gap in backup.manifest['gaps']] == [
        ['category', 'reason'], ['category', 'reason', 'reference_hash']]
    backup._clear_gaps('drive_archive')
    assert backup.manifest['gaps'] == [{'category': 'deployed_image_unavailable', 'reason': 'second',
                                        'reference_hash': 'abc'}]


def fake_drive(backup, module, monkeypatch, *, failing_tokens, adc_token='adc-token'):
    """Driveの一覧・認証・代理トークン発行を差し替える。通信はしない。"""
    import google.auth
    import google.auth.transport.requests

    monkeypatch.setenv('DRIVE_BACKUP_FOLDER_ID', 'test-folder')
    monkeypatch.setenv('GCP_RUN_SERVICE_ACCOUNT', ACCOUNT)
    rows = [{'id': 'file-one', 'mimeType': 'application/zip', 'md5Checksum': '00' * 16},
            {'id': 'native', 'mimeType': 'application/vnd.google-apps.document'}]

    def items(url, key, params=None):
        assert (url, key) == ('https://www.googleapis.com/drive/v3/files', 'files')
        assert params['q'] == "'test-folder' in parents and trashed=false"
        if backup.session.headers['Authorization'].removeprefix('Bearer ') in failing_tokens:
            raise module.ReadFailure('HTTP 403 read failed')
        return [dict(row) for row in rows]

    monkeypatch.setattr(backup, 'items', items)
    monkeypatch.setattr(google.auth, 'default', lambda scopes: (
        SimpleNamespace(token=adc_token, refresh=lambda request: None), None))
    monkeypatch.setattr(google.auth.transport.requests, 'Request', lambda: None)
    return record_commands(module, monkeypatch, stdout='impersonated-token\n')


@pytest.mark.parametrize(('failing', 'used_token', 'auth_method'), [
    (set(), 'fake-not-a-real-token', None),
    ({'fake-not-a-real-token'}, 'impersonated-token', 'configured_service_account_impersonation'),
    ({'fake-not-a-real-token', 'impersonated-token'}, 'adc-token', None),
])
def test_every_drive_auth_path_copies_through_the_shared_function(backup, module, monkeypatch,
                                                                  failing, used_token, auth_method):
    calls = fake_drive(backup, module, monkeypatch, failing_tokens=failing)
    copied, downloads = [], []
    original_copy = backup._copy_drive_files

    def copy(rows):
        copied.append(len(rows))
        original_copy(rows)

    def download(url, path, **kwargs):
        downloads.append((url, backup.session.headers['Authorization'], kwargs))

    monkeypatch.setattr(backup, '_copy_drive_files', copy)
    monkeypatch.setattr(backup, 'download', download)
    result = backup.drive()
    expected = {'configured': True, 'files': 2}
    if auth_method:
        expected['auth_method'] = auth_method
    assert result == expected and copied == [2]
    assert downloads == [('https://www.googleapis.com/drive/v3/files/file-one', 'Bearer ' + used_token,
                          {'params': {'alt': 'media', 'supportsAllDrives': 'true'},
                           'headers': {'Accept-Encoding': 'identity'},
                           'md5': base64.b64encode(bytes(16)).decode()})]
    assert backup.manifest['gaps'] == [{'category': 'drive_native_file', 'reason': 'Native export required'}]
    assert backup.session.headers['Authorization'] == 'Bearer fake-not-a-real-token'
    assert len(json.loads((backup.output / 'drive/files.json').read_bytes())) == 2
    assert [command for command, _ in calls] == ([TOKEN_COMMAND] if failing else [])
    for command, _ in calls:
        assert_no_colon_in_joined_flags(command)


def test_drive_without_any_authorization_records_gap_and_restores_header(backup, module, monkeypatch):
    fake_drive(backup, module, monkeypatch,
               failing_tokens={'fake-not-a-real-token', 'impersonated-token', 'adc-token'})
    monkeypatch.setattr(backup, '_copy_drive_files', lambda rows: pytest.fail('Nothing to copy'))
    assert backup.drive() == {'configured': True, 'copied': False}
    assert backup.manifest['gaps'] == [{'category': 'drive_archive', 'reason': 'Drive read authorization unavailable'}]
    assert backup.session.headers['Authorization'] == 'Bearer fake-not-a-real-token'
