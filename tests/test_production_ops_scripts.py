"""運用スクリプト(失敗通知、予定の起動権限)の契約。"""

from pathlib import Path
import re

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

    # 実績取込みは専用の条件、それ以外は共通の一覧で見る。
    for name in JOBS + SCHEDULERS:
        if name != "solar-actual-import":
            assert f"'{name}'" in script
    assert 'job_name="solar-actual-import",result="failed"' in script
    # 実行の失敗と、実行が作られない起動失敗の両方を拾う。
    assert 'protoPayload.methodName="/Jobs.RunJob"' in script
    assert "google.cloud.scheduler.logging.AttemptFinished" in script
    assert "notificationRateLimit" in script


def test_actual_import_is_alerted_only_when_not_recovered() -> None:
    script = _read("scripts/setup_failure_alerts_from_env.ps1")

    # 失敗のたびに知らせる共通ポリシーには、実績取込みを含めない。
    generic = script[script.index("$jobNames = @(") : script.index("$schedulerNames = @(")]
    assert "solar-actual-import" not in generic
    assert script.count("name = 'solar-controller-actual-import-unrecovered'") == 1
    assert 'job_name="solar-actual-import",result="failed"' in script
    # 回復は、直近の実績を取り直す予測ジョブの成功だけ。取込みは実績がまだなくても正常終了する。
    recovered = script[script.index("$recovered = ") : script.index("$lastFailure = ")]
    assert 'job_name="solar-forecast-daily",result="succeeded"' in recovered
    assert script.count('result="succeeded"') == 1
    assert "solar-actual-import" not in recovered
    assert "unless ($lastRecovery >= $lastFailure)" in script
    # 02:00 JSTに判定し、01:30より前の失敗だけを対象にする。遡りは25時間以内。
    assert "floor((vector(time()) - 61200) / 86400) * 86400 + 59400" in script
    assert "[1490m:5m]" in script
    # 回復の通知は送らず、ログ型専用の間隔制限は付けない。
    metric_strategy = next(line for line in script.splitlines() if "notificationPrompts = @('OPENED')" in line)
    assert "notificationRateLimit" not in metric_strategy
    assert "notificationRateLimit = @{ period = $notificationPeriod }" in script


def test_failure_alert_policy_names_are_unique_and_stable() -> None:
    script = _read("scripts/setup_failure_alerts_from_env.ps1")

    names = [line.split("'")[1] for line in script.splitlines() if line.strip().startswith("name = 'solar-")]
    assert names == [
        "solar-controller-job-execution-failed",
        "solar-controller-scheduler-attempt-failed",
        "solar-controller-drive-backup-rebuilt",
        "solar-controller-actual-import-unrecovered",
    ]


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


def test_scheduler_access_check_covers_six_schedulers_and_roles() -> None:
    script = _read("scripts/check_scheduler_job_access_from_env.ps1")

    for name in SCHEDULERS:
        assert f"scheduler = '{name}'" in script
    # 06:45 の予定は上書き指定で起動するため、別の権限が要る。
    deadline = next(line for line in script.splitlines() if "scheduler = 'solar-charge-deadline'" in line)
    assert "job = 'solar-battery-03'" in deadline
    assert "role = 'roles/run.jobsExecutorWithOverrides'" in deadline
    assert script.count("role = 'roles/run.invoker'") == 5


def test_drive_backup_scheduler_access_uses_the_shared_check() -> None:
    script = _read("scripts/check_scheduler_job_access_from_env.ps1")

    # Driveバックアップ専用の修復スクリプトは廃止し、まとめて確認する命令が担う。
    assert not (ROOT / "scripts" / "repair_drive_backup_scheduler_access_from_env.ps1").exists()
    drive = next(line for line in script.splitlines() if "scheduler = 'solar-drive-backup-daily'" in line)
    assert "job = 'solar-drive-backup'" in drive
    assert "role = 'roles/run.invoker'" in drive
    assert "get-iam-policy" in script


def test_scheduler_access_repair_is_opt_in_scoped_and_verified() -> None:
    script = _read("scripts/check_scheduler_job_access_from_env.ps1")

    assert "$apply = $Repair -and -not $ValidateOnly" in script
    assert script.count("add-iam-policy-binding") == 1
    grant = script.index("add-iam-policy-binding")
    assert "if ($apply -and $check.reason -eq 'binding_missing')" in script[:grant]
    # 想定外の呼び出し先と身元は、権限を付ける前に外す。
    assert script.index("unexpected_target") < grant
    assert script.index("unexpected_service_account") < grant
    # 付与後に読み直し、記録には識別子を残さない。
    assert "$check = Test-SchedulerAccess $target" in script[grant:]
    record = script[script.index("$results += [ordered]@{") : script.index("$failed = @(")]
    assert "member" not in record and "$projectId" not in record
    assert "artifacts/deployment_state" in record


def test_failure_alerts_accept_an_empty_read_response() -> None:
    # 該当ログ0件の応答は項目を持たない。項目名の一覧を引く書き方はStrictModeで止まる。
    script = _read("scripts/setup_failure_alerts_from_env.ps1")
    assert "PSObject.Properties.Name" not in script
    assert "$response.PSObject.Properties['entries']" in script


def test_failure_alert_readback_does_not_go_through_the_cloud_cli() -> None:
    # CLIの出力では日本語の説明文が「?」になり、作成直後の照合が失敗した(2026-12-27)。
    script = _read("scripts/setup_failure_alerts_from_env.ps1")
    assert "Read-CloudJson @('monitoring', 'policies', 'list')" not in script
    assert script.count("Find-ByDisplayName (Read-AlertPolicies)") == 1
    assert "$policies = Read-AlertPolicies" in script


def test_drive_backup_repin_changes_only_the_image_and_is_opt_in() -> None:
    # 予測だけの反映がバックアップ用Jobを変えなかったため、修正が届かなかった(2026-12-27)。
    script = _read("scripts/repin_drive_backup_image_from_env.ps1")
    plan_exit = script.index("Rerun with -Apply to change it.")
    update = script.index("run jobs update $targetJob")
    assert plan_exit < update
    assert script.count("run jobs update") == 1
    assert "--image $sourceImage --quiet" in script
    for forbidden in ("--command", "--args", "--memory", "--set-env-vars", "--update-env-vars", "--set-secrets",
                      "jobs execute", "jobs delete", "scheduler"):
        assert forbidden not in script
    # 検証済みの記録と一致するimageだけを使い、実行中は替えず、読み戻して確かめる。
    assert "PLAN_IMAGE_DIGEST" in script and "PLAN_SOURCE_REVISION" in script
    assert script.index("completionTime") < update
    assert "Rerun after it ends." in script
    assert script.index("Get-ComparableSpec $before") > update


def test_storage_policies_never_unindex_a_queried_field_and_are_opt_in() -> None:
    script = _read("scripts/apply_storage_policies_from_env.ps1")
    fields = re.findall(r"^    '([a-z_]+)/([a-z_]+)',?$", script, re.MULTILINE)
    assert len(fields) == 6
    sources = [path.read_text(encoding="utf-8") for folder in ("app", "scripts") for path in (ROOT / folder).rglob("*.py")]
    queried = {name for text in sources
               for name in re.findall(r"(?:\.where\(|\.order_by\(|FieldFilter\()\s*[\"']([A-Za-z_]+)", text)}
    assert {"date", "ts", "recorded_at", "target_date"} <= queried
    assert not {name for _, name in fields} & queried
    # 既定は読み取りだけ。変更は計画を表示して戻る行より後にしかない。
    plan_exit = script.index("No production resource was changed.")
    assert script.index("Invoke-CloudChange $field") > plan_exit
    assert script.index("'set-cleanup-policies'") > plan_exit
    assert "$keepVersions = 5" in script
    for forbidden in ("documents delete", "images delete", "storage rm", "databases delete"):
        assert forbidden not in script
