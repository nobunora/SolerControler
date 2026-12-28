# クラウドの保存量を抑える設定を適用する。
#   1. Firestore: 検索に使わない大きな入れ子の項目を、単一項目の索引から外す(データは消さない)。
#   2. Artifact Registry: 30日を過ぎた古いimageを自動で消す。各imageの新しい5版は常に残す。
# 既定と -ValidateOnly は読み取りだけ。変更するには -Apply を指定する。
# 戻し方: 索引は `gcloud firestore indexes fields update ... --clear-exemption`、imageの設定は同じ命令で上書きする。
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
$project = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$region = Get-RequiredProductionEnv 'GCP_REGION'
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
$imageRepositories = @(
    (Get-RequiredProductionEnv 'GCP_RUNNER_REPOSITORY'), (Get-RequiredProductionEnv 'GCP_DASHBOARD_REPOSITORY')
) | Select-Object -Unique
$keepVersions = 5
$deleteAfterSeconds = 30 * 24 * 60 * 60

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
        $output | Out-String | Set-Content -LiteralPath (Join-Path $directory 'storage-policies-error.private.txt') -Encoding utf8
        throw "Storage policy change failed at '$Step'. Rerun after fixing the cause; finished items are skipped."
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

function Test-ImagePolicy([string]$Repository) {
    $current = Read-Cloud @('artifacts', 'repositories', 'describe', $Repository, '--location', $region, '--project', $project)
    $policies = $current['cleanupPolicies']
    if (-not $policies -or $current['cleanupPolicyDryRun']) { return $false }
    $delete = $policies['delete-older-than-30-days']
    $keep = $policies['keep-newest-5']
    return [bool]($policies.Count -eq 2 -and $delete -and $keep -and $delete['action'] -eq 'DELETE' -and $keep['action'] -eq 'KEEP' -and
        $delete['condition']['olderThan'] -eq "${deleteAfterSeconds}s" -and
        $keep['mostRecentVersions']['keepCount'] -eq $keepVersions)
}

$alreadyUnindexed = @(Read-UnindexedFields)
$fields = @($unindexedFields | Where-Object { $alreadyUnindexed -notcontains $_ })
$repositories = @($imageRepositories | Where-Object { -not (Test-ImagePolicy $_) })
foreach ($field in $unindexedFields) {
    Write-Host "$(if ($fields -contains $field) { 'PLAN remove index' } else { 'OK no index' }) $field"
}
for ($index = 0; $index -lt @($imageRepositories).Count; $index++) {
    $state = if ($repositories -contains @($imageRepositories)[$index]) { 'PLAN set cleanup' } else { 'OK cleanup' }
    Write-Host "$state image repository $($index + 1): delete after 30 days, always keep the newest $keepVersions of each image"
}
if (-not $Apply) {
    Write-Host "Storage policy plan completed: $($fields.Count + $repositories.Count) changes. No production resource was changed."
    return
}

foreach ($field in $fields) {
    $group, $name = $field.Split('/', 2)
    Invoke-CloudChange $field @('firestore', 'indexes', 'fields', 'update', $name, '--collection-group', $group,
        '--database', $database, '--project', $firestoreProject, '--disable-indexes')
    if (@(Read-UnindexedFields) -notcontains $field) { throw "Index setting could not be verified after the change: $field" }
    Write-Host "Index removed and verified: $field"
}
if ($repositories.Count) {
    $policyFile = Join-Path ([IO.Path]::GetTempPath()) ("solar-image-cleanup-" + [Guid]::NewGuid().ToString('N') + '.json')
    ConvertTo-Json -Depth 6 -InputObject @(
        @{ name = 'delete-older-than-30-days'; action = @{ type = 'Delete' }; condition = @{ tagState = 'any'; olderThan = "${deleteAfterSeconds}s" } },
        @{ name = 'keep-newest-5'; action = @{ type = 'Keep' }; mostRecentVersions = @{ keepCount = $keepVersions } }
    ) | Set-Content -LiteralPath $policyFile -Encoding utf8NoBOM
    try {
        foreach ($repository in $repositories) {
            Invoke-CloudChange 'image cleanup' @('artifacts', 'repositories', 'set-cleanup-policies', $repository,
                '--location', $region, '--project', $project, '--policy', $policyFile, '--no-dry-run')
            if (-not (Test-ImagePolicy $repository)) { throw 'Image cleanup policy could not be verified after the change.' }
        }
        Write-Host "Image cleanup policies applied and verified: $($repositories.Count)"
    } finally {
        Remove-Item -LiteralPath $policyFile -Force
    }
}
Write-Host 'Storage policies applied.'
