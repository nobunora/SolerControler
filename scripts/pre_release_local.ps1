param(
    [switch]$SkipInstall,
    [switch]$CheckPrerequisites
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $repoRoot

function Assert-RequiredCommand {
    param([string]$Name)

    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Required command was not found: $Name"
    }
}

function Get-TrackedJavaScriptFiles {
    $files = @(git ls-files -- "*.js")
    if ($LASTEXITCODE -ne 0) { throw "git ls-files failed" }
    return $files
}

# 並列pytestの必須プラグイン。無いまま直列へ切り替えず、テスト開始前に止める。
function Assert-PytestXdist {
    python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('xdist') else 1)"
    if ($LASTEXITCODE -ne 0) {
        throw "pytest-xdist is not installed. Run: python -m pip install -r requirements-dev.txt"
    }
}

foreach ($commandName in @("python", "git", "node", "npx")) {
    Assert-RequiredCommand -Name $commandName
}

if ($CheckPrerequisites) {
    $null = @(Get-TrackedJavaScriptFiles)
    & (Join-Path $PSScriptRoot 'check_release_prerequisites.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'release prerequisites failed' }
    Assert-PytestXdist
    Write-Host "Quality gate prerequisites passed."
    exit 0
}

if (-not $SkipInstall) {
    python -m pip install -r .\requirements-dev.txt
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

& (Join-Path $PSScriptRoot 'check_release_prerequisites.ps1')
if ($LASTEXITCODE -ne 0) { throw 'release prerequisites failed' }
Assert-PytestXdist

# The release contract is fixed in docs/current/ops/QUALITY_GATE_JA.md.
# Every check below is mandatory; exploratory tools are not release checks.
Write-Host "Running mandatory code-quality checks before tests."

python -m ruff check .
if ($LASTEXITCODE -ne 0) { throw "ruff failed" }

$pythonScriptsDirectory = python -c "import sysconfig; print(sysconfig.get_path('scripts'))"
$importLinter = Join-Path $pythonScriptsDirectory "lint-imports.exe"
if (-not (Test-Path $importLinter)) { throw "Import Linter executable was not found: $importLinter" }
& $importLinter
if ($LASTEXITCODE -ne 0) { throw "import-linter failed" }

python -m mypy app scripts --no-incremental
if ($LASTEXITCODE -ne 0) { throw "full project mypy failed" }

$javaScriptFiles = @(Get-TrackedJavaScriptFiles)
if ($javaScriptFiles.Count -gt 0) {
    npx --yes oxlint @javaScriptFiles
    if ($LASTEXITCODE -ne 0) { throw "oxlint failed" }
    foreach ($file in $javaScriptFiles) {
        node --check $file
        if ($LASTEXITCODE -ne 0) { throw "JavaScript syntax check failed: $file" }
    }
}

python -m compileall app main.py kpnet_main.py energy_model_main.py cloud_job_runner.py db_pipeline_main.py dashboard_server.py
if ($LASTEXITCODE -ne 0) { throw "compileall failed" }

# sys capture preserves native subprocess handles on Windows (WinError 6).
# 並列数は固定する。pwshを起動するテストが多く、増やすと混んだ端末で120秒の打切りに近づく。
python -m pytest -q --capture=sys -n 4
if ($LASTEXITCODE -ne 0) { throw "pytest failed" }

node .\tests\test_dashboard_calculations.js
if ($LASTEXITCODE -ne 0) { throw "dashboard JavaScript tests failed" }

node .\tests\test_dashboard_modules.js
if ($LASTEXITCODE -ne 0) { throw "dashboard JavaScript module tests failed" }

node .\tests\test_dashboard_bootstrap.js
if ($LASTEXITCODE -ne 0) { throw "dashboard JavaScript bootstrap test failed" }

# HISTORICAL_FAILURE_LOCK (2026-10-14): 00-06 SOC disappeared repeatedly.
# Keep the renderer regression mandatory in local, CI and production preflight.
node .\tests\test_dashboard_hourly_display.js
if ($LASTEXITCODE -ne 0) { throw "dashboard hourly SOC display regression failed" }

node .\tests\test_dashboard_model_display.js
if ($LASTEXITCODE -ne 0) { throw "dashboard PV model display regression failed" }

node .\tests\test_dashboard_axis_ranges.js
if ($LASTEXITCODE -ne 0) { throw "dashboard axis range regression failed" }

python .\scripts\security_check.py
if ($LASTEXITCODE -ne 0) { throw "security_check failed" }

Write-Host "Local pre-release checks passed."
