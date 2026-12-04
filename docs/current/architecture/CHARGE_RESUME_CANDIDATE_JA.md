# 03時充電開始・必要充電増分90％付近で監視再開する候補の検証

本書は独立候補の検証記録。後続の本番接続設計は[監視再開の運用設計](CHARGE_RESUME_ROLLOUT_JA.md)を参照。
候補の時刻計算は現在[charge_resume_policy.py](../../../app/runtime/charge_resume_policy.py)へ移した。

## Result

**PASS：独立した候補モジュールと対象回帰207件。INCONCLUSIVE：本番での引継ぎ・停止保証・実費削減。**

利用者指示は「必要充電量の90％でよい。最低限必要な修正箇所を特定し、検証用の小さなモジュールを作り、テストして詳細報告」。03時の開始時刻・計画・目標SOCを維持し、長いスリープだけをJobの外へ出す候補を検証した。23時移行は対象外。

調査基準HEADは `e84a8cc0cd8bf32d1c05e57e8c75d4c53c89b0f0`。アプリ経路・本番Job・実機は変更していない。既存のAGENTS.md、README.mdなどの未コミット変更を保持した。

## 最低限必要な本番修正箇所

| 箇所 | 現状 | 接続時に必要な変更 |
|---|---|---|
| [cloud_job.py](../../../app/runtime/cloud_job.py) `_monitor_partial_forced_and_stop`:230–379 | 287付近でforced開始、332付近からSOC監視、到達／欠測連続／締切でstandby | 開始と監視を分離する。再開入口からforcedを再実行しない。既存の目標0・既達時のforced→standby契約、単発欠測の継続、読戻しを維持 |
| [control.py](../../../app/separated_runtime/control.py) `run_slot`:29–64、`main`:67以降 | 03時に検証済み計画を取得して一体の監視入口を呼ぶ | 通常開始と監視再開の入口を区別。再開は採用した同じ計画版を使用。23/07のDB非依存を維持 |
| 予約アダプタ：新規の小さな境界 | 未実装 | 必要時刻への起動予約と受付不明の扱い。予約等が未確認なら既存の監視を継続。起動受理と実行成功を区別 |
| Job定義・権限・独立復旧経路 | 今回未変更 | 再開専用Job、期限内の復旧確認、重複実行の扱いを定義。具体的な変更行は次の限定調査が必要 |

[forced_charge_monitor.py](../../../app/runtime/forced_charge_monitor.py) の充電速度推定は入力として利用できるが、その推定式や予報計算を変更する必要はない。既存の推定速度上限は推定値のclampであり、機器がそれを超えない物理的保証ではない。

**保護契約とのギャップ：** [保護領域規約](../agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md)は03時の制御へDB・lease・owner・cross-slot hand-off・terminal-state保存を戻すことを禁止している。前案の「状態保存」をそのまま本番へ追加してはいけない。今回の状態はプロセス内の候補判断だけで、永続化も接続もしていない。実装接続時には、計画の固定方法・同じ03時内の再開・排他性がどの契約を意図的に置換するかを明示する。07時処理へ依存は追加しない。

## 作成したモジュールと責任

[charge_resume_policy.py](../../../app/runtime/charge_resume_policy.py) は標準ライブラリと既存の時刻判定だけを使用する約140行の候補判断処理。

| 関数 | 入力・出力と責任 |
|---|---|
| `reserve_time` | 開始時刻、実SOC、目標、計画版、速度、起動余裕、監視締切→再開予約候補。必要増分の90％を計算。待機メリットがない場合はNoneで従来監視継続 |
| `handoff_action` | 開始読戻し・予約・計画固定・復旧経路の確認結果→終了可／従来監視継続／照合。すべてconfirmedのときだけ終了可 |
| `resume_step` | 元の目標、時刻、新鮮さ検証済みSOC、確認済み充電モード、排他確認、連続欠測状態→監視継続／停止要求／期限切れ／照合。充電開始という出力を持たない |
| `confirm_stop` | 停止要求と読戻し→停止確認済み状態。停止要求だけで成功にしない |

クラウド通信、機器通信、DB、環境設定書換え、実時間スリープはない。SOCの鮮度検証、排他取得、計画の完全なSHA照合は実アダプタ側の責任で、今回の候補は確認結果を入力として受け取るだけ。これらの実装まで検証したとは扱わない。

## Expected / Observed

```mermaid
flowchart LR
  A[03時 既存計画と実SOC] --> B[再開時刻を計算]
  B --> C[予約・計画固定・復旧を確認]
  C --> D[既存の充電開始と読戻し]
  D --> E{全確認が成功したか}
  E -->|はい| F[開始Job終了]
  E -->|予約等が未確認| G[従来の監視を継続]
  E -->|開始結果不明| H[読戻しで照合]
  F --> I[再開Job 実SOC監視と停止のみ]
```

開始20％、目標80％なら必要増分60ポイント。再開基準SOCは `20 + 0.9 × 60 = 74％`。目標を72％や74％へ変更しない。

速度30ポイント／時・起動余裕300秒を仮定すると、再開候補は04:43。速度50なら03:59:48。余裕300秒はテスト用の明示仮定で、本番の安全値を確定したものではない。

予測完了が締切を越える場合も、再開は監視締切より余裕分だけ前にする。目標0・既達・充電残量が小さい場合は長い中断を行わず、既存経路へ残す。

## Checks performed

環境：Python 3.14.7、Ruff 0.16.8、mypy 2.3.1、Import Linter 2.15、pytest 8.4.2。本番インタプリタでの受入を意味しない。

テスト前にcode-quality-auditを適用し、QUALITY_GATE_JA.mdとpre_release_local.ps1の必須静的チェックを実行した。

| 検査 | 結果 |
|---|---|
| `pre_release_local.ps1 -CheckPrerequisites` | PASS。リリース合格ではない |
| `python -m ruff check .` | PASS。formatter不使用 |
| `lint-imports` | 3契約維持、0破損 |
| `python -m mypy app scripts --no-incremental` | 262ファイル成功。最終局所修正後も候補モジュールを再検査して成功 |
| 全tracked JSのOxlint／node --check | 終了0。既存dashboard.js:383の空spread fallback警告1件。今回未変更と確認し、調査対象外のため修正せず |
| 既存起動入口のcompileall | PASS |
| `security_check.py` | PASS |
| 最終対象pytest | **207 passed、失敗0、skip0、7.08秒** |
| `git diff --check` | PASS |

最終pytest内訳：

| ファイル | 成功件数 |
|---|---:|
| [test_charge_resume_candidate.py](../../../tests/test_charge_resume_candidate.py) | 134 |
| test_cloud_job_runner.py | 33 |
| test_separated_runtime.py | 33 |
| test_night_soc_protected_contract.py | 7 |

134件には確認状態4種類の3値組合せ81件を含む。別に1テスト内で開始SOC・目標SOC・速度の有効165組を走査した。165件をpytest件数へ加算していない。既存監視との比較3件は、通常到達・一時欠測回復・3回連続欠測について、fake機器のforced→standby操作列と候補判断の対応を比較した。実時間や読み取り回数の完全同値比較ではない。

再現コマンド：

```powershell
python -m pytest -q --capture=sys tests/test_charge_resume_candidate.py tests/test_cloud_job_runner.py tests/test_separated_runtime.py tests/test_night_soc_protected_contract.py
```

全体pytest・Node動作テストを含むリリースゲートは未実施。今回の独立した候補と近傍回帰に範囲を限定した。正式リリース前には全体ゲートが別途必要。

## Failure evidence と修正履歴

1. 初期候補と既存回帰197件は成功。
2. 締切の取得を既存helperへ寄せた際、`seconds_until_control_cutoff`を監視終了06:45までの時間と誤認。実際は外部I/O終了06:55までのため、204件中6件が失敗、198件成功。到達不能ケースの予約が06:50になったこと等を検出した。本番コードの障害ではなく候補内の誤り。
3. 監視締切を入力として受け、既存の`must_stop_forced_monitoring`が境界直前false／境界でtrueであることを検証する形へ修正。06:44／06:50／06:55を締切として渡す3件を追加して拒否を確認。最終207件すべて成功。

機械可読の結果・中間失敗要約はローカルの`artifacts/night-charge-03-candidate/validation.safe.json`、最終JUnitは同じディレクトリの`pytest.xml`に保存。ignored artifactを強制追加しない。

## 検証で分かった限界

**平均速度から90％時刻を計算するだけでは目標超過を保証できない。** テスト例では30ポイント／時を仮定した04:43再開に対し、実際が50なら目標80％へ04:12に達する。31分の差が発生することを、正常扱いせず制約としてテストした。

速い側の速度と起動余裕を使えば前倒しできるが、機器の実際の上限速度、配送・起動・SOC取得時間を検証する必要がある。単なる定時停止も目標SOCの厳密な上限保証ではない。外部Jobへの分離は、その間の実SOC観測がなくなる意図的な挙動変更である。

重複・手動モード変更・別計画は照合要求を返すところまで検証。実際の同時実行排他、停止結果不明後の照合、プロセス障害後の復旧は未実装。予約成功後にJob実行が失敗するケースを、boolean入力の組合せ試験だけで解決済みとしない。

## CodebaseMemory queries / Additional files read

索引 `solar-resilience-release-20261118`、ready、8942 nodes／36730 edges、2026-12-03のソース地図を使用。既存アプリソースは変更なし。

- `_monitor_partial_forced_and_stop`の定義検索。
- `forced_charge_monitor.py`のsymbol検索。
- 既存監視入口の直接CALLSを1 hop、14件で確認。機器port、時刻判定、SOC推定、監査出口をsourceで照合した。
- 終了後daemonはnot running。常駐監視や自動索引は起動していない。新しい候補モジュールは未索引。

追加アプリソース読取りはcloud_job.pyの監視範囲、forced_charge_monitor.py、separated_runtime/control.pyの3本。直接関連する既存テスト、必須gateの設定・運用文書も確認。設定キーの一点検索で`ADJUST03_MAX_CONSECUTIVE_SOC_FAILURES`を確認した。

## Files modified / Recommended next action

追加：候補モジュール、134件のテスト、本書。既存の本番アプリは変更なし。

最小の次作業は、実際の充電速度上限と起動遅延を根拠付け、保護契約を維持または明示置換できる「同一計画版の引継ぎ・二重実行・復旧」の予約アダプタ契約を一つに固定すること。その後に限り、本番関数を分離する。今回のPASSだけで本番接続・機器操作・デプロイへ進めない。
