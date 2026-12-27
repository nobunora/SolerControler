from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest
from pwsh_support import MEMOIZE_PYTHON_PS, PWSH_HANG_GUARD_SECONDS


ROOT = Path(__file__).resolve().parents[1]


def invoke_guard(tmp_path, script, function, parameters):
    pwsh = shutil.which('pwsh')
    if not pwsh:
        pytest.skip('PowerShell is required for the production wrapper guards')
    fixture = tmp_path / 'parameters.json'
    fixture.write_text(json.dumps(parameters), encoding='utf-8')
    driver = tmp_path / 'guard.ps1'
    driver.write_text('''param([string]$Source,[string]$FunctionName,[string]$Fixture)
$ErrorActionPreference='Stop'
# 型の検査で出る日本語のエラー文を結果に含めるため、出力をUTF-8に固定する。
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
Set-StrictMode -Version Latest
''' + MEMOIZE_PYTHON_PS + '''
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($Source,[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'Source parse failed'}
$definition=$ast.Find({param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $FunctionName},$true)
if(-not $definition){throw 'Guard definition missing'}
. ([scriptblock]::Create($definition.Extent.Text))
$input_=Get-Content -Raw -LiteralPath $Fixture | ConvertFrom-Json -AsHashtable
if($input_.ContainsKey('Scenarios')){
 $outcomes=@(foreach($scenario in $input_.Scenarios){
  try { & $FunctionName -Execution $scenario; $true } catch { $false }
 })
 ConvertTo-Json -InputObject $outcomes -Compress
 exit 0
}
$outcomes=@(foreach($parameters in $input_.Batch){
 if($parameters.ContainsKey('Rows')){
  $script:rowsJson=ConvertTo-Json -InputObject @($parameters.Rows) -Depth 10 -Compress
  $parameters.Remove('Rows')
  $project='test-only';$region='test-only'
  function Invoke-Cloud([string[]]$Arguments){return $script:rowsJson}
  function Invoke-SocCloud([string[]]$Arguments){return $script:rowsJson}
 }
 try { $null = & $FunctionName @parameters; @{accepted=$true;error=''} }
 catch { @{accepted=$false;error=[string]$_} }
})
ConvertTo-Json -InputObject $outcomes -Depth 3 -Compress
''', encoding='utf-8')
    return subprocess.run([pwsh, '-NoProfile', '-File', str(driver), str(ROOT / script), function, str(fixture)],
                          capture_output=True, text=True, encoding='utf-8', timeout=PWSH_HANG_GUARD_SECONDS)


_GUARD_OUTCOMES: dict = {}


def guard_outcome(tmp_path, script, function, batch, index):
    """同じ関数の全ケースを1回のpwsh起動で判定し、index番目の結果を返す。"""
    batch_json = json.dumps(batch)
    key = (script, function, batch_json)
    if key not in _GUARD_OUTCOMES:
        result = invoke_guard(tmp_path, script, function, {'Batch': batch})
        assert result.returncode == 0, result.stderr
        _GUARD_OUTCOMES[key] = json.loads(result.stdout.splitlines()[-1])
    outcomes = _GUARD_OUTCOMES[key]
    assert len(outcomes) == len(batch)
    return outcomes[index]


@pytest.mark.parametrize('script,options', [
    ('scripts/run_server_adapter_proof_from_env.ps1', {'--image', '--command', '--args'}),
    ('scripts/run_kpnet_soc_setting_probe_from_env.ps1', {'--command', '--args'}),
])
def test_actual_update_and_restore_flags_emit_cli_option_names(tmp_path, script, options):
    pwsh = shutil.which('pwsh')
    if not pwsh:
        pytest.skip('PowerShell is required to evaluate the actual flags-file emitters')
    driver = tmp_path / 'emit-flags.ps1'
    driver.write_text('''param([string]$Source,[string]$OutputDirectory)
$ErrorActionPreference='Stop'
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($Source,[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'Source parse failed'}
$pipelines=@($ast.FindAll({param($node)
 $node -is [System.Management.Automation.Language.PipelineAst] -and
 ($node.Extent.Text.Contains('Set-Content -LiteralPath $flagsPath') -or $node.Extent.Text.Contains('Set-Content -LiteralPath $restorePath'))
},$true))
if($pipelines.Count -ne 2){throw 'Expected one update and one restore flags emitter'}
$ImmutablePlannerImage='test-image';$loader='test-loader';$bundleUri='test-bundle'
$bundleSha='test-sha';$bundle=@{generation=1};$imageDigest='test-digest'
$argsForProbe=@('-c','test-entry','30')
$previous=@{image='test-original';command=@('python');args=@('original.py')}
$flagsPath=Join-Path $OutputDirectory 'update.json'
$restorePath=Join-Path $OutputDirectory 'restore.json'
foreach($pipeline in $pipelines){. ([scriptblock]::Create($pipeline.Extent.Text))}
''', encoding='utf-8')
    result = subprocess.run([pwsh, '-NoProfile', '-File', str(driver), str(ROOT / script), str(tmp_path)],
                            capture_output=True, text=True, encoding='utf-8', timeout=PWSH_HANG_GUARD_SECONDS)
    assert result.returncode == 0, result.stderr
    for name in ('update.json', 'restore.json'):
        flags = json.loads((tmp_path / name).read_text(encoding='utf-8-sig'))
        assert set(flags) == options
        assert flags['--command'] == 'python'
        assert isinstance(flags['--args'], list) and flags['--args']


SOC_WINDOW_CASES = [
    ('02:05', False, False), ('02:05', True, False), ('02:15', True, True),
    ('03:20', False, False), ('06:44', True, True), ('06:45', True, False),
    ('07:14', True, False), ('07:15', False, True), ('22:29', False, True),
    ('22:30', True, False), ('23:14', True, False), ('23:15', True, True),
]


@pytest.mark.parametrize('clock,override,accepted', SOC_WINDOW_CASES)
def test_soc_one_shot_never_bypasses_owner_transition(tmp_path, clock, override, accepted):
    batch = [{'NowJst': f'2026-10-13T{c}:00', 'AllowOutside': o} for c, o, _ in SOC_WINDOW_CASES]
    result = guard_outcome(tmp_path, 'scripts/run_kpnet_soc_setting_probe_from_env.ps1', 'Assert-SocProbeWindow',
                           batch, SOC_WINDOW_CASES.index((clock, override, accepted)))
    assert result['accepted'] is accepted, result['error']


NIGHT_TERMINAL_FAILURES = [None, 'active', 'missing_succeeded', 'failed', 'unknown_completed']


def _night_execution(failure):
    status = {'completionTime': '2026-10-13T03:15:00+09:00', 'succeededCount': 1,
              'conditions': [{'type': key, 'status': 'True'} for key in
                             ('Completed', 'ResourcesAvailable', 'Started', 'ContainerReady')]}
    if failure == 'active':
        status.pop('completionTime')
    elif failure == 'missing_succeeded':
        status.pop('succeededCount')
    elif failure == 'failed':
        status['failedCount'] = 1
    elif failure == 'unknown_completed':
        status['conditions'][0]['status'] = 'Unknown'
    return {'Execution': {'spec': {'taskCount': 1}, 'status': status}}


@pytest.mark.parametrize('failure', NIGHT_TERMINAL_FAILURES)
def test_soc_requires_strict_terminal_03_evidence(tmp_path, failure):
    result = guard_outcome(tmp_path, 'scripts/run_kpnet_soc_setting_probe_from_env.ps1', 'Assert-SocNightTerminal',
                           [_night_execution(item) for item in NIGHT_TERMINAL_FAILURES],
                           NIGHT_TERMINAL_FAILURES.index(failure))
    assert result['accepted'] is (failure is None), result['error']


@pytest.mark.parametrize('script,function', [
    ('scripts/run_kpnet_soc_setting_probe_from_env.ps1', 'Assert-SocNightTerminal'),
    ('scripts/run_server_adapter_proof_from_env.ps1', 'Assert-ProofTerminal'),
    ('scripts/run_cloud_job_from_env.ps1', 'Assert-ForecastReceiptTerminal'),
])
def test_native_omitted_zero_failed_requires_integer_all_task_success(tmp_path, script, function):
    def execution():
        return {'spec': {'taskCount': 1}, 'status': {
            'completionTime': '2026-10-13T03:20:00+09:00', 'succeededCount': 1,
            'conditions': [{'type': key, 'status': 'True'} for key in
                           ('Completed', 'ResourcesAvailable', 'Started', 'ContainerReady')]}}

    scenarios, expected = [execution()], [True]
    retry = execution()
    retry['status']['retriedCount'] = 1
    scenarios.append(retry)
    expected.append(True)
    for key in ('failedCount', 'runningCount', 'pendingCount', 'cancelledCount'):
        item = execution()
        item['status'][key] = 0
        scenarios.append(item)
        expected.append(True)
        for value in (1, True, '0', 0.0, None, -1):
            item = execution()
            item['status'][key] = value
            scenarios.append(item)
            expected.append(False)
    for key in ('taskCount', 'succeededCount'):
        for value in (True, '1', 1.0, None, 0, -1, 2):
            item = execution()
            item['spec' if key == 'taskCount' else 'status'][key] = value
            scenarios.append(item)
            expected.append(False)
    missing = execution()
    missing['spec'].pop('taskCount')
    scenarios.append(missing)
    expected.append(False)
    partial = execution()
    partial['spec']['taskCount'] = 2
    scenarios.append(partial)
    expected.append(False)
    result = invoke_guard(tmp_path, script, function, {'Scenarios': scenarios})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


# 値がnullなら、scriptのthrowが拒否理由を出す。キー自体がないと、その前にStrictModeの未定義参照で拒否される。
# 拒否されたことだけを見るとthrowの欠落に気付けないため、どちらで拒否されたかまで確かめる。
IDLE_CASES = [
    ({}, 'missing_key'), ({'conditions': []}, 'missing_key'),
    ({'completionTime': None}, 'refused'), (None, 'refused'),
    ({'completionTime': '2026-10-13T03:20:00+09:00'}, 'accepted'),
]


@pytest.mark.parametrize('script,function,refusal', [
    ('scripts/deploy_separated_runtime.ps1', 'Assert-Idle', 'A target job has an active or inconclusive execution.'),
    ('scripts/run_kpnet_soc_setting_probe_from_env.ps1', 'Assert-SocIdle', 'A control execution is active or unknown.'),
])
@pytest.mark.parametrize('status,expected', IDLE_CASES)
def test_active_or_unknown_control_owner_blocks_both_wrappers(tmp_path, script, function, refusal, status, expected):
    batch = [{'Job': 'solar-battery-03', 'Rows': [{'status': item}]} for item, _ in IDLE_CASES]
    result = guard_outcome(tmp_path, script, function, batch, IDLE_CASES.index((status, expected)))
    assert result['accepted'] is (expected == 'accepted'), result['error']
    if expected == 'refused':
        assert result['error'] == refusal
    elif expected == 'missing_key':
        assert 'completionTime' in result['error']


def test_night_schedule_updates_only_drift_and_readback_never_writes(tmp_path):
    pwsh = shutil.which('pwsh')
    if not pwsh:
        pytest.skip('PowerShell is required for the production schedule wrapper')
    driver = tmp_path / 'schedule.ps1'
    driver.write_text('''param([string]$Source)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($Source,[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'Source parse failed'}
$definition=$ast.Find({param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Sync-NightSchedule'},$true)
. ([scriptblock]::Create($definition.Extent.Text))
$project='fixture';$region='fixture';$nightSchedule=python -m app.runtime.night_soc_time_contract | ConvertFrom-Json
$script:timeout=14100
$crons=@{'solar-forecast-daily-0230'=$nightSchedule.forecast_cron; 'solar-battery-run-03'='0 3 * * *'}
$writes=[Collections.Generic.List[string]]::new()
function Get-RequiredProductionEnv([string]$Name){return 'fixture'}
function Invoke-Cloud([string[]]$Arguments){
 if($Arguments[0] -eq 'run'){
  if($Arguments[2] -eq 'update'){$writes.Add('timeout');$script:timeout=[int]$Arguments[-1];return}
  return (@{spec=@{template=@{spec=@{template=@{spec=@{timeoutSeconds=$script:timeout}}}}}} | ConvertTo-Json -Depth 10)
 }
 if($Arguments[2] -eq 'update'){$writes.Add($Arguments[4]);$crons[$Arguments[4]]=$Arguments[-1];return}
 $name=$Arguments[3]
 $target=if($name -eq 'solar-battery-run-03'){'solar-battery-03'}else{'solar-forecast-daily'}
 return (@{schedule=$crons[$name];timeZone='Asia/Tokyo';state='ENABLED';httpTarget=@{uri="https://run.googleapis.com/v2/projects/fixture/locations/fixture/jobs/${target}:run"}} | ConvertTo-Json)
}
try {Sync-NightSchedule -VerifyOnly; throw 'Expected mismatch'} catch {if($_.Exception.Message -ne 'Night Job timeout readback mismatch.'){throw}}
if($writes.Count){throw 'Readback mutated production state'}
Sync-NightSchedule
Sync-NightSchedule -VerifyOnly
Sync-NightSchedule
ConvertTo-Json -InputObject @($writes) -Compress
''', encoding='utf-8')
    result = subprocess.run([pwsh, '-NoProfile', '-File', str(driver), str(ROOT / 'scripts/deploy_separated_runtime.ps1')],
                            cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=PWSH_HANG_GUARD_SECONDS)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ['timeout', 'solar-battery-run-03']


ADOPTION_FAILURES = [None, 'no_new', 'capacity', 'soc', 'original', 'identity', 'required', 'parity']


def _adoption_parameters(failure):
    adopted = {'target_date': '2026-10-13', 'raw_plan_sha256': 'a' * 64,
               'control_version_id': 'fixed-version', 'forecast_run_id': 'fixed-run'}
    day = {'evidence_kind': 'NEW_ADOPTED', 'status': 'PASS', 'evidence_required': True,
           'original_verified': True, 'metadata_verified': True, 'capacity_verified': True,
           'required_soc_points': 17, 'soc_points_verified': 17, 'original_sha256': 'a' * 64,
           'forecast_identity': dict(adopted)}
    evidence = {'status': 'INCONCLUSIVE', 'required_evidence_status': 'PASS', 'common_parity_status': 'PASS',
                'coverage': {'new_required_days': 1, 'new_verified_days': 1},
                'days': {adopted['target_date']: day, '2026-10-12': {'evidence_kind': 'LEGACY_UNAVAILABLE', 'status': 'INCONCLUSIVE'}}}
    if failure == 'no_new':
        evidence['coverage'] = {'new_required_days': 0, 'new_verified_days': 0}
    elif failure == 'capacity':
        day['capacity_verified'] = False
    elif failure == 'soc':
        day['soc_points_verified'] = 16
    elif failure == 'original':
        day['original_sha256'] = 'b' * 64
    elif failure == 'identity':
        day['forecast_identity']['forecast_run_id'] = 'other-run'
    elif failure == 'required':
        evidence['required_evidence_status'] = 'INCONCLUSIVE'
    elif failure == 'parity':
        evidence['common_parity_status'] = 'FAIL'
    return {'Evidence': evidence, 'Adopted': adopted}


@pytest.mark.parametrize('failure', ADOPTION_FAILURES)
def test_post_adoption_requires_same_new_raw_capacity24_soc17(tmp_path, failure):
    result = guard_outcome(tmp_path, 'scripts/deploy_separated_runtime.ps1', 'Assert-AdoptedForecastEvidence',
                           [_adoption_parameters(item) for item in ADOPTION_FAILURES], ADOPTION_FAILURES.index(failure))
    assert result['accepted'] is (failure is None), result['error']
