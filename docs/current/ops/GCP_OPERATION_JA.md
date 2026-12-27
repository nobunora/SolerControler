# Google Cloud運用前提の説明（日本語）

本プロジェクトは、Google Cloud上で次の構成で運用することを想定しています。

## 運用構成

- **Cloud Run Jobs**
  - `solar-battery-23`（毎日 23:00 JST）
  - `solar-battery-03`（毎日 03:00 JST、夜間充電コントローラ）
  - `solar-battery-07`（毎日 07:00 JST）
- **Cloud Scheduler**
  - 23時ジョブ、03:00ジョブ、7時ジョブを定期起動
- **Artifact Registry**
  - コンテナイメージ管理
- **Cloud Run Service（Dashboard）**
  - ダッシュボード表示用Web

## 処理フロー

1. 23:00 ジョブで外部取得を行わず、03:00判断まで蓄電池を待機モードへ変更
2. 03:00 ジョブで予報・CSV取得、当日計画・DB反映・Sheets/Drive退避を行い、必要時に強制充電へ切替
3. 07:00 ジョブで日中運用設定へ切替（グリーンモード等）
4. 日次データはDBへ蓄積し、ダッシュボードで可視化

## 無料運用しやすい方針

- リージョンは US（`us-central1`）を基本
- 不要なジョブ/サービスは停止し、古いリージョンは「削除せず停止」
- Artifact Registry は cleanup policy で世代を絞る
- DBは `Firestore` を推奨（`(default)` DB を US に作成し `DATA_BACKEND=firestore` で運用）

## セキュリティ方針

- 認証情報は **Secret Manager** で管理
- `.env` や実データCSVはGitへコミットしない
- 接続先ホストを `KP_ALLOWED_HOSTS` で制限
- `KP_ENFORCE_HTTPS=true` でhttps強制

## リリース/更新

- 本番更新: `scripts/deploy_production_from_env.ps1` が `.env` を検証し、計算・制御・画面の3つのimageをbuildして反映する。手順は [本番デプロイ再現手順](PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md) に従う
- Job・Schedulerの定義の変更: `scripts/separated_job_manifest.json` を直し、`scripts/apply_job_manifest_from_env.ps1` で反映する
- 個別値をコマンドへ直接記述せず、事前に `scripts/check_production_env.ps1 -CheckCloud` を実行
- 容量の確認(`scripts/check_gcp_free_tier_capacity.ps1`)と旧imageの整理(`scripts/prune_artifact_registry.ps1`)は自動では動かない。必要なときに手動で実行する
- 変更後はCloud Run revisionと実画面を確認

## 監視ポイント

- Cloud Run Job 実行ログ（成功/失敗）
- Scheduler 実行履歴
- Dashboard のAPI応答と描画
- Artifact Registry 容量（不要イメージ世代の削減）

### 容量チェック手動実行

```powershell
. .\scripts\production_env.ps1
Import-ProductionEnv
pwsh -NoProfile -File .\scripts\check_gcp_free_tier_capacity.ps1 `
  -ProjectId $env:GCP_PROJECT_ID `
  -MaxArtifactRegistryMB 500 `
  -FailOnOverage
```

## 初心者向けの無料運用手順

- [docs/current/ops/GCP_FREE_BEGINNER_JA.md](GCP_FREE_BEGINNER_JA.md)
- [docs/current/product/OPERATION_CONDITIONS_GUIDE.md](../product/OPERATION_CONDITIONS_GUIDE.md)
- [アーキテクチャ地図](../architecture/02-runtime-and-deployment.md)

## 初回構築

新しいプロジェクトを一から作る処理は、旧単一image用の登録スクリプトだけが持っていた。2026-12-27の廃止により自動化されたものはなく、
現在の正式入口は「Job・画面・保存先が既にある」ことを前提に動く。作り直すときは次を手動で用意する(実際の名前は `.env` に置く)。

| 種類 | 内容 |
| --- | --- |
| API | run、cloudbuild、artifactregistry、cloudscheduler、secretmanager、firestore、storage、sheets、drive(すべて `.googleapis.com`) |
| Artifact Registry | Job用とDashboard用のDockerリポジトリ |
| Cloud Storage | `NIGHT_PLAN_ARCHIVE_GCS_PREFIX` のバケット(US、uniform bucket-level access)。実行用アカウントに `roles/storage.objectAdmin` |
| 実行用サービスアカウント | `roles/datastore.user`、`roles/serviceusage.serviceUsageConsumer`、各Secretの `roles/secretmanager.secretAccessor` |
| Scheduler用サービスアカウント | 起動する各Jobの `roles/run.invoker`。Cloud Schedulerのサービスエージェントに、このアカウントへの `roles/iam.serviceAccountTokenCreator` |
| build用アカウント | `roles/artifactregistry.writer` |
| Secret Manager | 監視サイトのユーザー名・パスワード(`KP_MONITOR_USERNAME_SECRET` / `KP_MONITOR_PASSWORD_SECRET`)、SOC APIの認証情報(`KP_SOC_API_CREDENTIALS_SECRET`) |

Job・Schedulerは、計算用・制御用imageのdigestを `-PlannerImage` / `-ControlImage` で渡せば `scripts/apply_job_manifest_from_env.ps1` で作成できる。
`solar-actual-import` と `solar-charge-deadline` は専用の設定スクリプトが作成する。この手順を空のプロジェクトで通した記録はまだない。
