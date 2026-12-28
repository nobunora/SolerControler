param(
    [switch]$ValidateOnly
)

# Cloud Run ジョブと Cloud Scheduler の失敗、Driveバックアップの作り直しをメールで知らせる設定を作る。
# 通知だけを行う。ジョブや予定の停止・再実行・条件判定は一切しない。
# 再実行しても同じ名前の設定を更新するだけで、増えない。
# 実績取込みだけは、01:30の予測ジョブでも取り直せなかった場合に限って知らせる。

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot

. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv

$projectId = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$recipient = Get-RequiredProductionEnv 'ALERT_NOTIFICATION_EMAIL'
if ($recipient -notmatch '^[^@\s]+@[^@\s]+\.[^@\s]+$') {
    throw 'ALERT_NOTIFICATION_EMAIL in .env is not an email address.'
}
$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'

$jobNames = @(
    'solar-forecast-daily', 'solar-battery-23', 'solar-battery-03', 'solar-battery-07',
    'solar-drive-backup'
)
$schedulerNames = @(
    'solar-forecast-daily-0230', 'solar-battery-run-23', 'solar-battery-run-03', 'solar-battery-run-07',
    'solar-charge-deadline', 'solar-drive-backup-daily'
)
$channelName = 'solar-controller-failure-email'
# 同じポリシーの通知は5分に1通まで。長くすると、別ジョブの直後の失敗が届かなくなる。
$notificationPeriod = '300s'
# 次の夜の失敗が新しい通知になるよう、インシデントは最短の30分で閉じる。
$autoClose = '1800s'

# 実績取込みの「未回復」の判定。Cloud Run標準の実行数の指標を使うので、ログ指標もアプリの変更も要らない。
# 回復とみなすのは、毎日01:30の予測ジョブ(直近4日のCSVを取り直して保存する)の成功だけ。
# 取込みジョブは「実績がまだない」場合も正常終了するので、その成功は取り直せた証拠にならない。
# 01:30より前の失敗は当日の02:00 JST(17:00 UTC)に、それより後の失敗は翌日の02:00に判定する。
$executionCount = 'run_googleapis_com:job_completed_execution_count{monitored_resource="cloud_run_job",'
$importFailed = 'sum(increase(' + $executionCount + 'job_name="solar-actual-import",result="failed"}[5m])) > 0'
$recovered = 'sum(increase(' + $executionCount +
    'job_name="solar-forecast-daily",result="succeeded"}[5m])) > 0'
# PromQLの通知条件が遡れるのは25時間まで(1490分 + 内側の5分)。
$lastFailure = "max_over_time(timestamp($importFailed)[1490m:5m])"
$lastRecovery = "max_over_time(timestamp($recovered)[1490m:5m])"
$judgedUntil = 'floor((vector(time()) - 61200) / 86400) * 86400 + 59400'
$importUnrecoveredQuery = "($lastFailure <= $judgedUntil) unless ($lastRecovery >= $lastFailure)"

$jobList = ($jobNames | ForEach-Object { '"' + $_ + '"' }) -join ' OR '
$schedulerList = ($schedulerNames | ForEach-Object { '"' + $_ + '"' }) -join ' OR '
$alerts = @(
    [ordered]@{
        name = 'solar-controller-job-execution-failed'
        # 実行が失敗で終わると、監査ログ(system_event)に ERROR が1件残る。
        filter = 'resource.type="cloud_run_job" AND logName:"cloudaudit.googleapis.com%2Fsystem_event" ' +
            'AND protoPayload.methodName="/Jobs.RunJob" AND severity>=ERROR ' +
            "AND resource.labels.job_name=($jobList)"
        labels = @{ job = 'EXTRACT(resource.labels.job_name)' }
        text = 'Cloud Run ジョブの実行が失敗しました。対処は docs/current/ops/TROUBLE_RESPONSE_JA.md の8章を参照してください。'
    },
    [ordered]@{
        name = 'solar-controller-scheduler-attempt-failed'
        # 権限エラーなどでジョブを起動できないと、実行が作られず、予定側のログだけが残る。
        filter = 'resource.type="cloud_scheduler_job" AND severity>=ERROR ' +
            'AND jsonPayload."@type"="type.googleapis.com/google.cloud.scheduler.logging.AttemptFinished" ' +
            "AND resource.labels.job_id=($schedulerList)"
        labels = @{ scheduler = 'EXTRACT(resource.labels.job_id)' }
        text = 'Cloud Scheduler がジョブを起動できませんでした。権限は scripts/check_scheduler_job_access_from_env.ps1 で確認してください。'
    },
    [ordered]@{
        name = 'solar-controller-drive-backup-rebuilt'
        # 累積ファイルが壊れていて作り直した場合、ジョブは成功で終わる(app/backup/drive.py の _log_event)。
        # 標準出力の1行JSONは jsonPayload に入り、severity だけはログ自体の重要度へ移る。手動実行の一時ジョブも対象にする。
        filter = 'resource.type="cloud_run_job" AND resource.labels.job_name=~"^solar-drive-backup" ' +
            'AND severity>=ERROR AND jsonPayload.event="drive_backup_archive_corrupt"'
        labels = @{ job = 'EXTRACT(resource.labels.job_name)' }
        text = 'Driveバックアップの累積ファイルが壊れていたため、今回の1世代だけで作り直しました。バックアップは成功しています。過去の世代が必要なら30日以内に取り出してください。手順は docs/current/ops/TROUBLE_RESPONSE_JA.md の8章を参照してください。'
    },
    [ordered]@{
        name = 'solar-controller-actual-import-unrecovered'
        query = $importUnrecoveredQuery
        text = '実績取込みが失敗し、01:30の予測ジョブでも取り直せていません。対処は docs/current/ops/TROUBLE_RESPONSE_JA.md の8章を参照してください。'
    }
)
$evaluationInterval = '300s'

function Read-CloudJson([string[]]$CloudArguments) {
    $output = & $gcloud @CloudArguments '--project' $projectId '--format' 'json' 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "Read-only cloud query failed: $($CloudArguments[0..2] -join ' ')"
    }
    return @(($output -join "`n") | ConvertFrom-Json -AsHashtable)
}

function Read-AlertPolicies {
    # gcloud の出力では日本語の説明文が「?」になり、作成後の照合が必ず失敗する。照合に使う読み取りはRESTで行う。
    $items = @()
    $pageToken = $null
    do {
        $uri = "https://monitoring.googleapis.com/v3/projects/$projectId/alertPolicies?pageSize=100"
        if ($pageToken) { $uri += "&pageToken=$([uri]::EscapeDataString($pageToken))" }
        try {
            $page = (Invoke-WebRequest -Headers $headers -Uri $uri).Content | ConvertFrom-Json -AsHashtable
        } catch {
            throw 'Read-only cloud query failed: monitoring policies list'
        }
        if ($page -and $page.ContainsKey('alertPolicies')) { $items += @($page['alertPolicies']) }
        $pageToken = if ($page -and $page.ContainsKey('nextPageToken')) { $page['nextPageToken'] } else { $null }
    } while ($pageToken)
    return $items
}

function Invoke-CloudChange([string]$Step, [string[]]$CloudArguments) {
    # gcloud の出力はリソース識別子を含むため、画面に出さず Git 対象外の場所へ残す。
    $output = & $gcloud @CloudArguments '--project' $projectId '--quiet' 2>&1
    if ($LASTEXITCODE -ne 0) {
        $directory = Join-Path $repoRoot 'artifacts/deployment_state'
        New-Item -ItemType Directory -Force -Path $directory | Out-Null
        $output | Out-String | Set-Content -LiteralPath (Join-Path $directory 'failure-alerts-error.private.txt') -Encoding utf8
        throw "Failure alert setup failed at step '$Step'. See artifacts/deployment_state/failure-alerts-error.private.txt."
    }
}

function Find-ByDisplayName($Items, [string]$DisplayName) {
    $found = @($Items | Where-Object { $_ -and $_['displayName'] -eq $DisplayName })
    if ($found.Count -gt 1) {
        throw "More than one monitoring resource is named $DisplayName; remove the duplicate before continuing."
    }
    if ($found.Count -eq 1) { return $found[0] }
    return $null
}

function New-AlertPolicy($Alert, [string]$ChannelResource) {
    if ($Alert.Contains('query')) {
        $condition = @{
            displayName = $Alert.name
            conditionPrometheusQueryLanguage = @{
                query = $Alert.query; duration = '0s'; evaluationInterval = $evaluationInterval
            }
        }
        # 回復して閉じたときのメールは送らない。
        $strategy = @{ notificationPrompts = @('OPENED'); autoClose = $autoClose }
    } else {
        $condition = @{
            displayName = $Alert.name
            conditionMatchedLog = @{ filter = $Alert.filter; labelExtractors = $Alert.labels }
        }
        # 通知の間隔制限は、ログ型のポリシーだけで指定できる。
        $strategy = @{ notificationRateLimit = @{ period = $notificationPeriod }; autoClose = $autoClose }
    }
    return [ordered]@{
        displayName = $Alert.name
        combiner = 'OR'
        enabled = $true
        documentation = @{ content = $Alert.text; mimeType = 'text/markdown' }
        conditions = @($condition)
        alertStrategy = $strategy
        notificationChannels = @($ChannelResource)
    }
}

function Test-AlertPolicyCurrent($Current, $Desired) {
    $condition = @($Current['conditions'])[0]
    $wanted = $Desired.conditions[0]
    $strategy = $Current['alertStrategy']
    if ($wanted.ContainsKey('conditionMatchedLog')) {
        if (-not $condition.ContainsKey('conditionMatchedLog')) { return $false }
        $log = $condition['conditionMatchedLog']
        $want = $wanted.conditionMatchedLog
        $extractors = $log['labelExtractors']
        foreach ($key in $want.labelExtractors.Keys) {
            if (-not $extractors -or $extractors[$key] -ne $want.labelExtractors[$key]) { return $false }
        }
        if ($log['filter'] -ne $want.filter -or
            $strategy['notificationRateLimit']['period'] -ne $notificationPeriod) { return $false }
    } else {
        if (-not $condition.ContainsKey('conditionPrometheusQueryLanguage')) { return $false }
        $promql = $condition['conditionPrometheusQueryLanguage']
        $want = $wanted.conditionPrometheusQueryLanguage
        if ($promql['query'] -ne $want.query -or
            $promql['evaluationInterval'] -ne $want.evaluationInterval -or
            (@($strategy['notificationPrompts']) -join ',') -ne 'OPENED') { return $false }
    }
    return $Current['enabled'] -ne $false -and
        $strategy['autoClose'] -eq $autoClose -and
        $Current['documentation']['content'] -eq $Desired.documentation.content -and
        (@($Current['notificationChannels']) -join ',') -eq (@($Desired.notificationChannels) -join ',')
}

# --- 読み取り専用の確認 ---
$enabledApis = & $gcloud services list --enabled --project $projectId --format 'value(config.name)' 2>$null
if ($LASTEXITCODE -ne 0) { throw 'Could not list enabled APIs.' }
foreach ($api in @('monitoring.googleapis.com', 'logging.googleapis.com')) {
    if (@($enabledApis) -notcontains $api) { throw "Required API is not enabled: $api" }
    Write-Host "API enabled: $api"
}

$accessToken = (& $gcloud auth print-access-token 2>$null | Select-Object -First 1)
if ($LASTEXITCODE -ne 0 -or -not $accessToken) { throw 'Could not obtain an access token for read-only checks.' }
$headers = @{ Authorization = "Bearer $accessToken" }
$permissions = @(
    'monitoring.notificationChannels.create', 'monitoring.notificationChannels.update',
    'monitoring.alertPolicies.create', 'monitoring.alertPolicies.update',
    'logging.notificationRules.create'
)
try {
    $granted = Invoke-RestMethod -Method Post -Headers $headers -ContentType 'application/json' `
        -Uri "https://cloudresourcemanager.googleapis.com/v1/projects/${projectId}:testIamPermissions" `
        -Body (@{ permissions = $permissions } | ConvertTo-Json)
} catch {
    $granted = $null
    Write-Host 'Permission check: unavailable (could not be verified).'
}
if ($granted) {
    $held = if ($granted.PSObject.Properties['permissions']) { @($granted.permissions) } else { @() }
    $missing = @($permissions | Where-Object { $held -notcontains $_ })
    if ($missing.Count) { throw "Missing permissions: $($missing -join ', ')" }
    Write-Host 'Permission check: passed.'
}

# 条件式の文法と、過去30日に該当した件数を確かめる(ログの読み取りのみ)。
$since = [DateTime]::UtcNow.AddDays(-30).ToString('yyyy-MM-ddTHH:mm:ssZ')
foreach ($alert in $alerts) {
    if ($alert.Contains('query')) {
        # 通知条件を作る前に、同じ式を読み取り専用の照会で確かめる。
        try {
            $response = Invoke-RestMethod -Method Post -Headers $headers -ContentType 'application/x-www-form-urlencoded' `
                -Uri "https://monitoring.googleapis.com/v1/projects/$projectId/location/global/prometheus/api/v1/query" `
                -Body @{ query = $alert.query }
        } catch {
            throw "Alert query could not be evaluated: $($alert.name)"
        }
        if ($response.status -ne 'success') { throw "Alert query could not be evaluated: $($alert.name)" }
        Write-Host "Query check: $($alert.name) returned $(@($response.data.result).Count) series now (0 means no alert)."
        continue
    }
    $request = @{
        resourceNames = @("projects/$projectId")
        filter = "$($alert.filter) AND timestamp>=`"$since`""
        pageSize = 1000
    }
    $count = 0
    $pages = 0
    # 1ページ目は空でも続きがあり得るので、上限を決めて読み進める。
    do {
        try {
            $response = Invoke-RestMethod -Method Post -Headers $headers -ContentType 'application/json' `
                -Uri 'https://logging.googleapis.com/v2/entries:list' -Body ($request | ConvertTo-Json)
        } catch {
            throw "Alert filter could not be evaluated: $($alert.name)"
        }
        if ($response.PSObject.Properties['entries']) { $count += @($response.entries).Count }
        $request.pageToken = if ($response.PSObject.Properties['nextPageToken']) { $response.nextPageToken } else { $null }
        $pages++
    } while ($request.pageToken -and $pages -lt 20)
    $partial = if ($request.pageToken) { ' or more' } else { '' }
    Write-Host "Filter check: $($alert.name) matched $count$partial entries in the last 30 days."
}

# --- 通知先 ---
$channel = Find-ByDisplayName (Read-CloudJson @('beta', 'monitoring', 'channels', 'list')) $channelName
$channelAction = if (-not $channel) {
    'create'
} elseif ($channel['type'] -ne 'email') {
    throw "Existing channel $channelName is not an email channel."
} elseif ($channel['labels']['email_address'] -ne $recipient -or $channel['enabled'] -eq $false) {
    'update'
} else {
    'keep'
}
Write-Host "Notification channel ${channelName}: $channelAction"

$policies = Read-AlertPolicies
if ($ValidateOnly) {
    foreach ($alert in $alerts) {
        $current = Find-ByDisplayName $policies $alert.name
        $action = if (-not $current) { 'create' } else { 'update if different' }
        $limit = if ($alert.Contains('query')) { 'one mail per incident, none on recovery' } else { "at most one mail per $notificationPeriod" }
        Write-Host "Alert policy $($alert.name): $action ($limit)"
    }
    Write-Host 'Failure alert validation passed. No mutation was performed.'
    return
}

# --- ここから変更 ---
$work = Join-Path ([IO.Path]::GetTempPath()) ("solar-alerts-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
try {
    if ($channelAction -ne 'keep') {
        $channelFile = Join-Path $work 'channel.json'
        @{ type = 'email'; displayName = $channelName; enabled = $true; labels = @{ email_address = $recipient } } |
            ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $channelFile -Encoding utf8NoBOM
        if ($channelAction -eq 'create') {
            Invoke-CloudChange 'create_channel' @('beta', 'monitoring', 'channels', 'create', "--channel-content-from-file=$channelFile")
        } else {
            Invoke-CloudChange 'update_channel' @('beta', 'monitoring', 'channels', 'update', $channel['name'], "--channel-content-from-file=$channelFile")
        }
        $channel = Find-ByDisplayName (Read-CloudJson @('beta', 'monitoring', 'channels', 'list')) $channelName
        if (-not $channel -or $channel['labels']['email_address'] -ne $recipient) {
            throw 'Notification channel could not be verified after the change.'
        }
    }

    foreach ($alert in $alerts) {
        $desired = New-AlertPolicy $alert $channel['name']
        $current = Find-ByDisplayName $policies $alert.name
        if ($current -and (Test-AlertPolicyCurrent $current $desired)) {
            Write-Host "Alert policy $($alert.name): unchanged"
            continue
        }
        $policyFile = Join-Path $work "$($alert.name).json"
        $desired | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $policyFile -Encoding utf8NoBOM
        if ($current) {
            Invoke-CloudChange "update_$($alert.name)" @('monitoring', 'policies', 'update', $current['name'], "--policy-from-file=$policyFile")
        } else {
            Invoke-CloudChange "create_$($alert.name)" @('monitoring', 'policies', 'create', "--policy-from-file=$policyFile")
        }
        $verified = Find-ByDisplayName (Read-AlertPolicies) $alert.name
        if (-not $verified -or -not (Test-AlertPolicyCurrent $verified $desired)) {
            throw "Alert policy could not be verified after the change: $($alert.name)"
        }
        Write-Host "Alert policy $($alert.name): applied and verified"
    }
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force
}

Write-Host 'Failure alert setup passed.'
