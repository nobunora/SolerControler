"""テスト実行だけに効く設定。"""
from __future__ import annotations

import os

# scikit-learnのOpenMPは全コア分のスレッドを空回りさせて待つ。テストの学習データは小さく、
# 他の処理とコアを取り合うと1件が数分に伸びる(4コア・他の負荷ありで実測132秒→3秒)。
# OpenMPは初回読込み時にこの値を読むため、テストmoduleのimportより前のここで決める。
os.environ.setdefault("OMP_NUM_THREADS", "1")

from pathlib import Path  # noqa: E402

from app.configuration.environment import load_dotenv_if_present  # noqa: E402

# 手元の.env(本番の接続先と資格情報)をテストへ入れない。入ると、以後のテストが本番の値で動き、
# 結果が実行順と.envの有無で変わる。各moduleは関数を直接importするため、既定のパスだけを替える。
load_dotenv_if_present.__defaults__ = (Path(__file__).with_name("dotenv-is-not-read-in-tests"),)


def _drop_inherited_production_settings(path: Path) -> None:
    """配備前ゲートは.envを環境変数へ入れてからpytestを起動する。その名前の変数を外して始める。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, _ = line.strip().partition("=")
        if separator and not name.startswith("#"):
            os.environ.pop(name.strip(), None)


_drop_inherited_production_settings(Path(__file__).parents[1] / ".env")
