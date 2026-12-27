param(
    [switch]$ValidateOnly,
    [switch]$SeparatedRuntime,
    [switch]$AllowLegacyLayout,
    [switch]$EnableDashboardActualImport,
    [string]$ApprovedCalculationPatchSha256 = '',
    [switch]$AllowOutOfWindowLiveProbe,
    [switch]$SkipPreRelease,
    [switch]$SkipJobBuild,
    [switch]$SkipJobDeploy,
    [switch]$SkipJob23Deploy,
    [switch]$SkipJob03Deploy,
    [switch]$SkipJob07Deploy,
    [switch]$SkipForecastJobDeploy,
    [switch]$SkipForecastSchedulerDeploy,
    [switch]$SkipSettingsRoundTripJobDeploy,
    [switch]$SkipDashboardBuild,
    [switch]$SkipInlineSmokeTest,
    [ValidateRange(50, 50)]
    [double]$SettingsRoundTripTargetSoc = 50,
    [switch]$SkipKpNetImport,
    [switch]$SkipDriveBackup,
    [ValidateSet('auto', 'full', 'runner', 'forecast', 'dashboard', 'control-readonly')]
    [string]$DeploymentScope = 'auto',
    [string]$StatePath = "",
    [switch]$Resume,
    [string]$MonitoringRepairStatePath = '',
    [string]$ReviewedRepairStateSha256 = '',
    [string]$AdapterProofFixturePath = ''
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv

Assert-ProductionEnv @(
    'GCP_PROJECT_ID',
    'GCP_REGION',
    'GCP_SCHEDULER_REGION',
    'GCP_RUNNER_REPOSITORY',
    'GCP_RUNNER_IMAGE_NAME',
    'GCP_DASHBOARD_REPOSITORY',
    'GCP_DASHBOARD_IMAGE_NAME',
    'GCP_DASHBOARD_SERVICE',
    'GCP_RUN_SERVICE_ACCOUNT',
    'GCP_RUN_SERVICE_ACCOUNT_NAME',
    'DATA_BACKEND',
    'FIRESTORE_PROJECT_ID',
    'FIRESTORE_DATABASE_ID',
    'DRIVE_BACKUP_FOLDER_ID',
    'SHEETS_SPREADSHEET_ID',
    'SHEETS_SHARE_EMAIL',
    'NIGHT_PLAN_ARCHIVE_GCS_PREFIX',
    'KP_MONITOR_USERNAME_SECRET',
    'KP_MONITOR_PASSWORD_SECRET',
    'DASHBOARD_BASIC_USER',
    'DASHBOARD_BASIC_PASSWORD',
    'DASHBOARD_SESSION_SECRET'
)

$projectId = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$region = Get-RequiredProductionEnv 'GCP_REGION'
$schedulerRegion = Get-RequiredProductionEnv 'GCP_SCHEDULER_REGION'
$runnerRepository = Get-RequiredProductionEnv 'GCP_RUNNER_REPOSITORY'
$runnerImage = Get-RequiredProductionEnv 'GCP_RUNNER_IMAGE_NAME'
$dashboardRepository = Get-RequiredProductionEnv 'GCP_DASHBOARD_REPOSITORY'
$dashboardImageName = Get-RequiredProductionEnv 'GCP_DASHBOARD_IMAGE_NAME'
$dashboardService = Get-RequiredProductionEnv 'GCP_DASHBOARD_SERVICE'
$driveFolder = Get-RequiredProductionEnv 'DRIVE_BACKUP_FOLDER_ID'
$sheetsId = Get-RequiredProductionEnv 'SHEETS_SPREADSHEET_ID'
$sheetsShare = Get-RequiredProductionEnv 'SHEETS_SHARE_EMAIL'
$archivePrefix = Get-RequiredProductionEnv 'NIGHT_PLAN_ARCHIVE_GCS_PREFIX'
$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'

function Get-LastCompletedDeploymentCommit {
    $stateDir = Join-Path $artifactsRoot 'deployment_state'
    if (-not (Test-Path -LiteralPath $stateDir)) { return $null }
    foreach ($candidate in Get-ChildItem -LiteralPath $stateDir -Filter 'production-*.json' | Sort-Object LastWriteTimeUtc -Descending) {
        try { $record = Get-Content -LiteralPath $candidate.FullName -Raw -Encoding utf8 | ConvertFrom-Json } catch { continue }
        if ($record.kind -eq 'production_deployment' -and $record.status -eq 'complete' -and $record.repository_commit) {
            return [string]$record.repository_commit
        }
    }
    return $null
}

function Resolve-DeploymentScope {
    param([string]$RequestedScope)
    if ($RequestedScope -ne 'auto') { return $RequestedScope }
    $baseCommit = Get-LastCompletedDeploymentCommit
    if (-not $baseCommit) { return 'full' }
    git merge-base --is-ancestor $baseCommit HEAD
    if ($LASTEXITCODE -ne 0) { return 'full' }
    $changed = @(git diff --name-only "$baseCommit..HEAD")
    if ($changed.Count -eq 0) { return 'none' }
    $runnerChanged = $false
    $dashboardChanged = $false
    foreach ($path in $changed) {
        if ($path -match '^(app/|config/|Dockerfile$|requirements-runner\.txt$|cloudbuild\.runner\.yaml$|main\.py$|kpnet_main\.py$|energy_model_main\.py$|cloud_job_runner\.py$|db_pipeline_main\.py$|sheets_export_main\.py$)') { $runnerChanged = $true }
        if ($path -match '^(app/|templates/|static/|Dockerfile\.dashboard$|requirements-dashboard\.txt$|cloudbuild\.dashboard\.yaml$|dashboard_server\.py$)') { $dashboardChanged = $true }
    }
    if ($runnerChanged -and $dashboardChanged) { return 'full' }
    if ($runnerChanged) { return 'runner' }
    if ($dashboardChanged) { return 'dashboard' }
    return 'none'
}

$useSeparatedRuntime = (Resolve-ProductionRuntimeLayout -SeparatedRuntime:$SeparatedRuntime -AllowLegacyLayout:$AllowLegacyLayout) -eq 'separated'
Write-Host "Runtime layout: $(if ($useSeparatedRuntime) { 'separated' } else { 'legacy (explicitly allowed)' })"

if ($ValidateOnly) {
    if ($DeploymentScope -in @('auto', 'full', 'runner')) {
        & (Join-Path $PSScriptRoot 'configure_soc_api_from_env.ps1') -ValidateOnly
    }
    & (Join-Path $PSScriptRoot 'check_production_env.ps1') -CheckCloud
    if ($LASTEXITCODE -ne 0) { throw 'Production environment validation failed.' }
    Write-Host 'Production deployment configuration is valid. No deployment was performed.'
    return
}

if ($EnableDashboardActualImport -and (-not $useSeparatedRuntime -or $DeploymentScope -ne 'dashboard')) {
    throw 'Actual import provisioning requires the explicit separated dashboard scope.'
}
if ($useSeparatedRuntime -and $DeploymentScope -eq 'forecast') {
    if (-not $StatePath -or -not $AdapterProofFixturePath) {
        throw 'Separated forecast release requires StatePath and AdapterProofFixturePath.'
    }
    & (Join-Path $PSScriptRoot 'deploy_separated_forecast_from_env.ps1') -StatePath $StatePath -Resume:$Resume -AdapterProofFixturePath $AdapterProofFixturePath
    return
}
if ($useSeparatedRuntime -and $DeploymentScope -ne 'dashboard') {
    if ($DeploymentScope -notin @('auto', 'full')) {
        throw 'Separated runtime requires auto/full scope; an explicit non-control scope must never be expanded to a control release.'
    }
    if (-not $StatePath) { throw 'Separated runtime release requires an explicit StatePath.' }
    & (Join-Path $PSScriptRoot 'deploy_separated_runtime.ps1') -StatePath $StatePath -Resume:$Resume `
        -ApprovedCalculationPatchSha256 $ApprovedCalculationPatchSha256 -AllowOutOfWindowLiveProbe:$AllowOutOfWindowLiveProbe `
        -MonitoringRepairStatePath $MonitoringRepairStatePath -ReviewedRepairStateSha256 $ReviewedRepairStateSha256 -AdapterProofFixturePath $AdapterProofFixturePath
    return
}
if ($ApprovedCalculationPatchSha256 -or $AllowOutOfWindowLiveProbe) {
    throw 'Explicit calculation approval and one-shot probe override require the separated runtime layout.'
}

$artifactsRoot = [IO.Path]::GetFullPath((Join-Path $repoRoot 'artifacts'))
if (-not $StatePath) {
    $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
    $StatePath = Join-Path $artifactsRoot "deployment_state/production-$stamp.json"
} elseif (-not [IO.Path]::IsPathRooted($StatePath)) {
    $StatePath = Join-Path $repoRoot $StatePath
}
$StatePath = [IO.Path]::GetFullPath($StatePath)
if (-not $StatePath.StartsWith($artifactsRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw "StatePath must remain under artifacts/deployment_state."
}

$resolvedScope = Resolve-DeploymentScope -RequestedScope $DeploymentScope
Write-Host "Deployment scope: $resolvedScope"
if ($resolvedScope -eq 'none') {
    Write-Host 'No deployable runner or dashboard source changed since the last completed deployment. No production mutation was performed.'
    return
}
if ($resolvedScope -eq 'runner') { $SkipDashboardBuild = $true }
if ($resolvedScope -eq 'control-readonly') {
    throw 'control-readonly cannot release control images; use deploy_control_jobs_image_only.ps1 with its mandatory live probe.'
}
if ($resolvedScope -eq 'forecast') {
    # Dedicated forecast owner uses the shared runner image but has no device/control ownership.
    # Build one runner image and update only solar-forecast-daily. Keep control jobs, the
    # settings probe job, forecast Scheduler, imports/backups, and inline 07 smoke untouched.
    $SkipDashboardBuild = $true
    $SkipJob23Deploy = $true
    $SkipJob03Deploy = $true
    $SkipJob07Deploy = $true
    $SkipForecastJobDeploy = $false
    $SkipForecastSchedulerDeploy = $true
    $SkipSettingsRoundTripJobDeploy = $true
    $SkipInlineSmokeTest = $true
    $SkipKpNetImport = $true
    $SkipDriveBackup = $true
}
if ($resolvedScope -eq 'dashboard') {
    $SkipJobBuild = $true
    $SkipJobDeploy = $true
    $SkipKpNetImport = $true
    $SkipDriveBackup = $true
}

$state = $null
if ($Resume) {
    if (-not (Test-Path -LiteralPath $StatePath)) {
        throw "Resume state was not found: $StatePath"
    }
    $state = Get-Content -LiteralPath $StatePath -Raw -Encoding utf8 | ConvertFrom-Json
    $currentCommit = (git rev-parse HEAD).Trim()
    if ($state.repository_commit -ne $currentCommit) {
        throw 'Resume state belongs to a different repository commit.'
    }
    if ($state.kind -ne 'production_deployment') {
        throw 'Resume state kind is not production_deployment.'
    }
    $previousImportOption = $state.PSObject.Properties['enable_dashboard_actual_import']
    if ([bool]($previousImportOption -and $previousImportOption.Value) -ne [bool]$EnableDashboardActualImport) {
        throw 'Resume requires the same explicit dashboard import option.'
    }
    if ($state.stages.pre_release.status -eq 'success') { $SkipPreRelease = $true }
    if ($state.stages.jobs.status -eq 'success') {
        $SkipJobBuild = $true
        $SkipJobDeploy = $true
    }
    if ($state.stages.dashboard.status -eq 'success') { $SkipDashboardBuild = $true }
    if ($state.stages.kpnet_import.status -eq 'success') { $SkipKpNetImport = $true }
    if ($state.stages.drive_backup.status -eq 'success') { $SkipDriveBackup = $true }
} else {
    $state = [ordered]@{
        schema_version = 1
        kind = 'production_deployment'
        repository_commit = ((git rev-parse HEAD).Trim())
        repository_branch = ((git branch --show-current).Trim())
        enable_dashboard_actual_import = [bool]$EnableDashboardActualImport
        started_at = (Get-Date).ToUniversalTime().ToString('o')
        updated_at = $null
        status = 'running'
        stages = [ordered]@{
            pre_release = [ordered]@{ status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null }
            jobs = [ordered]@{ status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null }
            dashboard = [ordered]@{ status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null }
            settings_roundtrip = [ordered]@{ status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null }
            kpnet_import = [ordered]@{ status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null }
            drive_backup = [ordered]@{ status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null }
        }
    }
}

if (-not ($state.stages.PSObject.Properties.Name -contains 'settings_roundtrip')) {
    $state.stages | Add-Member -NotePropertyName settings_roundtrip -NotePropertyValue ([ordered]@{
        status = 'not_started'; started_at = $null; completed_at = $null; error_code = $null; error_detail = $null
    })
}

function Save-DeploymentState {
    $state.updated_at = (Get-Date).ToUniversalTime().ToString('o')
    $parent = Split-Path -Parent $StatePath
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $state | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $StatePath -Encoding utf8
}

function Get-SafeErrorDetail {
    param([System.Management.Automation.ErrorRecord]$ErrorRecord)

    $message = $ErrorRecord.Exception.Message
    if (-not $message) {
        return 'No error message was available.'
    }
    $safeLines = @(
        $message -split "`r?`n" |
            Where-Object { $_ -notmatch '(?i)password|secret|token|authorization|credential' } |
            Select-Object -First 6
    )
    if (-not $safeLines) {
        return 'Error detail was redacted.'
    }
    return (($safeLines -join ' ') -replace '\s+', ' ').Trim()
}

# HISTORICAL_FAILURE_LOCK (0bc046b, 92c32d0, 5e46ff8): deployment stage state is
# a durable resume contract. Resolve both dictionary shapes explicitly; dynamic
# member access previously allowed a completed action to remain not_started.
function Get-DeploymentStageRecord {
    param([string]$Name)

    # New state uses OrderedDictionary while -Resume reads PSCustomObject.
    # Do not rely on dynamic member resolution: it can leave a stage's durable
    # state unchanged even though its action has run.
    if ($state.stages -is [System.Collections.IDictionary]) {
        $stage = $state.stages[$Name]
    } else {
        $property = $state.stages.PSObject.Properties[$Name]
        $stage = if ($property) { $property.Value } else { $null }
    }
    if ($null -eq $stage) {
        throw "Deployment state is missing stage: $Name"
    }
    return ,$stage
}

function Invoke-DeploymentStage {
    param(
        [string]$Name,
        [bool]$Skip,
        [scriptblock]$Action
    )
    $stage = Get-DeploymentStageRecord -Name $Name
    if ($Skip) {
        if ($stage.status -ne 'success') {
            $stage.status = 'skipped_manual'
            $stage.completed_at = (Get-Date).ToUniversalTime().ToString('o')
            Save-DeploymentState
        }
        Write-Host "Skip stage: $Name"
        return
    }
    $stage.status = 'running'
    $stage.started_at = (Get-Date).ToUniversalTime().ToString('o')
    $stage.completed_at = $null
    $stage.error_code = $null
    $stage.error_detail = $null
    Save-DeploymentState
    try {
        & $Action
        if ($LASTEXITCODE -ne 0) {
            throw "Deployment stage failed: $Name"
        }
        $stage.status = 'success'
        $stage.completed_at = (Get-Date).ToUniversalTime().ToString('o')
        Save-DeploymentState
    } catch {
        $stage.status = 'failed'
        $stage.completed_at = (Get-Date).ToUniversalTime().ToString('o')
        $stage.error_code = 'command_failed'
        $stage.error_detail = Get-SafeErrorDetail -ErrorRecord $_
        $state.status = 'failed'
        Save-DeploymentState
        throw
    }
}

Save-DeploymentState

if (-not $SkipPreRelease) {
    Invoke-DeploymentStage -Name 'pre_release' -Skip:$false -Action {
        & (Join-Path $PSScriptRoot 'pre_release_integration.ps1') -SkipInstall
    }
} else {
    Invoke-DeploymentStage -Name 'pre_release' -Skip:$true -Action { }
}

$jobDeployArgs = @{
    ProjectId = $projectId
    Region = $region
    SchedulerRegion = $schedulerRegion
    Repository = $runnerRepository
    ImageName = $runnerImage
    RunServiceAccountName = Get-RequiredProductionEnv 'GCP_RUN_SERVICE_ACCOUNT_NAME'
    UsernameSecretName = Get-RequiredProductionEnv 'KP_MONITOR_USERNAME_SECRET'
    PasswordSecretName = Get-RequiredProductionEnv 'KP_MONITOR_PASSWORD_SECRET'
    DataBackend = Get-RequiredProductionEnv 'DATA_BACKEND'
    SheetsSpreadsheetId = $sheetsId
    SheetsShareEmail = $sheetsShare
    AllowLegacyLayout = [bool]$AllowLegacyLayout
    DriveBackupFolderId = $driveFolder
    NightPlanArchiveGcsPrefix = $archivePrefix
    # Cloud capacity is already checked by ValidateOnly/CheckCloud. Running the
    # legacy Windows PowerShell capacity helper here can terminate the parent
    # deployment process after gcloud.cmd exits.
    SkipCapacityCheck = $true
    SkipIamSetup = $true
    SkipSecretSetup = $true
    SkipSchedulerDeploy = ($resolvedScope -in @('control-readonly', 'forecast'))
    SkipLegacyResourceCleanup = ($resolvedScope -eq 'control-readonly')
    SkipArtifactPrune = ($resolvedScope -eq 'control-readonly')
}
if (-not $SkipInlineSmokeTest) { $jobDeployArgs.RunSmokeTest = $true }
if ($SkipJobBuild) { $jobDeployArgs.SkipBuild = $true }
if ($SkipJobDeploy) { $jobDeployArgs.SkipJobDeploy = $true }
if ($SkipJob23Deploy) { $jobDeployArgs.SkipJob23Deploy = $true }
if ($SkipJob03Deploy) { $jobDeployArgs.SkipJob03Deploy = $true }
if ($SkipJob07Deploy) { $jobDeployArgs.SkipJob07Deploy = $true }
if ($SkipForecastJobDeploy) { $jobDeployArgs.SkipForecastJobDeploy = $true }
if ($SkipForecastSchedulerDeploy) { $jobDeployArgs.SkipForecastSchedulerDeploy = $true }
if ($SkipSettingsRoundTripJobDeploy) { $jobDeployArgs.SkipSettingsRoundTripJobDeploy = $true }
Invoke-DeploymentStage -Name 'jobs' -Skip:($SkipJobBuild -and $SkipJobDeploy) -Action {
    & (Join-Path $PSScriptRoot 'deploy_gcp_jobs.ps1') @jobDeployArgs
    if ($resolvedScope -in @('runner', 'full') -and -not $SkipJobDeploy) {
        & (Join-Path $PSScriptRoot 'configure_soc_api_from_env.ps1')
    }
}

$dashboardImage = "$region-docker.pkg.dev/$projectId/$dashboardRepository/${dashboardImageName}:latest"
Invoke-DeploymentStage -Name 'dashboard' -Skip:$SkipDashboardBuild -Action {
    if ($useSeparatedRuntime) {
        # Keep the separated web runtime and its existing configuration intact.
        # Only the service image changes; the control/planner owners are untouched.
        $webImageBase = "$region-docker.pkg.dev/$projectId/$dashboardRepository/$dashboardImageName"
        $webImage = "${webImageBase}:git-$($state.repository_commit)"
        $webCacheImage = (& $gcloud run services describe $dashboardService --region $region --project $projectId --format 'value(spec.template.spec.containers[0].image)').Trim()
        if ($LASTEXITCODE -ne 0 -or -not $webCacheImage) { throw 'Current web image could not be resolved.' }
        & $gcloud builds submit --config cloudbuild.web.yaml --ignore-file .gcloudignore-separated --region $region --project $projectId --substitutions "_WEB_IMAGE=$webImage,_WEB_CACHE_IMAGE=$webCacheImage" .
        if ($LASTEXITCODE -ne 0) { throw 'Separated web image build failed.' }
        $webDigest = (& $gcloud artifacts docker images describe $webImage --project $projectId --format 'value(image_summary.digest)').Trim()
        if ($LASTEXITCODE -ne 0 -or $webDigest -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Separated web image digest could not be resolved.' }
        $immutableWebImage = "$webImageBase@$webDigest"
        if ($EnableDashboardActualImport) {
            & (Join-Path $PSScriptRoot 'configure_dashboard_actual_import.ps1') -StateDirectory "$StatePath.d" -RepositoryCommit $state.repository_commit
            if ($LASTEXITCODE -ne 0) { throw 'Actual import provisioning failed.' }
            & $gcloud run services update $dashboardService --region $region --project $projectId --image $immutableWebImage `
                --update-env-vars "DASHBOARD_ACTUAL_IMPORT_JOB=projects/$projectId/locations/$region/jobs/solar-actual-import"
        } else {
            & $gcloud run services update $dashboardService --region $region --project $projectId --image $immutableWebImage
        }
        if ($LASTEXITCODE -ne 0) { throw 'Separated web service update failed.' }
        $webServiceState = (& $gcloud run services describe $dashboardService --region $region --project $projectId --format json) | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or $webServiceState.spec.template.spec.containers[0].image -ne $immutableWebImage -or
            -not $webServiceState.status.latestCreatedRevisionName -or
            $webServiceState.status.latestReadyRevisionName -ne $webServiceState.status.latestCreatedRevisionName -or
            (@($webServiceState.status.traffic | Where-Object { $_.revisionName -eq $webServiceState.status.latestCreatedRevisionName } |
                Measure-Object -Property percent -Sum).Sum -ne 100) -or
            -not @($webServiceState.status.conditions | Where-Object { $_.type -eq 'Ready' -and $_.status -eq 'True' }).Count) {
            throw 'Separated web service is not ready on the requested image.'
        }
        return
    }
    $dashboardIgnoreFile = Join-Path $repoRoot '.gcloudignore-dashboard'
    & $gcloud builds submit --config cloudbuild.dashboard.yaml --ignore-file $dashboardIgnoreFile --region $region --project $projectId --substitutions "_DASHBOARD_IMAGE=$dashboardImage" .
    if ($LASTEXITCODE -ne 0) {
        throw 'Dashboard image build failed.'
    }

    # Preserve the dashboard's existing runtime identity. The runner service
    # account has write/admin permissions that the read-only dashboard does not
    # need. Grant only snapshot-object read access to the current dashboard SA.
    $dashboardServiceAccount = (& $gcloud run services describe $dashboardService --region $region --project $projectId --format 'value(spec.template.spec.serviceAccountName)').Trim()
    if ($LASTEXITCODE -ne 0) {
        throw 'Dashboard Cloud Run service account could not be resolved.'
    }
    if (-not $dashboardServiceAccount) {
        $dashboardProjectNumber = (& $gcloud projects describe $projectId --format 'value(projectNumber)').Trim()
        if ($LASTEXITCODE -ne 0 -or -not $dashboardProjectNumber) {
            throw 'Dashboard default service account project number could not be resolved.'
        }
        $dashboardServiceAccount = "$dashboardProjectNumber-compute@developer.gserviceaccount.com"
    }
    if ($archivePrefix -notmatch '^gs://([^/]+)') {
        throw 'NIGHT_PLAN_ARCHIVE_GCS_PREFIX must be a gs:// URI.'
    }
    $dashboardSnapshotBucket = $Matches[1]
    & $gcloud storage buckets add-iam-policy-binding "gs://$dashboardSnapshotBucket" --project $projectId --member "serviceAccount:$dashboardServiceAccount" --role 'roles/storage.objectViewer' --quiet | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'Failed to grant dashboard snapshot read access.'
    }

    $tempEnv = New-TemporaryFile
    try {
        $dashboardEnv = [ordered]@{
            DATA_BACKEND = Get-RequiredProductionEnv 'DATA_BACKEND'
            FIRESTORE_PROJECT_ID = Get-RequiredProductionEnv 'FIRESTORE_PROJECT_ID'
            FIRESTORE_DATABASE_ID = Get-RequiredProductionEnv 'FIRESTORE_DATABASE_ID'
            DASHBOARD_HOST = '0.0.0.0'
            DASHBOARD_BASIC_USER = Get-RequiredProductionEnv 'DASHBOARD_BASIC_USER'
            DASHBOARD_BASIC_PASSWORD = Get-RequiredProductionEnv 'DASHBOARD_BASIC_PASSWORD'
            DASHBOARD_SESSION_SECRET = Get-RequiredProductionEnv 'DASHBOARD_SESSION_SECRET'
            DASHBOARD_COOKIE_SECURE = 'true'
            DASHBOARD_AGGREGATION_CLOSE_DAY = Get-ProductionEnv 'DASHBOARD_AGGREGATION_CLOSE_DAY' '14'
            DASHBOARD_SESSION_TTL_SECONDS = Get-ProductionEnv 'DASHBOARD_SESSION_TTL_SECONDS' '31536000'
            DASHBOARD_SNAPSHOT_GCS_PREFIX = "$archivePrefix/dashboard_snapshots"
        }
        $yamlLines = foreach ($entry in $dashboardEnv.GetEnumerator()) {
            $escaped = ([string]$entry.Value).Replace("'", "''")
            "$($entry.Key): '$escaped'"
        }
        [IO.File]::WriteAllLines($tempEnv.FullName, $yamlLines, [Text.UTF8Encoding]::new($false))
        & $gcloud run services update $dashboardService --region $region --project $projectId --image $dashboardImage --env-vars-file $tempEnv.FullName
    } finally {
        Remove-Item -LiteralPath $tempEnv.FullName -Force -ErrorAction SilentlyContinue
    }
}

# HISTORICAL_FAILURE_LOCK (device contract, confirmed 2026-08-23): runner/full
# production deployments must prove the live forced-charge command path using
# the inverter's supported 50% SocChargeMode, then restore the exact snapshot.
# Dashboard-only and forecast-only scopes do not alter any deployed control owner;
# executing the device round-trip there would create unrelated control mutation, so
# it is canonically recorded as not applicable rather than weakening the probe itself.
if ($resolvedScope -in @('dashboard', 'forecast', 'control-readonly')) {
    $roundTripStage = Get-DeploymentStageRecord -Name 'settings_roundtrip'
    if ($roundTripStage.status -ne 'success') {
        $roundTripStage.status = 'skipped_not_applicable'
        $roundTripStage.completed_at = (Get-Date).ToUniversalTime().ToString('o')
        $roundTripStage.error_code = $null
        $roundTripStage.error_detail = $null
        Save-DeploymentState
    }
    Write-Host "Skip stage: settings_roundtrip (not applicable to $resolvedScope deployment)"
} else {
    # Do not make this stage optional for runner/full or change the target to the
    # continuous plan target; the 03 monitor, not SocChargeMode, stops at the plan target.
    Invoke-DeploymentStage -Name 'settings_roundtrip' -Skip:$false -Action {
        & (Join-Path $PSScriptRoot 'run_cloud_job_from_env.ps1') -Slot settings-roundtrip -SettingsRoundTripTargetSoc $SettingsRoundTripTargetSoc -TestExecution
    }
}

Invoke-DeploymentStage -Name 'kpnet_import' -Skip:$SkipKpNetImport -Action {
    & (Join-Path $PSScriptRoot 'run_kpnet_import_from_env.ps1')
}
Invoke-DeploymentStage -Name 'drive_backup' -Skip:$SkipDriveBackup -Action {
    & (Join-Path $PSScriptRoot 'run_drive_backup_cloud_from_env.ps1') -SeparatedRuntime:$useSeparatedRuntime -AllowLegacyLayout:$AllowLegacyLayout
}

$state.status = 'complete'
Save-DeploymentState
Write-Host "Production deployment, validation, KP-NET import, and Drive backup completed. State: $StatePath"
