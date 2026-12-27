"""電気料金の段階上限の既定値が、本体とジョブ定義一覧で一致することを確認する。"""

import json
from pathlib import Path

from app.domain.tariff import DEFAULT_DAY_TIER1_UPPER_KWH, DEFAULT_DAY_TIER2_UPPER_KWH

ROOT = Path(__file__).resolve().parents[1]


def test_job_manifest_tier_values_match_python_constants() -> None:
    # 本番ジョブの環境変数の定義元はJSONの一覧なので、値の一致を検査する。
    manifest = json.loads((ROOT / "scripts" / "separated_job_manifest.json").read_text(encoding="utf-8"))
    common = manifest["common_environment"]
    assert common["NIGHT8_DAY_TIER1_UPPER_KWH"] == f"{DEFAULT_DAY_TIER1_UPPER_KWH:g}"
    assert common["NIGHT8_DAY_TIER2_UPPER_KWH"] == f"{DEFAULT_DAY_TIER2_UPPER_KWH:g}"
    # ジョブ個別の指定は共通値を上書きするため、あれば同じ値でなければならない。
    for job in manifest["jobs"]:
        own = job.get("environment", {})
        for key in ("NIGHT8_DAY_TIER1_UPPER_KWH", "NIGHT8_DAY_TIER2_UPPER_KWH"):
            assert own.get(key, common[key]) == common[key], f"{job['name']}: {key}"
