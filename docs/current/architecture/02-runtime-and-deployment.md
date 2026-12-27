# Runtime and Deployment

## 実行コンテナ

```mermaid
flowchart TB
    scheduler[Cloud Scheduler / JST] --> job23[Cloud Run Job: 23]
    scheduler --> job03[Cloud Run Job: 03]
    scheduler --> job07[Cloud Run Job: 07]
    scheduler --> forecast[Cloud Run Job: forecast]
    forecast --> planner[planner_job_main.py]
    job23 --> runner[control_job_main.py]
    job03 --> runner
    job07 --> runner
    dashboard[Cloud Run Service] --> server[dashboard_server.py]
```

夜間の時刻の正本は `app/runtime/night_soc_time_contract.py` です。Job と Scheduler の定義は `scripts/separated_job_manifest.json` にまとめ、時刻がこの正本と一致することをテストで確認します。現在は予測が `30 1 * * *`、03スロットが `0 2 * * *`、日中復帰が `0 7 * * *`、待機切替が `0 23 * * *` です。「03」はスロットの名前で、起動時刻ではありません。

| スロット | 責務 | 外部取得・保存 |
| --- | --- | --- |
| 23 | 蓄電池を待機モードへ寄せる | 外部取得・予測はしない |
| 03 | CSV・予報取得、計画再生成、必要時の強制充電、DB反映、任意のSheets/Drive出力 | このスロットに集約 |
| 07 | 日中向けグリーンモードへ切替 | 設定操作のみ |

## デプロイ境界

- 計算コンテナ(予測・実績取込み・Driveバックアップ): `Dockerfile.planner`
- 制御コンテナ(23/03/07・設定往復): `Dockerfile.control`
- 画面コンテナ: `Dockerfile.web`
- ビルド: 全体は `cloudbuild.separated.yaml`、計算限定は `cloudbuild.planner.yaml`、画面限定は `cloudbuild.web.yaml`
- Job/Scheduler定義: `scripts/separated_job_manifest.json`
- 本番操作の正本: `docs/current/ops/PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md`

本番の変更・データ取込・バックアップは、個別のクラウドCLIではなくリポジトリのラッパースクリプトで実行します。

次: [コード責務表](03-code-map.md)
