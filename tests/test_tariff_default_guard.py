"""電気料金の段階上限の既定値が、本体とデプロイ用スクリプトで一致することを確認する。"""

from pathlib import Path

from app.domain.tariff import DEFAULT_DAY_TIER1_UPPER_KWH, DEFAULT_DAY_TIER2_UPPER_KWH

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_script_tier_defaults_match_python_constants() -> None:
    # PowerShell のデプロイ設定はPythonから import できないため、値の一致だけを検査する。
    text = (ROOT / "scripts" / "deploy_gcp_jobs.ps1").read_text(encoding="utf-8")
    assert f'"NIGHT8_DAY_TIER1_UPPER_KWH={DEFAULT_DAY_TIER1_UPPER_KWH:g}"' in text
    assert f'"NIGHT8_DAY_TIER2_UPPER_KWH={DEFAULT_DAY_TIER2_UPPER_KWH:g}"' in text
