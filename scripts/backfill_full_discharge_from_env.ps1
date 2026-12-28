# 過去日の「満充電から空までの放電量」をFirestoreの日別集計へ1回だけ書き足す。
# 既定は確認だけ。書き込むには -Apply を指定する。計算はローカルの運用データ控えで行う。
param(
    [Parameter(Mandatory=$true)][string]$DatabasePath,
    [switch]$Apply
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
$arguments = @((Join-Path $PSScriptRoot 'backfill_full_discharge.py'), '--database', $DatabasePath)
if ($Apply) { $arguments += '--apply' }
python @arguments
if ($LASTEXITCODE -ne 0) { throw 'Full-discharge backfill did not finish. Run it again without -Apply to see what remains.' }
