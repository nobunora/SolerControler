# TEPCO明細とSolerControlerの使用量・料金を比べる。シートと保存DBは読み取りだけ行う。
param([double]$WarnPercent = 2.0)
$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
Assert-ProductionEnv @('FIRESTORE_PROJECT_ID', 'SHEETS_SPREADSHEET_ID')
python (Join-Path $PSScriptRoot 'compare_tepco_bills.py') --warn-percent $WarnPercent
if ($LASTEXITCODE -ne 0) { throw 'TEPCO明細との比較に失敗しました。' }
