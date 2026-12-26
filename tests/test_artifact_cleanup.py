from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from app.backup.artifacts import CleanupCandidate, collect_cleanup_candidates, delete_candidates


def _touch(path: Path, *, age_days: int, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    ts = (now - timedelta(days=age_days)).timestamp()
    os.utime(path, (ts, ts))


def test_cleanup_keeps_replay_inputs_but_flags_generated_outputs(tmp_path: Path) -> None:
    now = datetime(2026, 7, 11, 12, 0, 0)
    artifacts = tmp_path / "artifacts"
    replay = artifacts / "replay" / "20260621-000000-000-20260701-010101"

    _touch(replay / "replay.db", age_days=40, now=now)
    _touch(replay / "night_charge_plan.json", age_days=40, now=now)
    _touch(replay / "20260701-010101" / "csv" / "infoMeasureMulti30Min_EU_TEST_GATEWAY_202607.csv", age_days=40, now=now)
    _touch(replay / "20260701-010101" / "kpnet_summary.json", age_days=40, now=now)

    candidates = collect_cleanup_candidates(artifacts, now=now)
    rels = {item.path.relative_to(artifacts).as_posix(): item.reason for item in candidates}

    assert rels["replay/20260621-000000-000-20260701-010101/replay.db"] == "regenerable_replay_output"
    assert rels["replay/20260621-000000-000-20260701-010101/night_charge_plan.json"] == "regenerable_replay_output"
    assert "replay/20260621-000000-000-20260701-010101/20260701-010101/csv/infoMeasureMulti30Min_EU_TEST_GATEWAY_202607.csv" not in rels
    assert "replay/20260621-000000-000-20260701-010101/20260701-010101/kpnet_summary.json" not in rels


def test_cleanup_flags_old_png_and_cloud_pull(tmp_path: Path) -> None:
    now = datetime(2026, 7, 11, 12, 0, 0)
    artifacts = tmp_path / "artifacts"
    _touch(artifacts / "dashboard_old.png", age_days=20, now=now)
    _touch(artifacts / "cloud_pull.db", age_days=20, now=now)
    _touch(artifacts / "night_charge_plan.json", age_days=20, now=now)

    candidates = collect_cleanup_candidates(artifacts, now=now)
    rels = {item.path.relative_to(artifacts).as_posix(): item.reason for item in candidates}

    assert rels["dashboard_old.png"] == "regenerable_png"
    assert rels["cloud_pull.db"] == "temporary_cloud_pull"
    assert "night_charge_plan.json" not in rels


def test_cleanup_never_selects_keys_and_credentials(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0)
    artifacts = tmp_path / "artifacts"
    # 鍵フォルダー内のQR画像は、古いPNGでも候補にしない。
    _touch(artifacts / "analysis" / "iphone_soc_proxy" / "SOC-Diagnostic-QR.png", age_days=80, now=now)
    _touch(artifacts / "private" / "old.png", age_days=80, now=now)
    _touch(artifacts / "analysis" / "old_screenshot.png", age_days=80, now=now)

    candidates = collect_cleanup_candidates(artifacts, now=now)
    rels = {item.path.relative_to(artifacts).as_posix() for item in candidates}

    assert rels == {"analysis/old_screenshot.png"}


def test_cleanup_skips_a_folder_that_holds_the_do_not_delete_marker(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0)
    artifacts = tmp_path / "artifacts"
    _touch(artifacts / "kept" / "DO_NOT_DELETE.txt", age_days=80, now=now)
    _touch(artifacts / "kept" / "nested" / "old.png", age_days=80, now=now)
    _touch(artifacts / "other" / "old.png", age_days=80, now=now)

    candidates = collect_cleanup_candidates(artifacts, now=now)
    rels = {item.path.relative_to(artifacts).as_posix() for item in candidates}

    assert rels == {"other/old.png"}


def test_delete_skips_protected_files_even_when_listed(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0)
    artifacts = tmp_path / "artifacts"
    key = artifacts / "private" / "service.drive-key.json"
    other = artifacts / "other" / "old.png"
    _touch(key, age_days=80, now=now)
    _touch(other, age_days=80, now=now)
    listed = [
        CleanupCandidate(path=key, reason="manual", size_bytes=1),
        CleanupCandidate(path=other, reason="manual", size_bytes=1),
    ]

    count, _ = delete_candidates(listed, artifacts_dir=artifacts)

    assert count == 1
    assert key.exists()
    assert not other.exists()
