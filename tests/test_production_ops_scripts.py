"""運用スクリプト(失敗通知、予定の起動権限)の契約。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

JOBS = (
    "solar-forecast-daily",
    "solar-battery-23",
    "solar-battery-03",
    "solar-battery-07",
    "solar-actual-import",
    "solar-drive-backup",
)
SCHEDULERS = (
    "solar-forecast-daily-0230",
    "solar-battery-run-23",
    "solar-battery-run-03",
    "solar-battery-run-07",
    "solar-charge-deadline",
    "solar-drive-backup-daily",
)


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_failure_alerts_cover_every_job_and_scheduler() -> None:
    script = _read("scripts/setup_failure_alerts_from_env.ps1")

    for name in JOBS + SCHEDULERS:
        assert f"'{name}'" in script
    # 実行の失敗と、実行が作られない起動失敗の両方を拾う。
    assert 'protoPayload.methodName="/Jobs.RunJob"' in script
    assert "google.cloud.scheduler.logging.AttemptFinished" in script
    assert "notificationRateLimit" in script


def test_failure_alerts_read_recipient_from_env_and_only_notify() -> None:
    script = _read("scripts/setup_failure_alerts_from_env.ps1")

    assert "Get-RequiredProductionEnv 'ALERT_NOTIFICATION_EMAIL'" in script
    assert "ALERT_NOTIFICATION_EMAIL=\n" in _read(".env.example")
    assert "@gmail" not in script
    # ジョブや予定を変更する命令を持たない。
    for forbidden in ("'run', 'jobs'", "'scheduler', 'jobs'", "services enable", "'delete'"):
        assert forbidden not in script


def test_failure_alerts_validate_only_returns_before_any_change() -> None:
    script = _read("scripts/setup_failure_alerts_from_env.ps1")

    assert "[switch]$ValidateOnly" in script
    stop = script.index("Failure alert validation passed. No mutation was performed.")
    assert stop < script.index("Invoke-CloudChange 'create_channel'")
    assert stop < script.index("Invoke-CloudChange \"create_")
    # 再実行で増やさないため、表示名で既存の設定を探す。
    assert "Find-ByDisplayName" in script
