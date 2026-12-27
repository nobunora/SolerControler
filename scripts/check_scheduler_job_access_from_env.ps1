param(
    [switch]$ValidateOnly,
    [switch]$Repair
)

# 6本の Cloud Scheduler が、呼び出し先の Cloud Run ジョブを起動する権限を持つか確認する。
# 既定と -ValidateOnly は読み取りだけ。-Repair は欠けている権限を、そのジョブにだけ付ける。

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot

. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv

$projectId = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$region = Get-RequiredProductionEnv 'GCP_REGION'
$schedulerRegion = Get-ProductionEnv 'GCP_SCHEDULER_REGION' $region
$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'
$apply = $Repair -and -not $ValidateOnly

# 06:45 の予定は環境変数の上書きを付けて 03 ジョブを起動するため、run.invoker では足りない。
# 呼び出しの身元もジョブの実行用サービスアカウントで、作成先は GCP_REGION である
# (configure_charge_resume_from_env.ps1 と同じ)。
$targets = @(
    @{ scheduler = 'solar-forecast-daily-0230'; job = 'solar-forecast-daily'; location = $schedulerRegion; role = 'roles/run.invoker' },
    @{ scheduler = 'solar-battery-run-23'; job = 'solar-battery-23'; location = $schedulerRegion; role = 'roles/run.invoker' },
    @{ scheduler = 'solar-battery-run-03'; job = 'solar-battery-03'; location = $schedulerRegion; role = 'roles/run.invoker' },
    @{ scheduler = 'solar-battery-run-07'; job = 'solar-battery-07'; location = $schedulerRegion; role = 'roles/run.invoker' },
    @{ scheduler = 'solar-charge-deadline'; job = 'solar-battery-03'; location = $region; role = 'roles/run.jobsExecutorWithOverrides' },
    @{ scheduler = 'solar-drive-backup-daily'; job = 'solar-drive-backup'; location = $schedulerRegion; role = 'roles/run.invoker' }
)

function Read-CloudJson([string[]]$CloudArguments) {
    $output = & $gcloud @CloudArguments '--project' $projectId '--format' 'json' 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return ($output -join "`n") | ConvertFrom-Json -AsHashtable
}

function Test-JobGrant($Policy, [string]$Role, [string]$Member) {
    # 条件付きの付与は、起動できる保証にならないので数えない。
    $bindings = @($Policy['bindings'] | Where-Object {
            $_ -and $_['role'] -eq $Role -and -not $_.ContainsKey('condition') -and @($_['members']) -contains $Member
        })
    return $bindings.Count -gt 0
}

function Test-SchedulerAccess($Target) {
    $scheduler = Read-CloudJson @('scheduler', 'jobs', 'describe', $Target.scheduler, '--location', $Target.location)
    if (-not $scheduler) { return @{ result = 'NG'; reason = 'scheduler_unreadable' } }
    $http = $scheduler['httpTarget']
    # 呼び出し先が想定のジョブでなければ、権限を付けない。
    if (-not $http -or $http['uri'] -cne "https://run.googleapis.com/v2/projects/$projectId/locations/$region/jobs/$($Target.job):run") {
        return @{ result = 'NG'; reason = 'unexpected_target' }
    }
    $auth = if ($http['oauthToken']) { $http['oauthToken'] } else { $http['oidcToken'] }
    $account = if ($auth) { [string]$auth['serviceAccountEmail'] } else { '' }
    if (-not $account) { return @{ result = 'NG'; reason = 'service_account_missing' } }

    # 想定外の身元には権限を付けない。
    if ($Target.scheduler -eq 'solar-charge-deadline') {
        $job = Read-CloudJson @('run', 'jobs', 'describe', $Target.job, '--region', $region)
        if (-not $job) { return @{ result = 'NG'; reason = 'job_unreadable' } }
        $expected = $account -ceq [string]$job['spec']['template']['spec']['template']['spec']['serviceAccountName']
    } else {
        $expected = $account -clike 'solar-battery-scheduler-sa@*.iam.gserviceaccount.com'
    }
    if (-not $expected) { return @{ result = 'NG'; reason = 'unexpected_service_account' } }

    $policy = Read-CloudJson @('run', 'jobs', 'get-iam-policy', $Target.job, '--region', $region)
    if (-not $policy) { return @{ result = 'NG'; reason = 'job_policy_unreadable' } }
    $member = "serviceAccount:$account"
    $state = [string]$scheduler['state']
    if (Test-JobGrant $policy $Target.role $member) {
        return @{ result = 'OK'; reason = 'granted'; state = $state }
    }
    return @{ result = 'NG'; reason = 'binding_missing'; state = $state; member = $member }
}

$results = @()
foreach ($target in $targets) {
    $check = Test-SchedulerAccess $target
    $repaired = $false
    if ($apply -and $check.reason -eq 'binding_missing') {
        & $gcloud run jobs add-iam-policy-binding $target.job --project $projectId --region $region `
            --member $check.member --role $target.role --quiet *> $null
        if ($LASTEXITCODE -eq 0) {
            # 付与後に読み直して確かめる。
            $check = Test-SchedulerAccess $target
            $repaired = $check.result -eq 'OK'
        }
    }
    $line = "$($check.result) $($target.scheduler) -> $($target.job) $($target.role) ($($check.reason))"
    if ($check.ContainsKey('state') -and $check.state -ne 'ENABLED') { $line += " state=$($check.state)" }
    if ($repaired) { $line += ' repaired' }
    Write-Host $line
    $results += [ordered]@{
        scheduler = $target.scheduler; job = $target.job; role = $target.role
        result = $check.result; reason = $check.reason; repaired = $repaired
    }
}

if ($apply) {
    # 記録には短い名前と結果だけを残し、識別子は書かない。
    $directory = Join-Path $repoRoot 'artifacts/deployment_state'
    New-Item -ItemType Directory -Force -Path $directory | Out-Null
    $record = Join-Path $directory ("scheduler-access-{0}.json" -f [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ'))
    @{ checked_at = [DateTime]::UtcNow.ToString('o'); results = $results } |
        ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $record -Encoding utf8NoBOM
    Write-Host "Recorded: artifacts/deployment_state/$(Split-Path $record -Leaf)"
}

$failed = @($results | Where-Object { $_.result -ne 'OK' })
if ($failed.Count) {
    throw "Scheduler job access check failed for $($failed.Count) of $($results.Count) schedulers."
}
$mode = if ($apply) { 'Repair mode' } else { 'Read-only check; no mutation was performed' }
Write-Host "Scheduler job access passed for $($results.Count) schedulers. $mode."
