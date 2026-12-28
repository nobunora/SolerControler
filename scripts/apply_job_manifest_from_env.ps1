# 分離構成のCloud Run JobとSchedulerを、定義一覧(separated_job_manifest.json)に合わせて作成・更新する。
#
#   1. -ValidateOnly で差分と計画SHAを表示する(本番は変更しない)。
#   2. 利用者の承認後、同じcommitで -ReviewedPlanSha256 <計画SHA> を付けて実行する。
#
# 反映するのは表示した差分だけ。imageの切替、Job・Schedulerの削除・実行はしない(imageは正式な本番反映の担当)。
# 環境変数を消すのは、一覧のretired_environmentに名前がある場合だけ。それ以外の余分な値は表示だけで触らない。
# 途中で失敗したら止めて記録を残し、同じ操作を自動では繰り返さない。残った差分は -ValidateOnly で確認する。
[CmdletBinding()]
param(
    [switch]$ValidateOnly,
    [string]$ReviewedPlanSha256 = '',
    [string]$StatePath = '',
    [string]$ManifestPath = '',
    # -ValidateOnly専用。クラウドへ接続せず、保存済みJSONとの差分から計画を作る。
    [string]$SnapshotPath = '',
    [string]$EnvPath = '',
    # 同じ役割の既存Jobがない環境で新規作成するときだけ指定する(@sha256:で固定したimage)。
    [string]$PlannerImage = '',
    [string]$ControlImage = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot
. (Join-Path $PSScriptRoot 'production_env.ps1')
. (Join-Path $PSScriptRoot 'job_manifest.ps1')
if ($SnapshotPath -and -not $ValidateOnly) { throw 'SnapshotPath is accepted only with -ValidateOnly.' }
if (-not $ManifestPath) { $ManifestPath = Join-Path $PSScriptRoot 'separated_job_manifest.json' }
$manifest = Read-JobManifest $ManifestPath
$nightScheduleJson = python -m app.runtime.night_soc_time_contract
if ($LASTEXITCODE -ne 0) { throw 'Failed to resolve the night charge schedule.' }
$nightSchedule = $nightScheduleJson | ConvertFrom-Json

# 一覧の誤編集で保護値が下がったまま反映されないように、差分を読む前に検査する。
function Assert-ProtectedJobContract($Manifest, $NightSchedule) {
    $jobs = @{}
    foreach ($job in $Manifest.jobs) { $jobs[$job.name] = $job }
    $schedulers = @{}
    foreach ($scheduler in $Manifest.schedulers) { $schedulers[$scheduler.name] = $scheduler }

    # HISTORICAL_FAILURE_LOCK (2026-09-09 user-authorized retry replacement;
    # replaces the 2026-08-29 no-platform-retry rule):
    # permit three Cloud Run retries.  The runner waits 300 seconds before a
    # retry reaches the unchanged 03 I/O fences. The 2026-12-17 start change
    # adjusts the task budget by the added night window; 03:00 remains 14100.
    # Guarded by test_deploy_job03_time_ownership_semantics.
    $job03 = $jobs['solar-battery-03']
    if ($job03.max_retries -ne 3 -or $job03.task_timeout_seconds -ne $NightSchedule.control_timeout_seconds -or
        $job03.environment.CLOUD_JOB_SLOT -ne '03' -or $schedulers['solar-battery-run-03'].schedule -ne $NightSchedule.control_cron) {
        throw 'Job manifest violates the protected 03 job contract (3 retries, timeout and start from night_soc_time_contract.py).'
    }

    # HISTORICAL_FAILURE_LOCK (ee84e43, bf48f42, 5e46ff8): the live settings
    # probe is explicit, non-scheduled, and must never be retried automatically.
    $probe = $jobs['solar-battery-settings-roundtrip']
    if ($probe.max_retries -ne 0 -or $probe.task_count -ne 1 -or $probe.environment.CLOUD_JOB_SLOT -ne 'settings-roundtrip' -or
        $probe.environment.DRY_RUN -ne 'false' -or
        @($Manifest.schedulers | Where-Object { $_.target_job -eq 'solar-battery-settings-roundtrip' }).Count) {
        throw 'Job manifest violates the protected settings round-trip contract (no retry, no Scheduler).'
    }
    if ($schedulers['solar-forecast-daily-0230'].schedule -ne $NightSchedule.forecast_cron) {
        throw 'Job manifest forecast schedule differs from night_soc_time_contract.py.'
    }
}
Assert-ProtectedJobContract $manifest $nightSchedule

if ($EnvPath) { Import-ProductionEnv -Path $EnvPath } elseif (-not $SnapshotPath) { Import-ProductionEnv }
$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'
if (-not $SnapshotPath) {
    $project = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
    $region = Get-RequiredProductionEnv 'GCP_REGION'
    $schedulerRegion = Get-RequiredProductionEnv 'GCP_SCHEDULER_REGION'
}

function Read-Snapshot {
    if ($SnapshotPath) { return Get-Content -LiteralPath $SnapshotPath -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable }
    return Read-JobSnapshot -Gcloud $gcloud -Project $project -Region $region -SchedulerRegion $schedulerRegion
}

# 差分をJob/Schedulerごとにまとめる。安全に反映できないものはmanualとし、理由を示して触らない。
function Get-ApplyPlan($Manifest, $Differences) {
    $plan = [Collections.Generic.List[object]]::new()
    foreach ($group in $Differences | Group-Object Kind, Name) {
        $kind = $group.Group[0].Kind
        $name = $group.Group[0].Name
        $fields = @($group.Group.Field)
        $table = if ($kind -eq 'job') { $Manifest.jobs } else { $Manifest.schedulers }
        $definition = @($table | Where-Object { $_.name -eq $name }) | Select-Object -First 1
        $manual = @($fields | Where-Object { $_ -in @('unmanaged', 'has_body') -or $_ -like 'unmanaged_env:*' })
        $reason = ''
        if ('unmanaged' -in $fields) { $reason = 'not in the manifest; this script never deletes or adopts resources' }
        elseif ('missing' -in $fields -and $definition.Contains('created_by')) { $reason = "create it with $($definition.created_by)" }
        elseif ('image_role' -in $fields) { $reason = 'image role differs; release it with deploy_production_from_env.ps1 first' }
        if ($reason) { $manual = $fields }
        elseif ($manual.Count) { $reason = 'extra environment or request body is not changed by this script' }
        $apply = @($fields | Where-Object { $_ -notin $manual })
        $plan.Add([pscustomobject]@{
            Kind = $kind; Name = $name; Definition = $definition; Reason = $reason
            Action = if ('missing' -in $apply) { 'create' } else { 'update' }
            Fields = $apply; Manual = $manual
            Lines = @($group.Group | Where-Object { $_.Field -in $apply } | ForEach-Object Line)
            ManualLines = @($group.Group | Where-Object { $_.Field -in $manual } | ForEach-Object Line)
        })
    }
    return , $plan.ToArray()
}

function Get-PlanSha256($Plan) {
    $manifestSha = (Get-FileHash -LiteralPath $ManifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $text = (@($manifestSha) + @($Plan | ForEach-Object { $entry = $_; $entry.Lines | ForEach-Object { "$($entry.Action) $_" } })) -join "`n"
    return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($text))).ToLowerInvariant()
}

$snapshot = Read-Snapshot
$plan = Get-ApplyPlan $manifest (Get-JobManifestDifferences $manifest $snapshot)
$planned = @($plan | Where-Object { $_.Fields.Count })
$planSha = Get-PlanSha256 $planned
foreach ($entry in $plan) {
    foreach ($line in $entry.Lines) { Write-Host "PLAN $($entry.Action) $line" }
    foreach ($line in $entry.ManualLines) { Write-Host "MANUAL $line ($($entry.Reason))" }
}
Write-Host "Resources to change: $($planned.Count). Plan SHA-256: $planSha"
if ($ValidateOnly) {
    Write-Host 'Job manifest plan completed. No production resource was changed.'
    return
}
if (-not $planned.Count) { Write-Host 'Nothing to apply. No production resource was changed.'; return }

if ($ReviewedPlanSha256 -cne $planSha) {
    throw 'ReviewedPlanSha256 must match the current plan. Run -ValidateOnly, review the differences, then pass its Plan SHA-256.'
}
$commit = (git rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40}$' -or @(git status --porcelain --untracked-files=all).Count) {
    throw 'Applying the job manifest requires a fixed commit and a clean worktree.'
}
# 夜間の制御・予測・23時の切替と重ねない。既存の昼間の反映時間帯(07:15-22:29)と同じで、時刻になれば実行できる。
$minutes = Get-JstMinutes
if ($minutes -lt 435 -or $minutes -ge 1350) { throw 'Job manifest changes are allowed only from 07:15 through 22:29 JST.' }

$stateRoot = [IO.Path]::GetFullPath((Join-Path $repoRoot 'artifacts/deployment_state'))
if (-not $StatePath) { $StatePath = Join-Path $stateRoot "job-manifest-$([DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')).json" }
$StatePath = [IO.Path]::GetFullPath($StatePath, $repoRoot)
if (-not $StatePath.StartsWith($stateRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'StatePath must be inside artifacts/deployment_state.'
}
if (Test-Path -LiteralPath $StatePath) { throw 'State already exists; use a new StatePath.' }
$state = [ordered]@{
    schema_version = 1; kind = 'job_manifest_apply'; repository_commit = $commit; plan_sha256 = $planSha; status = 'running'
    started_at = [DateTime]::UtcNow.ToString('o'); completed_at = $null
    resources = @($planned | ForEach-Object { [ordered]@{ kind = $_.Kind; name = $_.Name; action = $_.Action; differences = $_.Lines; status = 'not_started' } })
    manual = @($plan | ForEach-Object ManualLines); follow_up = @(); remaining = @()
}
function Save-State {
    New-Item -ItemType Directory -Force -Path $stateRoot | Out-Null
    $state | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath "$StatePath.part" -Encoding utf8
    Move-Item -LiteralPath "$StatePath.part" -Destination $StatePath -Force
}

function Invoke-Cloud([string[]]$Arguments) {
    $output = (& $gcloud @Arguments 2>&1) -join "`n"
    # 出力には識別子が含まれ得るので表示しない。
    if ($LASTEXITCODE -ne 0) { throw "Cloud operation failed: $($Arguments[0..2] -join ' '). Inspect the resource read-only before another attempt." }
    return $output
}

# 値の引用符崩れと、コマンド行への識別子の露出を避けるため、flagsは一時ファイルで渡して必ず消す。
function Invoke-CloudWithFlags([string[]]$Arguments, $Flags) {
    $flagsPath = "$StatePath.flags.private.json"
    try {
        $Flags | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $flagsPath -Encoding utf8NoBOM
        Invoke-Cloud ($Arguments + @('--project', $project, '--flags-file', $flagsPath, '--quiet')) | Out-Null
    } finally { Remove-Item -LiteralPath $flagsPath -Force -ErrorAction SilentlyContinue }
}

function Assert-Idle([string]$Job) {
    $rows = @(Invoke-Cloud @('run', 'jobs', 'executions', 'list', '--job', $Job, '--region', $region, '--project', $project,
                             '--limit', '5', '--format', 'json') | ConvertFrom-Json -AsHashtable)
    foreach ($row in $rows) {
        if (-not (Get-TableValue (Get-TableValue $row 'status') 'completionTime')) { throw "An execution is active or inconclusive: $Job" }
    }
}

# 新規作成のimageは、同じ役割で稼働中のJobの固定digestを使う。可変タグは使わない。
function Resolve-RoleImage([string]$Role) {
    $image = if ($Role -eq 'planner') { $PlannerImage } else { $ControlImage }
    if (-not $image) {
        $names = @($manifest.jobs | Where-Object { $_.image_role -eq $Role } | ForEach-Object name)
        $images = @($snapshot.jobs | Where-Object { $_.metadata.name -in $names } |
            ForEach-Object { [string]$_.spec.template.spec.template.spec.containers[0].image } | Sort-Object -Unique)
        if ($images.Count -ne 1) { throw "A single deployed $Role image was not found; pass its immutable digest explicitly." }
        $image = $images[0]
    }
    $package = "$region-docker.pkg.dev/$project/$(Get-RequiredProductionEnv 'GCP_RUNNER_REPOSITORY')/$(Get-RequiredProductionEnv 'GCP_RUNNER_IMAGE_NAME')-$Role@sha256:"
    if (-not $image.StartsWith($package) -or $image -notmatch '@sha256:[0-9a-f]{64}$') { throw "The $Role image must be an immutable digest of the configured repository." }
    return $image
}

function Resolve-RequiredValue([string]$Template) {
    $value = Expand-ManifestValue $Template
    if ($null -eq $value) { throw "A required .env setting is missing: $Template" }
    return $value
}

function Get-JobFlags($Entry) {
    $job = $Entry.Definition
    $create = $Entry.Action -eq 'create'
    $flags = [ordered]@{}
    if ($create -or 'command' -in $Entry.Fields) { $flags['--command'] = @($job.command) }
    if ($create -or 'args' -in $Entry.Fields) { $flags['--args'] = @($job.args) }
    if ($create -or 'memory' -in $Entry.Fields) { $flags['--memory'] = $job.memory }
    if ($create -or 'cpu' -in $Entry.Fields) { $flags['--cpu'] = $job.cpu }
    if ($create -or 'task_timeout_seconds' -in $Entry.Fields) { $flags['--task-timeout'] = "$($job.task_timeout_seconds)s" }
    if ($create -or 'max_retries' -in $Entry.Fields) { $flags['--max-retries'] = $job.max_retries }
    if ($create -or 'task_count' -in $Entry.Fields) { $flags['--tasks'] = $job.task_count }
    $environment = Get-ExpectedEnvironment $manifest $job
    $values = [ordered]@{}
    foreach ($key in $environment.Keys) {
        if ($create -or "env:$key" -in $Entry.Fields) { $values[$key] = Resolve-RequiredValue ([string]$environment[$key]) }
    }
    $secrets = Get-ExpectedSecretEnvironment $manifest $job
    $references = [ordered]@{}
    foreach ($key in $secrets.Keys) {
        if ($create -or "secret:$key" -in $Entry.Fields) { $references[$key] = "$(Resolve-RequiredValue $secrets[$key]):latest" }
    }
    if ($create) {
        $flags['--image'] = Resolve-RoleImage $job.image_role
        $flags['--service-account'] = Get-RequiredProductionEnv 'GCP_RUN_SERVICE_ACCOUNT'
        # 出典のcommitはこの操作では証明できないので空にする。次の正式な本番反映が記録する。
        $values['PLAN_SOURCE_REVISION'] = ''
        $values['PLAN_IMAGE_DIGEST'] = ($flags['--image'] -split '@')[-1]
    }
    $verb = if ($create) { 'set' } else { 'update' }
    if ($values.Count) { $flags["--$verb-env-vars"] = $values }
    if ($references.Count) { $flags["--$verb-secrets"] = $references }
    $removed = @($Entry.Fields | Where-Object { $_ -like 'retired_env:*' } | ForEach-Object { $_.Substring('retired_env:'.Length) })
    if ($removed.Count) { $flags['--remove-env-vars'] = $removed }
    return $flags
}

# 起動用のservice accountは、既に動いているSchedulerと同じものを使う(要求本文を持つ停止guardは別の識別)。
function Resolve-SchedulerAccount {
    foreach ($definition in $manifest.schedulers | Where-Object { -not $_.has_body }) {
        foreach ($actual in $snapshot.schedulers | Where-Object { ([string]$_.name -split '/')[-1] -eq $definition.name }) {
            $account = Get-TableValue (Get-TableValue (Get-TableValue $actual 'httpTarget') 'oauthToken') 'serviceAccountEmail'
            if ($account) { return [string]$account }
        }
    }
    return "solar-battery-scheduler-sa@$project.iam.gserviceaccount.com"
}

function Get-SchedulerFlags($Entry) {
    $scheduler = $Entry.Definition
    $create = $Entry.Action -eq 'create'
    $flags = [ordered]@{}
    if ($create -or 'schedule' -in $Entry.Fields) { $flags['--schedule'] = $scheduler.schedule }
    if ($create -or 'time_zone' -in $Entry.Fields) { $flags['--time-zone'] = $scheduler.time_zone }
    if ($create -or 'target_job' -in $Entry.Fields) {
        $flags['--uri'] = "https://run.googleapis.com/v2/projects/$project/locations/$region/jobs/$($scheduler.target_job):run"
    }
    if ($create -or 'http_method' -in $Entry.Fields) { $flags['--http-method'] = $scheduler.http_method }
    if ($create -or 'attempt_deadline' -in $Entry.Fields) { $flags['--attempt-deadline'] = $scheduler.attempt_deadline }
    if ($create -or 'retry_count' -in $Entry.Fields) { $flags['--max-retry-attempts'] = $scheduler.retry.retry_count }
    if ($create -or 'max_retry_duration' -in $Entry.Fields) { $flags['--max-retry-duration'] = $scheduler.retry.max_retry_duration }
    if ($create -or 'min_backoff' -in $Entry.Fields) { $flags['--min-backoff'] = $scheduler.retry.min_backoff }
    if ($create -or 'max_backoff' -in $Entry.Fields) { $flags['--max-backoff'] = $scheduler.retry.max_backoff }
    if ($create -or 'max_doublings' -in $Entry.Fields) { $flags['--max-doublings'] = $scheduler.retry.max_doublings }
    if ($create) { $flags['--oauth-service-account-email'] = Resolve-SchedulerAccount }
    return $flags
}

# 起動権限がないとSchedulerはHTTP 403で失敗し、Jobの実行が1件も作られない(2026-12-26に確認した障害)。
function Grant-SchedulerInvoker([string]$Job) {
    $member = "serviceAccount:$(Resolve-SchedulerAccount)"
    Invoke-Cloud @('run', 'jobs', 'add-iam-policy-binding', $Job, '--region', $region, '--project', $project,
                   '--member', $member, '--role', 'roles/run.invoker') | Out-Null
    $policy = Invoke-Cloud @('run', 'jobs', 'get-iam-policy', $Job, '--region', $region, '--project', $project, '--format', 'json') | ConvertFrom-Json -AsHashtable
    if (-not @(Get-TableValue $policy 'bindings' @() | Where-Object { $_.role -eq 'roles/run.invoker' -and $_.members -contains $member }).Count) {
        throw "Scheduler invocation grant could not be verified: $Job"
    }
}

function Invoke-PlanEntry($Entry) {
    $location = if ($Entry.Kind -eq 'job') { @('--region', $region) } else { @('--location', $schedulerRegion) }
    if ($Entry.Kind -eq 'job') {
        if ($Entry.Action -eq 'update') { Assert-Idle $Entry.Name }
        Invoke-CloudWithFlags (@('run', 'jobs', $Entry.Action, $Entry.Name) + $location) (Get-JobFlags $Entry)
        if ($Entry.Action -eq 'create' -and @($manifest.schedulers | Where-Object { $_.target_job -eq $Entry.Name }).Count) {
            Grant-SchedulerInvoker $Entry.Name
        }
        if ($Entry.Action -eq 'create' -and $Entry.Name -eq 'solar-battery-03') {
            $state.follow_up += 'solar-battery-03 was created without the charge-resume settings; configure_charge_resume_from_env.ps1 owns them (monitoring continues without them).'
        }
        return
    }
    $flags = Get-SchedulerFlags $Entry
    if ($flags.Count) { Invoke-CloudWithFlags (@('scheduler', 'jobs', $Entry.Action, 'http', $Entry.Name) + $location) $flags }
    if ('state' -in $Entry.Fields) {
        $verb = if ($Entry.Definition.state -eq 'ENABLED') { 'resume' } else { 'pause' }
        Invoke-Cloud (@('scheduler', 'jobs', $verb, $Entry.Name) + $location + @('--project', $project)) | Out-Null
    }
}

Save-State
try {
    # Schedulerは起動先のJobが先に必要なので、Jobから反映する。
    $ordered = @($planned | Where-Object { $_.Kind -eq 'job' }) + @($planned | Where-Object { $_.Kind -eq 'scheduler' })
    foreach ($entry in $ordered) {
        $record = $state.resources | Where-Object { $_.kind -eq $entry.Kind -and $_.name -eq $entry.Name } | Select-Object -First 1
        $record.status = 'running'
        Save-State
        try { Invoke-PlanEntry $entry } catch { $record.status = 'failed'; throw }
        $record.status = 'applied'
        Save-State
    }
    # 終了コードではなく、読み戻した値で判定する。
    $after = Get-ApplyPlan $manifest (Get-JobManifestDifferences $manifest (Read-Snapshot))
    $state.remaining = @($after | ForEach-Object Lines)
    if ($state.remaining.Count) { throw 'Read-back still differs from the manifest; run -ValidateOnly before another attempt.' }
    foreach ($record in $state.resources) { $record.status = 'verified' }
    $state.status = 'success'
} catch {
    $state.status = 'failed'
    throw
} finally {
    $state.completed_at = [DateTime]::UtcNow.ToString('o')
    Save-State
}
foreach ($line in $state.follow_up) { Write-Host "FOLLOW-UP $line" }
Write-Host "Job manifest applied and read back: $($planned.Count) resources. Manual items left: $($state.manual.Count)."
