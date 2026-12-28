# 分離構成のJob/Scheduler定義一覧(separated_job_manifest.json)の読込みと、本番との差分計算。
# 読み取り比較(check_job_manifest_from_env.ps1)と反映(apply_job_manifest_from_env.ps1)が同じ判定を使う。
# このファイルはクラウドを変更しない。

function Read-JobManifest([string]$Path) {
    $manifest = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
    if ($manifest.schema_version -ne 2 -or $manifest.layout -ne 'separated') {
        throw 'Job manifest must be schema_version 2 for the separated layout.'
    }
    # 廃止した環境変数は1件ずつ名前で書く。使用中・管理対象の値を誤って消さないように、重複は読込みの時点で拒否する。
    foreach ($key in @(Get-TableValue $manifest 'retired_environment' @())) {
        if ($key -cnotmatch '^[A-Z][A-Z0-9_]*$') { throw "retired_environment must list exact environment names: $key" }
        $owned = $manifest.common_environment.Contains($key) -or $manifest.secret_environment.Contains($key) -or
            $key -in @($manifest.release_managed_environment)
        foreach ($job in $manifest.jobs) {
            $owned = $owned -or (Get-TableValue $job 'environment' @{}).Contains($key) -or
                (Get-TableValue $job 'secret_environment' @{}).Contains($key) -or
                @(Get-TableValue $job 'externally_managed_environment' @() | Where-Object { $key -clike $_ }).Count
        }
        if ($owned) { throw "retired_environment must not list an environment variable that is still managed: $key" }
    }
    return $manifest
}

function Get-TableValue($Table, [string]$Key, $Default = $null) {
    if ($null -ne $Table -and $Table.Contains($Key)) { return $Table[$Key] }
    return $Default
}

function Read-JobSnapshot([string]$Gcloud, [string]$Project, [string]$Region, [string]$SchedulerRegion) {
    function Read-CloudList([string[]]$Arguments) {
        $output = (& $Gcloud @Arguments --project $Project --format json) -join "`n"
        # gcloudの出力には識別子が含まれ得るので、失敗時も本文は表示しない。
        if ($LASTEXITCODE -ne 0) { throw "Read-only cloud query failed: $($Arguments[0..2] -join ' ')" }
        return @($output | ConvertFrom-Json -AsHashtable)
    }
    $snapshot = @{ jobs = @(Read-CloudList @('run', 'jobs', 'list', '--region', $Region)) }
    $snapshot.schedulers = @(Read-CloudList @('scheduler', 'jobs', 'list', '--location', $SchedulerRegion))
    if ($Region -ne $SchedulerRegion) {
        $snapshot.schedulers += @(Read-CloudList @('scheduler', 'jobs', 'list', '--location', $Region))
    }
    return $snapshot
}

# 一時的に差し替えられた値にはバケット名などが入り得るため、安全な形だけ表示する。
function Format-Shown([string]$Value) {
    if ($Value -match '^[A-Za-z0-9_./* \-]*$' -and $Value.Length -le 80) { return $Value }
    return '<hidden>'
}

# 環境変数の本番側の値は、数値・時刻・真偽値だけを表示する。プロジェクト名なども英数字なので、上の判定では隠せない。
function Format-ShownEnvironment([string]$Value) {
    if ($Value -match '^(-?[0-9][0-9.:]{0,9}|true|false|)$') { return $Value }
    return '<hidden>'
}

# ${NAME} は.envの値に置き換える。追跡する一覧には識別子を書かない。.envにない場合は$nullを返す。
function Expand-ManifestValue([string]$Value) {
    foreach ($match in [regex]::Matches($Value, '\$\{([A-Z0-9_]+)\}')) {
        $resolved = [Environment]::GetEnvironmentVariable($match.Groups[1].Value, 'Process')
        if ([string]::IsNullOrWhiteSpace($resolved)) { return $null }
        $Value = $Value.Replace($match.Value, $resolved.Trim())
    }
    return $Value
}

function Get-ExpectedEnvironment($Manifest, $Job) {
    $result = [ordered]@{}
    foreach ($key in $Manifest.common_environment.Keys) { $result[$key] = $Manifest.common_environment[$key] }
    $own = Get-TableValue $Job 'environment' @{}
    foreach ($key in $own.Keys) { $result[$key] = $own[$key] }
    return $result
}

function Get-ExpectedSecretEnvironment($Manifest, $Job) {
    $result = [ordered]@{}
    foreach ($table in @($Manifest.secret_environment, (Get-TableValue $Job 'secret_environment' @{}))) {
        foreach ($key in $table.Keys) { $result[$key] = '${' + $table[$key] + '}' }
    }
    return $result
}

# 差分1件ごとに Kind/Name/Field/Line を返す。Lineはそのまま表示・記録できる(識別子を含まない)。
function Get-JobManifestDifferences($Manifest, $Snapshot) {
    $differences = [Collections.Generic.List[object]]::new()
    function Add-Difference([string]$Kind, [string]$Name, [string]$Field, [string]$Line) {
        $differences.Add([pscustomobject]@{ Kind = $Kind; Name = $Name; Field = $Field; Line = "$Kind $(Format-Shown $Name) $Line" })
    }
    function Compare-Field([string]$Kind, [string]$Name, [string]$Field, $Expected, $Actual) {
        if ([string]$Expected -cne [string]$Actual) {
            Add-Difference $Kind $Name $Field "$Field expected=$(Format-Shown ([string]$Expected)) actual=$(Format-Shown ([string]$Actual))"
        }
    }

    $jobs = @{}
    foreach ($job in $Snapshot.jobs) { $jobs[[string]$job.metadata.name] = $job }
    foreach ($expected in $Manifest.jobs) {
        $name = $expected.name
        if (-not $jobs.ContainsKey($name)) { Add-Difference 'job' $name 'missing' 'missing in production'; continue }
        $execution = $jobs[$name].spec.template.spec
        $task = $execution.template.spec
        $container = $task.containers[0]
        $image = ((([string]$container.image) -split '/')[-1] -split '[@:]')[0]
        $role = if ($image -match '-(planner|control)$') { $Matches[1] } else { 'other' }
        $limits = Get-TableValue (Get-TableValue $container 'resources') 'limits'
        Compare-Field 'job' $name 'image_role' $expected.image_role $role
        Compare-Field 'job' $name 'command' ($expected.command -join ' ') (@(Get-TableValue $container 'command' @()) -join ' ')
        Compare-Field 'job' $name 'args' ($expected.args -join ' ') (@(Get-TableValue $container 'args' @()) -join ' ')
        Compare-Field 'job' $name 'memory' $expected.memory (Get-TableValue $limits 'memory')
        Compare-Field 'job' $name 'cpu' $expected.cpu (Get-TableValue $limits 'cpu')
        Compare-Field 'job' $name 'task_timeout_seconds' $expected.task_timeout_seconds (Get-TableValue $task 'timeoutSeconds')
        Compare-Field 'job' $name 'max_retries' $expected.max_retries (Get-TableValue $task 'maxRetries' 0)
        Compare-Field 'job' $name 'task_count' $expected.task_count (Get-TableValue $execution 'taskCount' 1)

        $actualEnvironment = @{}
        $actualSecrets = @{}
        foreach ($entry in @(Get-TableValue $container 'env' @())) {
            if ($entry.Contains('valueFrom')) { $actualSecrets[$entry.name] = $entry.valueFrom.secretKeyRef }
            else { $actualEnvironment[$entry.name] = [string](Get-TableValue $entry 'value' '') }
        }
        $environment = Get-ExpectedEnvironment $Manifest $expected
        foreach ($key in $environment.Keys) {
            $template = [string]$environment[$key]
            $value = Expand-ManifestValue $template
            $shown = if ($template.Contains('${')) { '<from .env>' } else { Format-Shown $template }
            if (-not $actualEnvironment.ContainsKey($key)) {
                Add-Difference 'job' $name "env:$key" "env:$key expected=$shown actual=<missing>"
            } elseif ($null -ne $value -and $value -cne $actualEnvironment[$key]) {
                Add-Difference 'job' $name "env:$key" "env:$key expected=$shown actual=$(Format-ShownEnvironment $actualEnvironment[$key])"
            }
        }
        $secrets = Get-ExpectedSecretEnvironment $Manifest $expected
        foreach ($key in $secrets.Keys) {
            $secretName = Expand-ManifestValue $secrets[$key]
            $matched = $actualSecrets.ContainsKey($key) -and $actualSecrets[$key].key -eq 'latest' -and
                ($null -eq $secretName -or $actualSecrets[$key].name -ceq $secretName)
            if (-not $matched) {
                Add-Difference 'job' $name "secret:$key" "secret:$key expected=<from .env> actual=$(if ($actualSecrets.ContainsKey($key)) { '<other>' } else { '<missing>' })"
            }
        }
        $allowed = @($Manifest.release_managed_environment) + @(Get-TableValue $expected 'externally_managed_environment' @())
        $retired = @(Get-TableValue $Manifest 'retired_environment' @())
        foreach ($key in @($actualEnvironment.Keys) + @($actualSecrets.Keys) | Sort-Object) {
            if ($environment.Contains($key) -or $secrets.Contains($key)) { continue }
            if (@($allowed | Where-Object { $key -clike $_ }).Count) { continue }
            # 消してよいと明記した通常の環境変数だけを削除の対象にする。同じ名前でもsecret参照は対象にしない。
            if ($key -cin $retired -and $actualEnvironment.ContainsKey($key)) {
                Add-Difference 'job' $name "retired_env:$key" "env:$key expected=<removed> actual=<present>"
                continue
            }
            Add-Difference 'job' $name "unmanaged_env:$key" "env:$(Format-Shown $key) exists in production but not in the manifest"
        }
    }

    $schedulers = @{}
    foreach ($scheduler in $Snapshot.schedulers) { $schedulers[([string]$scheduler.name -split '/')[-1]] = $scheduler }
    foreach ($expected in $Manifest.schedulers) {
        $name = $expected.name
        if (-not $schedulers.ContainsKey($name)) { Add-Difference 'scheduler' $name 'missing' 'missing in production'; continue }
        $actual = $schedulers[$name]
        $target = Get-TableValue $actual 'httpTarget'
        $targetJob = if ([string](Get-TableValue $target 'uri') -match '/jobs/([^/:]+):run$') { $Matches[1] } else { 'other' }
        $retry = Get-TableValue $actual 'retryConfig'
        Compare-Field 'scheduler' $name 'schedule' $expected.schedule (Get-TableValue $actual 'schedule')
        Compare-Field 'scheduler' $name 'time_zone' $expected.time_zone (Get-TableValue $actual 'timeZone')
        Compare-Field 'scheduler' $name 'state' $expected.state (Get-TableValue $actual 'state')
        Compare-Field 'scheduler' $name 'target_job' $expected.target_job $targetJob
        Compare-Field 'scheduler' $name 'http_method' $expected.http_method (Get-TableValue $target 'httpMethod')
        Compare-Field 'scheduler' $name 'has_body' $expected.has_body ([bool](Get-TableValue $target 'body'))
        Compare-Field 'scheduler' $name 'attempt_deadline' $expected.attempt_deadline (Get-TableValue $actual 'attemptDeadline')
        Compare-Field 'scheduler' $name 'retry_count' $expected.retry.retry_count (Get-TableValue $retry 'retryCount' 0)
        Compare-Field 'scheduler' $name 'max_retry_duration' $expected.retry.max_retry_duration (Get-TableValue $retry 'maxRetryDuration' '0s')
        Compare-Field 'scheduler' $name 'min_backoff' $expected.retry.min_backoff (Get-TableValue $retry 'minBackoffDuration')
        Compare-Field 'scheduler' $name 'max_backoff' $expected.retry.max_backoff (Get-TableValue $retry 'maxBackoffDuration')
        Compare-Field 'scheduler' $name 'max_doublings' $expected.retry.max_doublings (Get-TableValue $retry 'maxDoublings')
    }

    foreach ($extra in $jobs.Keys | Where-Object { $_ -notin @($Manifest.jobs.name) } | Sort-Object) {
        Add-Difference 'job' $extra 'unmanaged' 'exists in production but not in the manifest'
    }
    foreach ($extra in $schedulers.Keys | Where-Object { $_ -notin @($Manifest.schedulers.name) } | Sort-Object) {
        Add-Difference 'scheduler' $extra 'unmanaged' 'exists in production but not in the manifest'
    }
    return , $differences.ToArray()
}

# 夜間の時刻所有権(night_soc_time_contract.py)と比べるための、JSTの0時からの分。
function Get-JstMinutes {
    $jst = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, [TimeZoneInfo]::FindSystemTimeZoneById('Tokyo Standard Time'))
    return $jst.Hour * 60 + $jst.Minute
}
