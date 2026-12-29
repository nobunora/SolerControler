from __future__ import annotations

from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["deploy_control_jobs_image_only.ps1", "run_control_postdeploy_live_probe.ps1"])
def test_device_test_is_refused_outside_the_daytime_window(name: str) -> None:
    # 実時計で判定するため、実行しては確かめられない。07:15より前と22:30以降は実機を触らない。
    script = (ROOT / "scripts" / name).read_text(encoding="utf-8")

    assert "$outsideNormalWindow = ($minutes -lt (7 * 60 + 15) -or $minutes -ge (22 * 60 + 30))" in script
    assert "if ($outsideNormalWindow -and -not $AllowOutOfWindowLiveProbe) {" in script


def test_live_probe_is_guarded_non_retrying_and_uses_exact_deployed_image() -> None:
    script = (ROOT / "scripts" / "run_control_postdeploy_live_probe.ps1").read_text(
        encoding="utf-8"
    )

    assert "@sha256:[0-9a-f]{64}$" in script
    assert "Assert-NoRunningExecution -JobName $jobName" in script
    assert "Assert-NoRunningExecution -JobName $ProbeJobName" in script
    assert "--image $ImmutableImage" in script
    assert "--command python" in script
    assert "$probeEntrypoint = 'control_job_main.py'" in script
    assert "$null -eq $proof -or $proof['producer_source_revision'] -ne $ExpectedCommit" in script
    assert "--args $probeEntrypoint" in script
    assert "--max-retries 0" in script
    assert "--task-timeout 900" in script
    # 実機を動かす起動は1か所だけ。
    assert script.count("run jobs execute") == 1


def test_live_probe_can_run_only_the_actual_slot23_standby_owner() -> None:
    script = (ROOT / "scripts" / "run_control_postdeploy_live_probe.ps1").read_text(
        encoding="utf-8"
    )

    assert "CLOUD_JOB_SLOT=23,DRY_RUN=false,KP_NET_UNKNOWN_EXIT_ZERO=false" in script
    assert "if ($RunSlot23StandbyRecovery -and -not $AllowOutOfWindowLiveProbe) {" in script
