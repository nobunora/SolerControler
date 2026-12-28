"""運用スクリプト(失敗通知、予定の起動権限)の契約。"""

from pathlib import Path
import json
import re
import shutil
import subprocess

import pytest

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


def test_index_exemptions_never_cover_a_queried_field_and_are_opt_in() -> None:
    script = _read("scripts/apply_firestore_index_exemptions_from_env.ps1")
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
    for forbidden in ("documents delete", "images delete", "storage rm", "databases delete"):
        assert forbidden not in script


def _run_image_cleanup(tmp_path: Path, job_images: list[str], *arguments: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("production_env.ps1", "cleanup_container_images_from_env.ps1"):
        shutil.copy(ROOT / "scripts" / name, scripts / name)
    (tmp_path / ".env").write_text("GCP_PROJECT_ID=p\nGCP_REGION=r\nGCP_RUNNER_REPOSITORY=runners\nGCP_DASHBOARD_REPOSITORY=webs\n", encoding="utf-8")

    def container(image: str) -> dict:
        return {"spec": {"containers": [{"image": image}]}}

    def versions(package: str, digests: str) -> list[dict]:
        return [{"package": package, "version": "sha256:" + digit * 64, "createTime": f"2026-12-{day:02d}T00:00:00Z"}
                for day, digit in enumerate(digests, 1)]

    web = "r-docker.pkg.dev/p/webs/web"
    answers = {
        "run jobs list": [{"spec": {"template": {"spec": {"template": container(image)}}}} for image in job_images],
        "run services list": [{"spec": {"template": container(f"{web}@sha256:{'3' * 64}")},
                               "status": {"traffic": [{"revisionName": "web-1"}]}}],
        "run revisions describe": container(f"{web}@sha256:{'2' * 64}"),
        "runners": versions("r-docker.pkg.dev/p/runners/planner", "1234"),
        "webs": versions(web, "123"),
    }
    (tmp_path / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
    (scripts / "gcloud.ps1").write_text("""$line = $args -join ' '
$answers = Get-Content -Raw "$PSScriptRoot/../answers.json" | ConvertFrom-Json -AsHashtable
$global:LASTEXITCODE = 0
if ($line -match 'images delete') { Add-Content "$PSScriptRoot/../deleted.txt" $args[4]; return }
$key = if ($line -match 'images list .*/(runners|webs) ') { $Matches[1] } else { $args[0..2] -join ' ' }
ConvertTo-Json -Depth 20 -InputObject $answers[$key]
""", encoding="utf-8")
    result = subprocess.run(["pwsh", "-NoProfile", "-File", str(scripts / "cleanup_container_images_from_env.ps1"), *arguments],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=120)
    deleted = tmp_path / "deleted.txt"
    return result, deleted.read_text(encoding="utf-8").split() if deleted.exists() else []


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 is unavailable")
def test_image_cleanup_keeps_images_in_use_and_only_the_newest_version(tmp_path: Path) -> None:
    planner = "r-docker.pkg.dev/p/runners/planner"
    # 使用中の2は最新の4より古い(新しいbuildの後で反映に失敗した状態)。日数や版数だけの規則では消えてしまう。
    in_use = [f"{planner}@sha256:{'2' * 64}"]
    (tmp_path / "plan").mkdir()
    planned, deleted = _run_image_cleanup(tmp_path / "plan", in_use)
    assert planned.returncode == 0 and deleted == [], planned.stdout + planned.stderr
    assert "No production resource was changed." in planned.stdout

    (tmp_path / "apply").mkdir()
    applied, deleted = _run_image_cleanup(tmp_path / "apply", in_use, "-Apply")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    # 画面は、設定中の3と配信中の2を残す。
    assert sorted(deleted) == sorted([f"{planner}@sha256:{digit * 64}" for digit in "13"] + [f"r-docker.pkg.dev/p/webs/web@sha256:{'1' * 64}"])

    (tmp_path / "tag").mkdir()
    refused, deleted = _run_image_cleanup(tmp_path / "tag", [f"{planner}:latest"], "-Apply")
    assert refused.returncode != 0 and deleted == []


def test_deployment_cleans_images_only_after_success_and_never_fails_for_it() -> None:
    script = _read("scripts/deploy_production_from_env.ps1")
    helper = script[script.index("function Invoke-ImageCleanup"):script.index("if ($DeploymentScope -eq 'forecast') {")]
    assert "catch" in helper and "Write-Warning" in helper and "throw" not in helper
    assert script.rindex("Invoke-ImageCleanup") > script.index("$state.status = 'complete'")
    assert script.index("deploy_separated_forecast_from_env.ps1") < script.index("    Invoke-ImageCleanup\n    return")
