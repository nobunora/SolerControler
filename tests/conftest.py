"""テスト実行だけに効く設定。"""
from __future__ import annotations

import os

# scikit-learnのOpenMPは全コア分のスレッドを空回りさせて待つ。テストの学習データは小さく、
# 他の処理とコアを取り合うと1件が数分に伸びる(4コア・他の負荷ありで実測132秒→3秒)。
# OpenMPは初回読込み時にこの値を読むため、テストmoduleのimportより前のここで決める。
os.environ.setdefault("OMP_NUM_THREADS", "1")
