"""Snapshots shaped like `gcloud ... list --format json`, built from the tracked manifest."""
from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# 一覧の ${NAME} を解決するための架空の.env。実際の識別子は使わない。
ENV = {
    "GCP_PROJECT_ID": "test-project", "GCP_REGION": "test-region", "GCP_SCHEDULER_REGION": "test-region",
    "GCP_RUNNER_REPOSITORY": "repo", "GCP_RUNNER_IMAGE_NAME": "runner",
    "GCP_RUN_SERVICE_ACCOUNT": "runtime@example.invalid",
    "FIRESTORE_PROJECT_ID": "test-project", "FIRESTORE_DATABASE_ID": "(default)",
    "NIGHT_PLAN_ARCHIVE_GCS_PREFIX": "gs://private-bucket/plans", "SHEETS_SPREADSHEET_ID": "private-sheet",
    "SHEETS_SHARE_EMAIL": "private-share@example.invalid", "DRIVE_BACKUP_FOLDER_ID": "private-folder",
    "KP_MONITOR_USERNAME_SECRET": "user-secret", "KP_MONITOR_PASSWORD_SECRET": "password-secret",
    "KP_SOC_API_CREDENTIALS_SECRET": "soc-secret",
}
IDENTIFIERS = ("test-project", "private-", "example.invalid", "user-secret", "password-secret", "soc-secret")


def job_manifest() -> dict:
    return json.loads((ROOT / "scripts" / "separated_job_manifest.json").read_text(encoding="utf-8"))


def _expand(value: str) -> str:
    for key, resolved in ENV.items():
        value = value.replace("${" + key + "}", resolved)
    assert "${" not in value
    return value


def manifest_snapshot() -> dict:
    manifest = job_manifest()
    jobs = []
    for job in manifest["jobs"]:
        environment = {**manifest["common_environment"], **job.get("environment", {}), "PLAN_IMAGE_DIGEST": "sha256:x"}
        secrets = {**manifest["secret_environment"], **job.get("secret_environment", {})}
        container = {
            "image": f"test-region-docker.pkg.dev/test-project/repo/runner-{job['image_role']}@sha256:{'a' * 64}",
            "command": job["command"],
            "args": job["args"],
            "resources": {"limits": {"memory": job["memory"], "cpu": job["cpu"]}},
            "env": [{"name": key, "value": _expand(value)} for key, value in environment.items()]
            + [{"name": key, "valueFrom": {"secretKeyRef": {"name": ENV[source], "key": "latest"}}}
               for key, source in secrets.items()],
        }
        task = {"containers": [container], "timeoutSeconds": str(job["task_timeout_seconds"]),
                "maxRetries": job["max_retries"]}
        jobs.append({"metadata": {"name": job["name"]},
                     "spec": {"template": {"spec": {"taskCount": job["task_count"],
                                                    "template": {"spec": task}}}}})
    schedulers = []
    for item in manifest["schedulers"]:
        retry = item["retry"]
        target = {"uri": f"https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/{item['target_job']}:run",
                  "httpMethod": item["http_method"], "oauthToken": {"serviceAccountEmail": "private-scheduler@example.invalid"}}
        if item["has_body"]:
            target["body"] = "e30="
        schedulers.append({
            "name": f"parent/jobs/{item['name']}", "schedule": item["schedule"], "timeZone": item["time_zone"],
            "state": item["state"], "attemptDeadline": item["attempt_deadline"], "httpTarget": target,
            "retryConfig": {"maxRetryDuration": retry["max_retry_duration"], "minBackoffDuration": retry["min_backoff"],
                            "maxBackoffDuration": retry["max_backoff"], "maxDoublings": retry["max_doublings"]},
        })
    return {"jobs": jobs, "schedulers": schedulers}


def find_job(snapshot: dict, name: str) -> dict:
    return next(job for job in snapshot["jobs"] if job["metadata"]["name"] == name)


def task_spec(snapshot: dict, name: str) -> dict:
    return find_job(snapshot, name)["spec"]["template"]["spec"]["template"]["spec"]


def find_scheduler(snapshot: dict, name: str) -> dict:
    return next(item for item in snapshot["schedulers"] if item["name"].endswith("/" + name))
