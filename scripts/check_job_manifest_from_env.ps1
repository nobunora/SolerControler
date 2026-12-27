# 分離構成のCloud Run Job/Schedulerの定義(separated_job_manifest.json)と本番を比較する。
# 読み取り(list)だけを行い、表示は短い名前と設定値に限る。差分があれば終了コード1。
param(
    [string]$ManifestPath = '',
    # 指定した場合はクラウドへ接続せず、{"jobs":[...],"schedulers":[...]} のJSONと比較する。
    [string]$SnapshotPath = '',
    [string]$EnvPath = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not $ManifestPath) { $ManifestPath = Join-Path $PSScriptRoot 'separated_job_manifest.json' }
$manifest = Get-Content -LiteralPath $ManifestPath -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable

if ($SnapshotPath) {
    $snapshot = Get-Content -LiteralPath $SnapshotPath -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
} else {
    . (Join-Path $PSScriptRoot 'production_env.ps1')
    if ($EnvPath) { Import-ProductionEnv -Path $EnvPath } else { Import-ProductionEnv }
    $project = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
    $region = Get-RequiredProductionEnv 'GCP_REGION'
    $schedulerRegion = Get-RequiredProductionEnv 'GCP_SCHEDULER_REGION'
    $gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'

    function Read-CloudList([string[]]$Arguments) {
        $output = (& $gcloud @Arguments --project $project --format json) -join "`n"
        # gcloudの出力には識別子が含まれ得るので、失敗時も本文は表示しない。
        if ($LASTEXITCODE -ne 0) { throw "Read-only cloud query failed: $($Arguments[0..2] -join ' ')" }
        return @($output | ConvertFrom-Json -AsHashtable)
    }
    $snapshot = @{ jobs = @(Read-CloudList @('run', 'jobs', 'list', '--region', $region)) }
    $snapshot.schedulers = @(Read-CloudList @('scheduler', 'jobs', 'list', '--location', $schedulerRegion))
    if ($region -ne $schedulerRegion) {
        $snapshot.schedulers += @(Read-CloudList @('scheduler', 'jobs', 'list', '--location', $region))
    }
}

function Get-Value($Table, [string]$Key, $Default = $null) {
    if ($null -ne $Table -and $Table.Contains($Key)) { return $Table[$Key] }
    return $Default
}

# 一時的に差し替えられた引数にはバケット名などが入り得るため、安全な形だけ表示する。
function Format-Shown([string]$Value) {
    if ($Value -match '^[A-Za-z0-9_./* \-]*$' -and $Value.Length -le 80) { return $Value }
    return '<hidden>'
}

$differences = [Collections.Generic.List[string]]::new()
function Compare-Field([string]$Kind, [string]$Name, [string]$Field, $Expected, $Actual) {
    if ([string]$Expected -cne [string]$Actual) {
        $differences.Add("$Kind $Name $Field expected=$(Format-Shown ([string]$Expected)) actual=$(Format-Shown ([string]$Actual))")
    }
}

$jobs = @{}
foreach ($job in $snapshot.jobs) { $jobs[[string]$job.metadata.name] = $job }
foreach ($expected in $manifest.jobs) {
    $name = $expected.name
    if (-not $jobs.ContainsKey($name)) { $differences.Add("job $name missing in production"); continue }
    $execution = $jobs[$name].spec.template.spec
    $task = $execution.template.spec
    $container = $task.containers[0]
    $image = ((([string]$container.image) -split '/')[-1] -split '[@:]')[0]
    $role = if ($image -match '-(planner|control)$') { $Matches[1] } else { 'other' }
    $limits = Get-Value (Get-Value $container 'resources') 'limits'
    Compare-Field 'job' $name 'image_role' $expected.image_role $role
    Compare-Field 'job' $name 'command' ($expected.command -join ' ') (@(Get-Value $container 'command' @()) -join ' ')
    Compare-Field 'job' $name 'args' ($expected.args -join ' ') (@(Get-Value $container 'args' @()) -join ' ')
    Compare-Field 'job' $name 'memory' $expected.memory (Get-Value $limits 'memory')
    Compare-Field 'job' $name 'cpu' $expected.cpu (Get-Value $limits 'cpu')
    Compare-Field 'job' $name 'task_timeout_seconds' $expected.task_timeout_seconds (Get-Value $task 'timeoutSeconds')
    Compare-Field 'job' $name 'max_retries' $expected.max_retries (Get-Value $task 'maxRetries' 0)
    Compare-Field 'job' $name 'task_count' $expected.task_count (Get-Value $execution 'taskCount' 1)
}

$schedulers = @{}
foreach ($scheduler in $snapshot.schedulers) { $schedulers[([string]$scheduler.name -split '/')[-1]] = $scheduler }
foreach ($expected in $manifest.schedulers) {
    $name = $expected.name
    if (-not $schedulers.ContainsKey($name)) { $differences.Add("scheduler $name missing in production"); continue }
    $actual = $schedulers[$name]
    $target = Get-Value $actual 'httpTarget'
    $targetJob = if ([string](Get-Value $target 'uri') -match '/jobs/([^/:]+):run$') { $Matches[1] } else { 'other' }
    $retry = Get-Value $actual 'retryConfig'
    Compare-Field 'scheduler' $name 'schedule' $expected.schedule (Get-Value $actual 'schedule')
    Compare-Field 'scheduler' $name 'time_zone' $expected.time_zone (Get-Value $actual 'timeZone')
    Compare-Field 'scheduler' $name 'state' $expected.state (Get-Value $actual 'state')
    Compare-Field 'scheduler' $name 'target_job' $expected.target_job $targetJob
    Compare-Field 'scheduler' $name 'http_method' $expected.http_method (Get-Value $target 'httpMethod')
    Compare-Field 'scheduler' $name 'has_body' $expected.has_body ([bool](Get-Value $target 'body'))
    Compare-Field 'scheduler' $name 'attempt_deadline' $expected.attempt_deadline (Get-Value $actual 'attemptDeadline')
    Compare-Field 'scheduler' $name 'retry_count' $expected.retry.retry_count (Get-Value $retry 'retryCount' 0)
    Compare-Field 'scheduler' $name 'max_retry_duration' $expected.retry.max_retry_duration (Get-Value $retry 'maxRetryDuration' '0s')
    Compare-Field 'scheduler' $name 'min_backoff' $expected.retry.min_backoff (Get-Value $retry 'minBackoffDuration')
    Compare-Field 'scheduler' $name 'max_backoff' $expected.retry.max_backoff (Get-Value $retry 'maxBackoffDuration')
    Compare-Field 'scheduler' $name 'max_doublings' $expected.retry.max_doublings (Get-Value $retry 'maxDoublings')
}

foreach ($extra in $jobs.Keys | Where-Object { $_ -notin @($manifest.jobs.name) } | Sort-Object) {
    $differences.Add("job $(Format-Shown $extra) exists in production but not in the manifest")
}
foreach ($extra in $schedulers.Keys | Where-Object { $_ -notin @($manifest.schedulers.name) } | Sort-Object) {
    $differences.Add("scheduler $(Format-Shown $extra) exists in production but not in the manifest")
}

if ($differences.Count) {
    $differences | ForEach-Object { Write-Host "DIFF $_" }
    Write-Host "Job manifest differences: $($differences.Count). No production resource was changed."
    exit 1
}
Write-Host "Job manifest matches production ($($manifest.jobs.Count) jobs, $($manifest.schedulers.Count) schedulers). No production resource was changed."
