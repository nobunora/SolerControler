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
. (Join-Path $PSScriptRoot 'job_manifest.ps1')
if (-not $ManifestPath) { $ManifestPath = Join-Path $PSScriptRoot 'separated_job_manifest.json' }
$manifest = Read-JobManifest $ManifestPath

if ($SnapshotPath) {
    $snapshot = Get-Content -LiteralPath $SnapshotPath -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
} else {
    . (Join-Path $PSScriptRoot 'production_env.ps1')
    if ($EnvPath) { Import-ProductionEnv -Path $EnvPath } else { Import-ProductionEnv }
    $snapshot = Read-JobSnapshot -Gcloud (Join-Path $PSScriptRoot 'gcloud.ps1') -Project (Get-RequiredProductionEnv 'GCP_PROJECT_ID') `
        -Region (Get-RequiredProductionEnv 'GCP_REGION') -SchedulerRegion (Get-RequiredProductionEnv 'GCP_SCHEDULER_REGION')
}

$differences = Get-JobManifestDifferences $manifest $snapshot
if ($differences.Count) {
    $differences | ForEach-Object { Write-Host "DIFF $($_.Line)" }
    Write-Host "Job manifest differences: $($differences.Count). No production resource was changed."
    exit 1
}
Write-Host "Job manifest matches production ($($manifest.jobs.Count) jobs, $($manifest.schedulers.Count) schedulers). No production resource was changed."
