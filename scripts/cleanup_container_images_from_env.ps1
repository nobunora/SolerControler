# 使っていない古いimageを消す。残すのは、使用中のimageと、種類ごとの最新1版だけ(2026-12-28 利用者指示)。
# 使用中とは、全Job・全serviceの現在の設定と、画面へ配信中のrevisionが参照するもの。
# 日数だけで消す自動設定は使わない。配備に失敗したまま日が過ぎると、使用中の版が「古い版」として消えるため。
# 既定と -ValidateOnly は読み取りだけ。消すには -Apply を指定する。配備の成功後は正規の入口が -Apply で呼ぶ。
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
$repositories = @(
    (Get-RequiredProductionEnv 'GCP_RUNNER_REPOSITORY'), (Get-RequiredProductionEnv 'GCP_DASHBOARD_REPOSITORY')
) | Select-Object -Unique

function Read-Cloud([string[]]$Arguments) {
    # 出力は識別子を含むので画面には出さない。1つでも読めなければ、何も消さずに終わる。
    $output = & $gcloud @Arguments '--project' $project '--format' 'json' 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Read-only cloud query failed: $($Arguments[0..2] -join ' ')" }
    return ($output -join "`n") | ConvertFrom-Json -AsHashtable
}

function Read-ImagesInUse {
    $images = @()
    $jobs = @(Read-Cloud @('run', 'jobs', 'list', '--region', $region) | Where-Object { $_ })
    $services = @(Read-Cloud @('run', 'services', 'list', '--region', $region) | Where-Object { $_ })
    if (-not $jobs.Count -or -not $services.Count) { throw 'Jobs or services could not be listed; no image was deleted.' }
    foreach ($job in $jobs) { $images += @($job.spec.template.spec.template.spec.containers | ForEach-Object { [string]$_['image'] }) }
    foreach ($service in $services) {
        $images += @($service.spec.template.spec.containers | ForEach-Object { [string]$_['image'] })
        foreach ($target in @($service.status['traffic'] | Where-Object { $_ })) {
            $revision = Read-Cloud @('run', 'revisions', 'describe', $target['revisionName'], '--region', $region)
            $images += @($revision.spec.containers | ForEach-Object { [string]$_['image'] })
        }
    }
    $images = @($images | Select-Object -Unique)
    # digestで特定できない参照が1つでもあれば、どの版が使用中か断定できない。
    if (@($images | Where-Object { $_ -notmatch '@sha256:[0-9a-f]{64}$' }).Count) {
        throw 'An image in use is not referenced by digest; no image was deleted.'
    }
    return $images
}

$inUse = @(Read-ImagesInUse)
$delete = @()
foreach ($repository in $repositories) {
    $versions = @(Read-Cloud @('artifacts', 'docker', 'images', 'list', "$region-docker.pkg.dev/$project/$repository", '--include-tags') | Where-Object { $_ })
    foreach ($group in $versions | Group-Object { $_['package'] }) {
        $ordered = @($group.Group | Sort-Object { ([DateTime]$_['createTime']).ToUniversalTime() } -Descending)
        $newest = [string]$ordered[0]['version']
        $removable = @($ordered | Where-Object { $_['version'] -ne $newest -and $inUse -notcontains "$($_['package'])@$($_['version'])" })
        $delete += @($removable | ForEach-Object { "$($_['package'])@$($_['version'])" })
        Write-Host "$(($group.Name -split '/')[-1]): total $($ordered.Count), keep $($ordered.Count - $removable.Count), delete $($removable.Count)"
    }
}
if (-not $Apply) {
    Write-Host "Image cleanup plan completed: $($delete.Count) images. No production resource was changed."
    return
}

# 一覧を作った後に配備が進んでいないかを、消す直前にもう一度確かめる。
$inUseNow = @(Read-ImagesInUse)
if (@($delete | Where-Object { $inUseNow -contains $_ }).Count) { throw 'Images in use changed while planning; no image was deleted. Rerun this script.' }
foreach ($image in $delete) {
    & $gcloud artifacts docker images delete $image --delete-tags --project $project --quiet 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'An old image could not be deleted. Images in use are unaffected; rerun this script.' }
}
Write-Host "Image cleanup completed: $($delete.Count) images deleted."
