# Firestoreで検索に使わない大きな入れ子の項目を、単一項目の索引から外して保存量を減らす(データは消さない)。
# 既定と -ValidateOnly は読み取りだけ。変更するには -Apply を指定する。
# 戻し方: `gcloud firestore indexes fields update ... --clear-exemption`
param(
    [switch]$ValidateOnly,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
if ($ValidateOnly -and $Apply) { throw 'Specify either -ValidateOnly or -Apply, not both.' }

$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'
$firestoreProject = Get-RequiredProductionEnv 'FIRESTORE_PROJECT_ID'
$database = Get-RequiredProductionEnv 'FIRESTORE_DATABASE_ID'

# 検索条件・並べ替えに使う項目(date、ts、recorded_atなど)は、ここへ入れない。
# 入れると、その項目を使う検索が失敗する。test_production_ops_scripts.py で照合する。
$unindexedFields = @(
    'night_charge_plans/daytime_soc_optimization',
    'night_charge_plans/decision_rationale',
    'night_charge_plans/forecast',
    'night_plan_decisions/daytime_soc_optimization',
    'night_plan_decisions/decision_rationale',
    'weather_forecast_cache/forecast'
)

function Read-Cloud([string[]]$Arguments) {
    # 出力は識別子を含むので画面には出さない。
    $output = & $gcloud @Arguments '--format' 'json' 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Read-only cloud query failed: $($Arguments[0..2] -join ' ')" }
    return ($output -join "`n") | ConvertFrom-Json -AsHashtable
}

function Invoke-CloudChange([string]$Step, [string[]]$Arguments) {
    $output = & $gcloud @Arguments '--quiet' 2>&1
    if ($LASTEXITCODE -ne 0) {
        $directory = Join-Path $repoRoot 'artifacts/deployment_state'
        New-Item -ItemType Directory -Force -Path $directory | Out-Null
        $output | Out-String | Set-Content -LiteralPath (Join-Path $directory 'firestore-index-error.private.txt') -Encoding utf8
        throw "Index change failed at '$Step'. Rerun after fixing the cause; finished items are skipped."
    }
}

function Read-UnindexedFields {
    # 個別に設定された項目だけが返る。上位の設定を引き継ぐ項目は、まだ索引の対象。
    $found = @()
    foreach ($item in @(Read-Cloud @('firestore', 'indexes', 'fields', 'list', '--database', $database, '--project', $firestoreProject))) {
        if (-not $item -or $item['name'] -notmatch '/collectionGroups/([^/]+)/fields/(.+)$') { continue }
        $path = "$($Matches[1])/$($Matches[2])"
        $config = $item['indexConfig']
        if ($config -and -not $config['usesAncestorConfig'] -and -not @($config['indexes'] | Where-Object { $_ }).Count) { $found += $path }
    }
    return $found
}

$alreadyUnindexed = @(Read-UnindexedFields)
$fields = @($unindexedFields | Where-Object { $alreadyUnindexed -notcontains $_ })
foreach ($field in $unindexedFields) {
    Write-Host "$(if ($fields -contains $field) { 'PLAN remove index' } else { 'OK no index' }) $field"
}
if (-not $Apply) {
    Write-Host "Firestore index plan completed: $($fields.Count) changes. No production resource was changed."
    return
}

foreach ($field in $fields) {
    $group, $name = $field.Split('/', 2)
    Invoke-CloudChange $field @('firestore', 'indexes', 'fields', 'update', $name, '--collection-group', $group,
        '--database', $database, '--project', $firestoreProject, '--disable-indexes')
    if (@(Read-UnindexedFields) -notcontains $field) { throw "Index setting could not be verified after the change: $field" }
    Write-Host "Index removed and verified: $field"
}
Write-Host 'Firestore index exemptions applied.'
