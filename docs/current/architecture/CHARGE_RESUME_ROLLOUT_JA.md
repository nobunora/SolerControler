# 03時充電の監視再開と独立した締切停止

2026-12-05の現行予約アルゴリズムと受付不明復旧は
[条件付き平均と再休止の契約](IMPORT_RECOVERY_AND_NIGHT_CURVES_JA.md)を参照する。
以下の12/04時点の最速値・90%方式は、初回リリースの履歴として残す。

## 目的と範囲

2026-12-04の利用者指示「実装して運用開始、本番テストと詳細報告、モバイル取込みも修正」に基づく。
03時の開始・当日計画・目標SOCを維持し、長いスリープからJobを解放する。
23時移行、予報計算変更、機器SOC設定、23/07の所有権変更は含めない。
本書は設計・手順であり、デプロイ成功の記録ではない。結果はignored artifactsへ別保存する。

```mermaid
flowchart TD
  A[03時 不変の公開計画と実SOC] --> B[既存の充電開始と読戻し]
  B --> C[過去最速値で必要増分90％前を計算]
  C --> D{予約を確認できたか}
  D -->|はい| E[開始実行を終了]
  D -->|失敗・受付不明| F[従来の監視を継続]
  E --> G[Cloud Tasksで同じ03 Jobを再実行]
  G --> H[同じ計画版を取得 充電開始SETなし]
  H --> I[実SOC監視 目標到達で停止・読戻し]
  J[独立したCloud Scheduler 06:45] --> K[計画・DB・SOC取得に依存せず停止確認]
  K --> L[停止開始は06:50未満 外部I/Oは06:55まで]
  M[07時 日中モードは独立]
```

## 責任境界

| 所有者 | 責任 |
|---|---|
| `charge_resume_policy.reserve_time` | 開始実SOCから目標への増分90％の予約時刻。既存predicateで監視締切を検証 |
| `charge_resume_dispatch` | 既存google-auth REST transportで予約を一回要求。task名まで一致した成功だけ終了可。未確認は元Jobで監視継続 |
| `cloud_job._monitor_partial_forced_and_stop` | 既存モード操作と監視。resume_onlyはforcedを発行しない。欠測・時刻・読戻しを維持 |
| `control.run_resume` | 既存content-addressed control_plan_versionsから元の版を取得。DB書込み・lease・terminal状態保存なし |
| 締切専用入口 | 06:45以上06:50未満に既存standby/read-back。計画・天気・キューに依存せず、07時以降に操作しない |

同じ03 Job定義へexecution overrideを渡すため、別の監視イメージは増やさない。
開始・再開・締切確認は別実行だが、同じ03時の所有期間内に閉じる。
重複配送でもforcedは再実行せず、既存のunknown guardとモード読戻しを使う。
独立締切確認は既にstandbyでもmode-onlyの読戻しを行う。

## 過去最速の計測と限界

`python -m scripts.measure_fastest_charge --monitor-log <保存済みログ> --output <artifact>`を使用。
実行IDごとに新鮮な実測時刻を並べ、有限SOC 0〜100％、正の時間差2時間以内、1ポイント以上の増加から最大速度を求める。
別実行同士を差分にしない。CSV経路も既存readerを使うが、出典を区別する。

12/03までの保存済みログは707区間、最速約56.25ポイント／時。JSONへ入力SHA、最速区間、標本数を保存。
過去最速は物理的上限の保証ではない。5分以上の起動余裕を引き、到達不能見込みでも再開は06:40までとする。
開始20％・目標80％なら基準は74％。56.25ポイント／時と余裕300秒では03:52:36が候補。
実際の監視が最後の10％より長くなることを許容し、停止の余裕を優先する。

Cloud Tasks起動API成功はJob完了ではないため、独立した06:45の停止確認を設ける。
専用キューは同時dispatch 1、配送試行1回。通常開始の既存03 retry契約は維持する。
再開・締切入口は通常開始の300秒待機やforcedを行わず、期限を優先する。
全クラウド停止や06:50以降までの配送遅延への絶対的停止保証はない。07時をブロックせず、失敗を成功に読み替えない。

## モバイル取込み

経路：タップ→既存共有スケジュール→POST actual-import→同じexecutionをGET→既存取込みJob／表示公開。
初期bootstrap、履歴の遅延取得、通常の要求数・DB読取りは変更しない。

sessionStorage getterの例外でイベント登録へ到達しない経路を、読取り可能なlocalStorageへの切替で解消。
両方利用不能なら未開始を明示。送信前の保存失敗はPOSTせずボタンを戻す。
受付成功後のexecution保存失敗は同じexecutionの確認を継続し、自動再送しない。
既存の受付不明ロックは解除しない。申告端末固有の原因と、故障注入による再現は区別する。

## 本番手順

1. cleanな固定commitで既存正式preflightの全必須項目を成功させる。
2. 既存runbookで同commitの制御・画面を反映。必須設定往復・復元、browser受入を別確認する。
3. `configure_charge_resume_from_env.ps1 -Stage prepare -StatePath <新規private state> -RateEvidencePath <計測JSON>`で計画を準備。
4. 差分をレビューし、同じStatePathで`-Stage apply -PreflightStatePath <成功gate> -ExpectedControlImage <同commit固定digest>`を一度実行。
5. `-Stage verify`でキュー、06:45 Scheduler、制御環境をnative read-backする。
6. `-Stage probe -PreflightStatePath <成功gate>`を08:00〜21:59 JSTに一度実行。期限切れ03リクエストの配送でOAuth・Job起動・override・exact execution終端を確認。機器I/Oは行わない。
7. 実機試験はcanonical SOC cycle probeを使用。その短い試験と、翌03時の実際のhandoff・目標停止・06:45確認は別受入項目。

専用wrapperの理由：既存image-only wrapperにqueue/IAM/Scheduler作成機能がないため。
`.env`、private state、同commit preflight、固定digest、受付不明時の再送禁止を維持する。
running／failedのapplyやprobeは再実行せず、同じtask・executionをread-only照合する。

仕様：[Cloud Tasksの遅延・重複](https://docs.cloud.google.com/tasks/docs/common-pitfalls)、
[queue単位IAM](https://docs.cloud.google.com/tasks/docs/secure-queue-configuration)、
[SchedulerのOAuth・body file](https://docs.cloud.google.com/sdk/gcloud/reference/scheduler/jobs/create/http)。
