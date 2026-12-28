# Driveバックアップ用Job(solar-drive-backup)のimageを、稼働中の予測Jobと同じ検証済みimageへ合わせる。
# 予測だけの反映(-DeploymentScope forecast)が、検証に成功した後の最後の工程として -Apply で呼ぶ。
# その工程が見送り(deferred)になったときは、このスクリプトを直接実行する。
# 変更するのはimageだけ。command、args、memory、環境変数、secret参照、service account、Schedulerは変更しない。
# 既定と -ValidateOnly は読み取りだけ。変更するには -Apply を指定する。
param(
    [switch]$ValidateOnly,
    [switch]$Apply
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
[void](Resolve-ProductionRuntimeLayout)
if ($ValidateOnly -and $Apply) { throw 'Specify either -ValidateOnly or -Apply, not both.' }

$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'
$project = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$region = Get-RequiredProductionEnv 'GCP_REGION'
$sourceJob = 'solar-forecast-daily'
$targetJob = 'solar-drive-backup'

function Read-Cloud([string[]]$Arguments) {
    # 出力は識別子を含むので画面には出さない。
    $output = & $gcloud @Arguments '--project' $project '--region' $region '--format' 'json' 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Read-only cloud query failed: $($Arguments[0..2] -join ' ')" }
    return ($output -join "`n") | ConvertFrom-Json -AsHashtable
}

function Get-Container($Job) { return $Job.spec.template.spec.template.spec.containers[0] }

function Get-ComparableSpec($Job) {
    # imageと、gcloudが更新のたびに付け替えるnonceだけを除いて比較する。
    $copy = $Job.spec | ConvertTo-Json -Depth 100 | ConvertFrom-Json -AsHashtable
    $copy.template.spec.template.spec.containers[0].Remove('image')
    $metadata = $copy.template['metadata']
    if ($metadata -and $metadata['labels']) { $metadata.labels.Remove('client.knative.dev/nonce') }
    return $copy | ConvertTo-Json -Depth 100 -Compress
}

$source = Read-Cloud @('run', 'jobs', 'describe', $sourceJob)
$sourceContainer = Get-Container $source
$sourceImage = [string]$sourceContainer.image
$revision = @($sourceContainer.env | Where-Object { $_.name -eq 'PLAN_SOURCE_REVISION' })
$digest = @($sourceContainer.env | Where-Object { $_.name -eq 'PLAN_IMAGE_DIGEST' })
# 予測の反映が実サーバー検証の後で記録した値と、実際のimageが一致する場合だけ使う。
if ($revision.Count -ne 1 -or $revision[0].value -notmatch '^[a-f0-9]{40}$' -or
    $digest.Count -ne 1 -or $digest[0].value -notmatch '^sha256:[a-f0-9]{64}$' -or
    -not $sourceImage.EndsWith("-planner@$($digest[0].value)")) {
    throw 'The forecast job does not reference a verified immutable planner image.'
}
$shortCommit = $revision[0].value.Substring(0, 7)
$shortDigest = $digest[0].value.Substring($digest[0].value.Length - 10)

$before = Read-Cloud @('run', 'jobs', 'describe', $targetJob)
if ([string](Get-Container $before).image -eq $sourceImage) {
    Write-Host "Drive backup image already matches the forecast job (commit $shortCommit, digest ...$shortDigest). No production resource was changed."
    return
}
Write-Host "PLAN update job $targetJob image -> forecast job image (commit $shortCommit, digest ...$shortDigest)"
if (-not $Apply) {
    Write-Host 'Drive backup image plan completed. No production resource was changed. Rerun with -Apply to change it.'
    return
}

# 実行中のバックアップの途中でimageを替えない。終われば再実行できる(残る状態はない)。
$executions = @(Read-Cloud @('run', 'jobs', 'executions', 'list', '--job', $targetJob, '--limit', '5', '--sort-by', '~createTime'))
foreach ($execution in $executions) {
    if (-not $execution) { continue }
    $status = $execution['status']
    if (-not $status -or -not $status['completionTime']) {
        throw 'The Drive backup job has a running or unfinished execution. Rerun after it ends.'
    }
}

$stateDirectory = Join-Path $repoRoot 'artifacts/deployment_state'
New-Item -ItemType Directory -Force -Path $stateDirectory | Out-Null
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
$output = & $gcloud run jobs update $targetJob --project $project --region $region --image $sourceImage --quiet 2>&1
if ($LASTEXITCODE -ne 0) {
    $output | Out-String | Set-Content -LiteralPath (Join-Path $stateDirectory "drive-backup-image-$stamp-error.private.txt") -Encoding utf8
    throw 'Drive backup image update failed. Run -ValidateOnly to see the current state before deciding the next step.'
}

$after = Read-Cloud @('run', 'jobs', 'describe', $targetJob)
$imageMatches = [string](Get-Container $after).image -eq $sourceImage
$specUnchanged = (Get-ComparableSpec $before) -eq (Get-ComparableSpec $after)
[ordered]@{
    status = if ($imageMatches -and $specUnchanged) { 'success' } else { 'failed' }
    job = $targetJob
    source_commit = $revision[0].value
    image_digest = $digest[0].value
    image_matches_forecast_job = $imageMatches
    other_settings_unchanged = $specUnchanged
    applied_at_utc = $stamp
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $stateDirectory "drive-backup-image-$stamp.json") -Encoding utf8
if (-not $imageMatches) { throw 'Drive backup image could not be verified after the change.' }
if (-not $specUnchanged) { throw 'A Drive backup setting other than the image changed. Compare with scripts/check_job_manifest_from_env.ps1.' }
Write-Host "Drive backup image applied and read back (commit $shortCommit, digest ...$shortDigest). Other settings unchanged."
