param(
    [Parameter(Mandatory = $true)]
    [string]$ExpectedCommit,
    [switch]$SkipBuild,
    [switch]$SeparatedRuntime,
    [switch]$AllowLegacyLayout,
    [switch]$AllowOutOfWindowLiveProbe,
    [string]$Job23Name = 'solar-battery-23',
    [string]$Job03Name = 'solar-battery-03',
    [string]$Job07Name = 'solar-battery-07',
    [string]$ProbeJobName = 'solar-battery-settings-roundtrip'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $repoRoot
. (Join-Path $PSScriptRoot 'production_env.ps1')
Import-ProductionEnv

Assert-ProductionEnv @(
    'GCP_PROJECT_ID',
    'GCP_REGION',
    'GCP_RUNNER_REPOSITORY',
    'GCP_RUNNER_IMAGE_NAME'
)

$projectId = Get-RequiredProductionEnv 'GCP_PROJECT_ID'
$region = Get-RequiredProductionEnv 'GCP_REGION'
$repository = Get-RequiredProductionEnv 'GCP_RUNNER_REPOSITORY'
$imageName = Get-RequiredProductionEnv 'GCP_RUNNER_IMAGE_NAME'
# -SeparatedRuntimeの付け忘れで、制御Jobへ旧単一imageを反映しないようにする。
$runtimeLayout = Resolve-ProductionRuntimeLayout -SeparatedRuntime:$SeparatedRuntime -AllowLegacyLayout:$AllowLegacyLayout
if ($runtimeLayout -eq 'separated' -and -not $SeparatedRuntime -and -not $AllowLegacyLayout) {
    throw 'SOLAR_RUNTIME_LAYOUT=separated but -SeparatedRuntime was not given; refusing to roll the legacy image onto control Jobs.'
}
if ($SeparatedRuntime) { $imageName += '-control' }
$gcloud = Join-Path $PSScriptRoot 'gcloud.ps1'

$actualCommit = (git rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or -not $actualCommit) {
    throw 'Could not resolve the current repository commit.'
}
if ($actualCommit -ne $ExpectedCommit) {
    throw "Refusing control rollout: HEAD $actualCommit does not match expected commit $ExpectedCommit."
}
if ($actualCommit -notmatch '^[0-9a-f]{40}$') {
    throw "Refusing control rollout: invalid Git commit SHA: $actualCommit"
}
$workingTree = @(git status --porcelain --untracked-files=all)
if ($LASTEXITCODE -ne 0 -or $workingTree.Count -ne 0) {
    throw 'Refusing control rollout from a dirty working tree.'
}

# A release is not considered valid until a real reversible device-setting probe
# succeeds. Restrict rollout to the daytime gap so the probe cannot race the 23,
# protected 03, or unconditional 07 owners.
$tokyo = [System.TimeZoneInfo]::FindSystemTimeZoneById('Tokyo Standard Time')
$nowJst = [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $tokyo)
$minutes = ($nowJst.Hour * 60) + $nowJst.Minute
$outsideNormalWindow = ($minutes -lt (7 * 60 + 15) -or $minutes -ge (22 * 60 + 30))
if ($outsideNormalWindow -and -not $AllowOutOfWindowLiveProbe) {
    throw "Control rollout with mandatory live probe is allowed only from 07:15 through 22:29 JST unless the explicit one-shot override is supplied; current JST=$($nowJst.ToString('yyyy-MM-dd HH:mm:ss'))"
}
if ($outsideNormalWindow -and $AllowOutOfWindowLiveProbe) {
    Write-Warning "USER-AUTHORIZED ONE-SHOT OUT-OF-WINDOW RELEASE PROBE: $($nowJst.ToString('yyyy-MM-dd HH:mm:ss')) JST"
}

# This rollout intentionally assumes all production infrastructure already exists.
# A missing repository is a hard failure; this script never creates APIs, IAM,
# secrets, buckets, repositories, schedulers, or Jobs.
& $gcloud artifacts repositories describe $repository --location $region --project $projectId | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Artifact Registry repository does not already exist: $repository"
}

$imageTag = "$region-docker.pkg.dev/$projectId/$repository/${imageName}:git-$actualCommit"
if (-not $SkipBuild) {
    if ($SeparatedRuntime) { throw 'Separated runtime images must be built together by the production wrapper.' }
    $ignoreFile = Join-Path $repoRoot '.gcloudignore-runner'
    & $gcloud builds submit `
        --config (Join-Path $repoRoot 'cloudbuild.runner.yaml') `
        --ignore-file $ignoreFile `
        --region $region `
        --project $projectId `
        --substitutions "_RUNNER_IMAGE=$imageTag" `
        $repoRoot
    if ($LASTEXITCODE -ne 0) {
        throw 'Runner image build failed.'
    }
} else {
    Write-Host "Skip build (reusing exact commit image): $imageTag"
}

$digest = ((& $gcloud artifacts docker images describe $imageTag --project $projectId --format 'value(image_summary.digest)') -join '').Trim()
if ($LASTEXITCODE -ne 0 -or $digest -notmatch '^sha256:[0-9a-f]{64}$') {
    throw "Runner image digest could not be established for $imageTag."
}
$immutableImage = "$($imageTag -replace ':git-[0-9a-f]{40}$','')@$digest"

function Get-ControlJobImage {
    param([string]$JobName)
    $formats = @(
        'value(spec.template.spec.template.spec.containers[0].image)',
        'value(template.template.containers[0].image)'
    )
    foreach ($format in $formats) {
        $value = ((& $gcloud run jobs describe $JobName --region $region --project $projectId --format $format) -join '').Trim()
        if ($LASTEXITCODE -eq 0 -and $value) {
            return $value
        }
    }
    throw "Could not resolve current image for production control Job: $JobName"
}

$jobs = @($Job23Name, $Job03Name, $Job07Name)
$previousImages = @{}
$previousEntrypoints = @{}
foreach ($jobName in $jobs) {
    & $gcloud run jobs describe $jobName --region $region --project $projectId | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Production control Job does not already exist: $jobName"
    }
    $previousImages[$jobName] = Get-ControlJobImage -JobName $jobName
    if ($SeparatedRuntime) {
        $jobJson = ((& $gcloud run jobs describe $jobName --region $region --project $projectId --format json) -join "`n") | ConvertFrom-Json -AsHashtable
        if ($LASTEXITCODE -ne 0) { throw 'Could not preserve the previous control entrypoint.' }
        $previousEntrypoints[$jobName] = $jobJson.spec.template.spec.template.spec.containers[0]
    }
}

# Prove the exact candidate image on the dedicated live-probe Job BEFORE any
# production 23/03/07 Job image is changed. A failed probe therefore leaves all
# scheduled production control Jobs untouched.
$probeError = $null
$roleProbeArgs = @{}
if ($SeparatedRuntime) { $roleProbeArgs.SeparatedRuntime = $true }
try {
    if ($AllowOutOfWindowLiveProbe) {
        & (Join-Path $PSScriptRoot 'run_control_postdeploy_live_probe.ps1') `
            @roleProbeArgs `
            -ExpectedCommit $actualCommit `
            -ImmutableImage $immutableImage `
            -ProbeJobName $ProbeJobName `
            -AllowOutOfWindowLiveProbe `
            -Job23Name $Job23Name `
            -Job03Name $Job03Name `
            -Job07Name $Job07Name
    } else {
        & (Join-Path $PSScriptRoot 'run_control_postdeploy_live_probe.ps1') `
            @roleProbeArgs `
            -ExpectedCommit $actualCommit `
            -ImmutableImage $immutableImage `
            -ProbeJobName $ProbeJobName `
            -Job23Name $Job23Name `
            -Job03Name $Job03Name `
            -Job07Name $Job07Name
    }
    if ($LASTEXITCODE -ne 0) {
        throw 'mandatory dual-profile live probe returned a non-zero exit code'
    }
} catch {
    $probeError = $_
}
if ($null -ne $probeError) {
    throw "LIVE PROBE FAILED; production 23/03/07 Job images were NOT changed. Probe error: $probeError"
}

# Only an already-proven immutable image may now be released to the scheduled
# production control Jobs. If image rollout itself partially fails, restore any
# Jobs already updated in this phase.
$updatedJobs = @()
$updateError = $null
try {
    foreach ($jobName in $jobs) {
        $entryArgs = @()
        if ($SeparatedRuntime) { $entryArgs = @('--command', 'python', '--args', 'control_job_main.py') }
        & $gcloud run jobs update $jobName --region $region --project $projectId --image $immutableImage @entryArgs | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to update production control Job image: $jobName"
        }
        $updatedJobs += $jobName
    }
    foreach ($jobName in $jobs) {
        $observedImage = Get-ControlJobImage -JobName $jobName
        if ($observedImage -ne $immutableImage) {
            throw "Production control Job image verification failed for ${jobName}: observed=$observedImage expected=$immutableImage"
        }
        if ($SeparatedRuntime) {
            $observedJob = ((& $gcloud run jobs describe $jobName --region $region --project $projectId --format json) -join "`n") | ConvertFrom-Json -AsHashtable
            $container = $observedJob.spec.template.spec.template.spec.containers[0]
            if ($LASTEXITCODE -ne 0 -or ($container.command -join ',') -ne 'python' -or
                ($container.args -join ',') -ne 'control_job_main.py') { throw 'Control role entrypoint verification failed.' }
        }
    }
} catch {
    $updateError = $_
}

if ($null -ne $updateError) {
    $rollbackFailures = @()
    foreach ($jobName in $updatedJobs) {
        $previousImage = [string]$previousImages[$jobName]
        $restoreEntryArgs = @()
        if ($SeparatedRuntime) {
            $previous = $previousEntrypoints[$jobName]
            $restoreEntryArgs = @("--command=$($previous.command -join ',')", "--args=$($previous.args -join ',')")
        }
        & $gcloud run jobs update $jobName --region $region --project $projectId --image $previousImage @restoreEntryArgs | Out-Null
        if ($LASTEXITCODE -ne 0) {
            $rollbackFailures += $jobName
        }
    }
    if ($rollbackFailures.Count -gt 0) {
        throw "IMAGE RELEASE FAILED and rollback also failed for: $($rollbackFailures -join ', '). Original update error: $updateError"
    }
    throw "IMAGE RELEASE FAILED after successful live proof; updated Jobs were rolled back. Error: $updateError"
}

Write-Host "Control rollout source SHA: $actualCommit"
Write-Host "Control rollout immutable image: $immutableImage"
Write-Host 'Updated only the image field of the existing 23/03/07 control Jobs.'
Write-Host 'Release accepted only after the candidate image passed live CSV/plan + real 03 forced + real 07 green + exact restore proof before production image rollout.'
