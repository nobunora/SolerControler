# 使われなくなったFirestoreのデータを消す(対象と条件は prune_retired_firestore_data.py)。
# 既定は件数の表示だけ。-Apply で、手元に控えを保存してから消す。
param([switch]$Apply, [switch]$IncludeCheckpoints)

$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
[void](Get-RequiredProductionEnv 'FIRESTORE_PROJECT_ID')
$env:DATA_BACKEND = 'firestore'
$arguments = @('scripts/prune_retired_firestore_data.py')
if ($Apply) { $arguments += '--apply' }
if ($IncludeCheckpoints) { $arguments += '--include-checkpoints' }
& python @arguments
exit $LASTEXITCODE
