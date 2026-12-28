# このcheckoutの読取りコードを本番Firestoreへ読み取り専用で通す。書込み・Job・配備は行わない。
$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv
Assert-ProductionEnv @('FIRESTORE_PROJECT_ID', 'FIRESTORE_DATABASE_ID')
python (Join-Path $PSScriptRoot 'check_firestore_reads.py')
if ($LASTEXITCODE -eq 2) { throw 'Firestore read check was INCONCLUSIVE (network, sign-in or time limit). It is not a pass; rerun it.' }
if ($LASTEXITCODE -ne 0) { throw 'Firestore read check FAILED: this code does not work against the production database.' }
