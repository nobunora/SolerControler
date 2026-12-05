param(
    [Parameter(Mandatory = $true)][ValidateSet('prepare', 'apply', 'verify', 'probe', 'curves')][string]$Stage,
    [Parameter(Mandatory = $true)][string]$StatePath,
    [string]$RateEvidencePath,
    [string]$PreflightStatePath,
    [string]$ExpectedControlImage,
    [switch]$ValidateOnly
)
# Dedicated provisioning boundary: the existing image-only deployment wrapper
# cannot create a queue or grant its narrowly scoped invocation permissions.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'
$projectId = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$region = Get-RequiredProductionEnv 'GCP_REGION'
$head = (git rev-parse HEAD).Trim()
$directory = $StatePath + '.d'
$null = New-Item -ItemType Directory -Force -Path $directory
$privateOutput = Join-Path $directory 'cloud-response.private.txt'
function Read-Cloud {
    param([string[]]$CloudArguments)
    & $gcloud @CloudArguments *> $privateOutput
    if ($LASTEXITCODE -ne 0) { throw 'Cloud read failed; inspect the private response, do not retry mutations.' }
    return Get-Content -LiteralPath $privateOutput -Raw | ConvertFrom-Json -AsHashtable
}
function Save-State { $script:state | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $StatePath -Encoding utf8 }
function Assert-DeadlineGuard {
    param([hashtable]$Guard, [string]$JobResource, [string]$ServiceAccount)
    $body = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Guard.httpTarget.body)) | ConvertFrom-Json -AsHashtable
    $containers = @($body.overrides.containerOverrides)
    $entries = @($containers[0].env)
    if ($Guard.schedule -ne '45 6 * * *' -or $Guard.timeZone -ne 'Asia/Tokyo' -or $Guard.state -ne 'ENABLED' -or
        $Guard.httpTarget.uri -ne "https://run.googleapis.com/v2/${JobResource}:run" -or
        $Guard.httpTarget.oauthToken.serviceAccountEmail -ne $ServiceAccount -or
        $containers.Count -ne 1 -or $entries.Count -ne 1 -or
        $entries[0].name -ne 'CHARGE_RESUME_DEADLINE_REQUEST' -or $entries[0].value -ne 'true' -or
        $containers[0].ContainsKey('args') -or $containers[0].ContainsKey('command')) {
        throw 'Deadline guard body, identity or schedule did not match; handoff must remain disabled.'
    }
}
if ($Stage -eq 'curves') {
    if (@(git status --porcelain --untracked-files=all).Count -ne 0) { throw 'Clean committed source is required.' }
    $preflight = Get-Content -LiteralPath $PreflightStatePath -Raw | ConvertFrom-Json
    if ($preflight.repository_commit -ne $head -or $preflight.status -ne 'passed' -or
        @($preflight.checks | Where-Object status -ne 'success').Count -ne 0) { throw 'Passed same-commit preflight required.' }
    $curveText = (Get-Content -LiteralPath $RateEvidencePath -Raw | ConvertFrom-Json | ConvertTo-Json -Depth 20 -Compress)
    $validator = 'import json,sys; from app.runtime.charge_resume_policy import fastest_night_rate; d=json.load(open(sys.argv[1],encoding="utf-8-sig")); assert d["schema_version"]==1 and 0<len(d["curves"])<=31; [fastest_night_rate([c],start_soc=c[0][1],target_soc=c[-1][1]) for c in d["curves"]]'
    & python -c $validator $RateEvidencePath
    if ($LASTEXITCODE -ne 0 -or [Text.Encoding]::UTF8.GetByteCount($curveText) -gt 30000) { throw 'Invalid or oversized night curves.' }
    $current = Read-Cloud @('run', 'jobs', 'describe', 'solar-battery-03', '--project', $projectId, '--region', $region, '--format=json')
    $jobResource = "projects/$projectId/locations/$region/jobs/solar-battery-03"
    $taskSpec = $current.spec.template.spec.template.spec
    if ($ExpectedControlImage -notmatch '@sha256:[0-9a-f]{64}$' -or $taskSpec.containers[0].image -ne $ExpectedControlImage) { throw 'Immutable control image mismatch.' }
    $guard = Read-Cloud @('scheduler', 'jobs', 'describe', 'solar-charge-deadline', '--project', $projectId, '--location', $region, '--format=json')
    Assert-DeadlineGuard -Guard $guard -JobResource $jobResource -ServiceAccount $taskSpec.serviceAccountName
    $executions = @(Read-Cloud @('run', 'jobs', 'executions', 'list', '--job', 'solar-battery-03', '--project', $projectId, '--region', $region, '--limit=10', '--format=json'))
    if (@($executions | Where-Object { -not $_.status.ContainsKey('completionTime') }).Count) { throw 'An existing 03 execution is unresolved.' }
    $evidenceSha = (Get-FileHash -LiteralPath $RateEvidencePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ValidateOnly) {
        if (Test-Path -LiteralPath $StatePath) { throw 'Use a fresh state path.' }
        $script:state = @{ status='prepared'; repository_commit=$head; evidence_sha256=$evidenceSha; previous_job=$current }
        Save-State
        Write-Output 'Prepared single-environment night-curve update; guard/image verified; no production mutation.'
        exit 0
    }
    $script:state = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json -AsHashtable
    if ($state.status -ne 'prepared' -or $state.repository_commit -ne $head -or $state.evidence_sha256 -ne $evidenceSha -or
        ($state.previous_job.spec | ConvertTo-Json -Depth 30 -Compress) -ne ($current.spec | ConvertTo-Json -Depth 30 -Compress)) { throw 'Prepared identity changed or apply unresolved; no repeat.' }
    $state.status='running'; Save-State
    $flags = Join-Path $directory 'curves-flags.private.json'
    @{ '--update-env-vars' = @{ CHARGE_RESUME_NIGHT_CURVES_JSON=$curveText } } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $flags -Encoding utf8NoBOM
    & $gcloud run jobs update solar-battery-03 --project $projectId --region $region --flags-file $flags --quiet *> $privateOutput
    if ($LASTEXITCODE -ne 0) { throw 'Curve update outcome requires exact read-only reconciliation; do not repeat.' }
    $after = Read-Cloud @('run', 'jobs', 'describe', 'solar-battery-03', '--project', $projectId, '--region', $region, '--format=json')
    $container = $after.spec.template.spec.template.spec.containers[0]
    $updated = @($container.env | Where-Object name -eq 'CHARGE_RESUME_NIGHT_CURVES_JSON')
    if ($container.image -ne $ExpectedControlImage -or $updated.Count -ne 1 -or $updated[0].value -ne $curveText) { throw 'Curve/image read-back mismatch.' }
    foreach ($entry in $taskSpec.containers[0].env) {
        if ($entry.name -eq 'CHARGE_RESUME_NIGHT_CURVES_JSON') { continue }
        $found = @($container.env | Where-Object name -eq $entry.name)
        if ($found.Count -ne 1 -or ($found[0] | ConvertTo-Json -Depth 10 -Compress) -ne ($entry | ConvertTo-Json -Depth 10 -Compress)) { throw 'Unrelated environment changed.' }
    }
    $state.status='configured'; $state.verified_at=[DateTime]::UtcNow.ToString('o'); Save-State
    Write-Output 'Night curves configured and read back; existing environment, image and deadline guard preserved.'
    exit 0
}
if ($Stage -eq 'prepare') {
    if (Test-Path -LiteralPath $StatePath) { throw 'Use a new state path.' }
    $rate = Get-Content -LiteralPath $RateEvidencePath -Raw | ConvertFrom-Json
    if ($rate.sample_count -lt 1 -or $rate.fastest_percent_per_hour -le 0 -or
        -not [double]::IsFinite($rate.fastest_percent_per_hour) -or $rate.source_sha256.Count -lt 1) {
        throw 'Measured charging evidence is required.'
    }
    $job = Read-Cloud @('run', 'jobs', 'describe', 'solar-battery-03', '--project', $projectId, '--region', $region, '--format=json')
    $spec = $job.spec.template.spec.template.spec
    $enabled = @(Read-Cloud @('services', 'list', '--enabled', '--project', $projectId, '--filter=config.name:cloudtasks.googleapis.com', '--format=json'))
    $queue = @()
    $guards = @(Read-Cloud @('scheduler', 'jobs', 'list', '--project', $projectId, '--location', $region, '--format=json'))
    $guard = @($guards | Where-Object { $_.name.EndsWith('/solar-charge-deadline') })
    if (@($enabled).Count -gt 0) {
        $queues = @(Read-Cloud @('tasks', 'queues', 'list', '--project', $projectId, '--location', $region, '--format=json'))
        $queue = @($queues | Where-Object { $_.name.EndsWith('/solar-charge-resume') })
        if ($queue.Count -gt 1) { throw 'Ambiguous resume queue.' }
    }
    $state = [ordered]@{
        schema_version = 1; repository_commit = $head; status = 'prepared'; steps = [ordered]@{}
        project = $projectId; region = $region; job = 'solar-battery-03'; queue = 'solar-charge-resume'
        service_account = $spec.serviceAccountName; previous_job = $job
        enable_api = (@($enabled).Count -eq 0); create_queue = (@($queue).Count -eq 0)
        create_guard = ($guard.Count -eq 0)
        fastest_rate = [double]$rate.fastest_percent_per_hour
        rate_evidence_sha256 = (Get-FileHash -LiteralPath $RateEvidencePath -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    Save-State
    Write-Output 'Prepared private queue/IAM/environment plan; no production mutation performed.'
    exit 0
}
$state = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json -AsHashtable
if ($state.project -ne $projectId -or $state.region -ne $region -or $state.repository_commit -ne $head) {
    throw 'Provisioning identity/commit mismatch.'
}
$queueResource = "projects/$projectId/locations/$region/queues/$($state.queue)"
$jobResource = "projects/$projectId/locations/$region/jobs/$($state.job)"
if ($Stage -eq 'probe') {
    if ($state.status -ne 'configured' -or $state.ContainsKey('delivery_probe')) { throw 'Probe requires configured state and must run only once.' }
    $preflight = Get-Content -LiteralPath $PreflightStatePath -Raw | ConvertFrom-Json
    if ($preflight.repository_commit -ne $head -or $preflight.status -ne 'passed' -or
        @($preflight.checks | Where-Object status -ne 'success').Count -ne 0) { throw 'Same-commit preflight is required.' }
    $nowJst = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, [TimeZoneInfo]::FindSystemTimeZoneById('Tokyo Standard Time'))
    if ($nowJst.Hour -lt 8 -or $nowJst.Hour -ge 22) { throw 'Delivery-only probe is restricted to 08:00–21:59 JST, outside device-control ownership.' }
    $nonce = [Guid]::NewGuid().ToString('N')
    $state.delivery_probe = @{ status = 'running'; nonce = $nonce; started_at = [DateTime]::UtcNow.ToString('o') }; Save-State
    $request = @{ date = $nowJst.ToString('yyyy-MM-dd'); plan_version = ('a' * 64); probe_id = $nonce } | ConvertTo-Json -Compress
    $probeBody = Join-Path $directory 'probe-body.private.json'
    @{ overrides = @{ containerOverrides = @(@{ env = @(@{ name = 'CHARGE_RESUME_REQUEST'; value = $request }) }) } } |
        ConvertTo-Json -Depth 10 -Compress | Set-Content -LiteralPath $probeBody -Encoding utf8NoBOM
    & $gcloud tasks create-http-task "delivery-probe-$nonce" --queue $state.queue --location $region --project $projectId `
        --url "https://run.googleapis.com/v2/${jobResource}:run" --method POST --header 'Content-Type:application/json' `
        --oauth-service-account-email $state.service_account --oauth-token-scope 'https://www.googleapis.com/auth/cloud-platform' `
        --body-file $probeBody --schedule-time ([DateTime]::UtcNow.AddSeconds(20).ToString('o')) --format=json 1> $privateOutput 2> "$privateOutput.stderr"
    if ($LASTEXITCODE -ne 0) { throw 'Task creation outcome needs reconciliation. Do not repeat probe.' }
    $state.delivery_probe.task = (Get-Content -LiteralPath $privateOutput -Raw | ConvertFrom-Json).name; Save-State
    $deadline = [DateTime]::UtcNow.AddSeconds(180)
    while ([DateTime]::UtcNow -lt $deadline) {
        $executions = @(Read-Cloud @('run', 'jobs', 'executions', 'list', '--job', $state.job, '--project', $projectId, '--region', $region, '--limit=5', '--format=json'))
        $matches = @()
        foreach ($entry in $executions) {
            $execution = Read-Cloud @('run', 'jobs', 'executions', 'describe', $entry.metadata.name, '--project', $projectId, '--region', $region, '--format=json')
            $requests = @($execution.spec.template.spec.containers[0].env | Where-Object { $_.name -eq 'CHARGE_RESUME_REQUEST' -and $_.ContainsKey('value') })
            if ($requests.Count -eq 1 -and $requests[0].value.Contains($nonce)) { $matches += ,$execution }
        }
        if ($matches.Count -gt 1) { throw 'Duplicate probe executions observed; do not resubmit.' }
        if ($matches.Count -eq 1) {
            $execution = $matches[0]
            $conditions = @{}
            foreach ($condition in $execution.status.conditions) { $conditions[$condition.type] = $condition.status }
            if ($conditions['Completed'] -eq 'False') { throw 'Delivery execution failed; inspect the exact execution, do not resubmit.' }
            if ($conditions['Completed'] -eq 'True') {
                foreach ($name in @('ResourcesAvailable', 'Started', 'ContainerReady')) {
                    if ($conditions[$name] -ne 'True') { throw 'Delivery execution readiness is not confirmed.' }
                }
                if ($execution.status.succeededCount -ne 1) { throw 'Delivery task success is not confirmed.' }
                $state.delivery_probe.status = 'passed'; $state.delivery_probe.execution = $execution.metadata.name
                $state.delivery_probe.completed_at = [DateTime]::UtcNow.ToString('o'); Save-State
                Write-Output 'Cloud Tasks delivery, OAuth job launch, overrides and terminal execution verified. Expired 03 request performed no device I/O.'
                exit 0
            }
        }
        Start-Sleep -Seconds 10
    }
    throw 'Delivery probe remains inconclusive. Reconcile the same task/execution without resubmitting.'
}
if ($Stage -eq 'verify') {
    $queue = Read-Cloud @('tasks', 'queues', 'describe', $state.queue, '--project', $projectId, '--location', $region, '--format=json')
    $job = Read-Cloud @('run', 'jobs', 'describe', $state.job, '--project', $projectId, '--region', $region, '--format=json')
    $guard = Read-Cloud @('scheduler', 'jobs', 'describe', 'solar-charge-deadline', '--project', $projectId, '--location', $region, '--format=json')
    Assert-DeadlineGuard -Guard $guard -JobResource $jobResource -ServiceAccount $state.service_account
    $envMap = @{}
    foreach ($item in $job.spec.template.spec.template.spec.containers[0].env) { if ($item.ContainsKey('value')) { $envMap[$item.name] = $item.value } }
    if ($queue.retryConfig.maxAttempts -ne 1 -or $queue.rateLimits.maxConcurrentDispatches -ne 1 -or
        $envMap['CHARGE_RESUME_QUEUE'] -ne $queueResource -or $envMap['CHARGE_RESUME_JOB_RESOURCE'] -ne $jobResource -or
        $envMap['CHARGE_RESUME_TASK_SERVICE_ACCOUNT'] -ne $state.service_account -or
        [double]$envMap['CHARGE_RESUME_FASTEST_PERCENT_PER_HOUR'] -ne $state.fastest_rate -or
        $envMap['CHARGE_RESUME_MARGIN_SECONDS'] -ne '300' -or $envMap['CHARGE_RESUME_DEADLINE_GUARD'] -ne 'configured' -or
        $guard.schedule -ne '45 6 * * *' -or $guard.timeZone -ne 'Asia/Tokyo' -or $guard.state -ne 'ENABLED' -or
        $guard.httpTarget.uri -ne "https://run.googleapis.com/v2/${jobResource}:run") { throw 'Resume queue/runtime/deadline read-back mismatch.' }
    Write-Output 'Resume queue and runtime configuration verified; task delivery and physical operation require separate acceptance.'
    exit 0
}
if ($state.status -ne 'prepared') { throw 'State is no longer prepared. Reconcile read-only; never repeat apply blindly.' }
if (@(git status --porcelain --untracked-files=all).Count -ne 0) { throw 'Clean committed source is required.' }
$preflight = Get-Content -LiteralPath $PreflightStatePath -Raw | ConvertFrom-Json
if ($preflight.repository_commit -ne $head -or $preflight.status -ne 'passed' -or
    @($preflight.checks | Where-Object status -ne 'success').Count -ne 0 -or @($preflight.checks).Count -lt 1) {
    throw 'Same-commit complete preflight is required.'
}
$current = Read-Cloud @('run', 'jobs', 'describe', $state.job, '--project', $projectId, '--region', $region, '--format=json')
if ($ExpectedControlImage -notmatch '@sha256:[0-9a-f]{64}$' -or
    $current.spec.template.spec.template.spec.containers[0].image -ne $ExpectedControlImage) { throw 'Expected immutable control image is not deployed.' }
function Write-CloudStep {
    param([string]$Name, [string[]]$CloudArguments)
    $state.status = 'running'; $state.steps[$Name] = 'running'; Save-State
    & $gcloud @CloudArguments *> $privateOutput
    if ($LASTEXITCODE -ne 0) { $state.status = 'failed'; Save-State; throw 'Provisioning step failed; reconcile private state before further mutation.' }
    $state.steps[$Name] = 'success'; Save-State
}
if ($state.enable_api) { Write-CloudStep 'enable_api' @('services', 'enable', 'cloudtasks.googleapis.com', '--project', $projectId, '--quiet') }
if ($state.create_queue) {
    Write-CloudStep 'create_queue' @('tasks', 'queues', 'create', $state.queue, '--project', $projectId, '--location', $region,
        '--max-attempts=1', '--max-concurrent-dispatches=1', '--max-dispatches-per-second=0.1', '--quiet')
} else {
    $queue = Read-Cloud @('tasks', 'queues', 'describe', $state.queue, '--project', $projectId, '--location', $region, '--format=json')
    if ($queue.retryConfig.maxAttempts -ne 1 -or $queue.rateLimits.maxConcurrentDispatches -ne 1) { throw 'Existing queue policy differs; no automatic update.' }
}
$member = 'serviceAccount:' + $state.service_account
Write-CloudStep 'enqueue_permission' @('tasks', 'queues', 'add-iam-policy-binding', $state.queue, '--location', $region, '--project', $projectId,
    '--member', $member, '--role=roles/cloudtasks.enqueuer', '--quiet')
Write-CloudStep 'invoke_permission' @('run', 'jobs', 'add-iam-policy-binding', $state.job, '--region', $region, '--project', $projectId,
    '--member', $member, '--role=roles/run.jobsExecutorWithOverrides', '--quiet')
Write-CloudStep 'act_as_permission' @('iam', 'service-accounts', 'add-iam-policy-binding', $state.service_account, '--project', $projectId,
    '--member', $member, '--role=roles/iam.serviceAccountUser', '--quiet')
if (-not $state.create_guard) { throw 'Existing deadline guard requires explicit reconciliation before activation.' }
$guardBody = Join-Path $directory 'deadline-body.private.json'
@{ overrides = @{ containerOverrides = @(@{ env = @(@{ name = 'CHARGE_RESUME_DEADLINE_REQUEST'; value = 'true' }) }) } } |
    ConvertTo-Json -Depth 10 -Compress | Set-Content -LiteralPath $guardBody -Encoding utf8NoBOM
Write-CloudStep 'deadline_guard' @('scheduler', 'jobs', 'create', 'http', 'solar-charge-deadline', '--project', $projectId, '--location', $region,
    '--schedule=45 6 * * *', '--time-zone=Asia/Tokyo', '--http-method=POST', '--uri', "https://run.googleapis.com/v2/${jobResource}:run",
    '--oauth-service-account-email', $state.service_account, '--oauth-token-scope=https://www.googleapis.com/auth/cloud-platform',
    '--headers=Content-Type=application/json', '--message-body-from-file', $guardBody, '--max-retry-attempts=0', '--quiet')
$guard = Read-Cloud @('scheduler', 'jobs', 'describe', 'solar-charge-deadline', '--project', $projectId, '--location', $region, '--format=json')
Assert-DeadlineGuard -Guard $guard -JobResource $jobResource -ServiceAccount $state.service_account
$rateText = $state.fastest_rate.ToString('R', [Globalization.CultureInfo]::InvariantCulture)
$envUpdate = "CHARGE_RESUME_QUEUE=$queueResource,CHARGE_RESUME_JOB_RESOURCE=$jobResource,CHARGE_RESUME_TASK_SERVICE_ACCOUNT=$($state.service_account),CHARGE_RESUME_FASTEST_PERCENT_PER_HOUR=$rateText,CHARGE_RESUME_MARGIN_SECONDS=300,CHARGE_RESUME_DEADLINE_GUARD=configured"
Write-CloudStep 'activate' @('run', 'jobs', 'update', $state.job, '--region', $region, '--project', $projectId, '--update-env-vars', $envUpdate, '--quiet')
$state.status = 'configured'; Save-State
Write-Output 'Configured resume handoff. Run verify and delivery/physical acceptance separately.'
