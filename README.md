# Solar Controller Automation (Cloud Run Jobs)

23:00 / 03:00 / 07:00（JST）を Cloud Scheduler で自動実行する Python 実装です。現在の本番構成では、23:00ジョブは外部データ取得や予測を行わず、3時判断まで待機モードへ寄せるためのモード変更だけを行います。データ取得、当日予測、DB反映、Sheetsエクスポート、Google Driveデータバックアップは03:00ジョブに集約しています。

1. 23:00に蓄電池を待機モードへ寄せる
2. 03:00にモニタリングCSVと最新天気予報を取得する
3. CSV、当日予報、料金条件から蓄電池設定を判定する
4. 03:00ジョブ内で強制充電を開始し、目標到達後は待機モードで維持する
5. 07:00に日中向けのグリーンモードへ切り替える

実行基盤は **Cloud Run Jobs + Cloud Scheduler** を想定しています。

## リポジトリ構成

ルート直下には、Docker、Cloud Run、pytest、pip が既定名で参照するファイルだけを残します。

- `app/`: アプリケーション本体
- `tests/`: テスト
- `scripts/`: 運用・検証・デプロイ用スクリプト
- `config/`: 固定設定ファイル
- `docs/`: 現行資料、完了済み記録、アーカイブ
- `articles/`: 外部公開向けの記事
- `sample_data/`: ローカル検証用サンプル
- `artifacts/`: 実行生成物（git管理外）
- `*_main.py`, `cloud_job_runner.py`, `dashboard_server.py`: ローカル実行、Cloud Run、テストから直接参照されるエントリポイント
- `Dockerfile*`, `cloudbuild*.yaml`, `requirements*.txt`, `pyproject.toml`, `pytest.ini`: 標準ツールがルートで参照する設定

## 公開向け説明文と画面イメージ

- Docs整理索引: [docs/README.md](docs/README.md)
- アーキテクチャ地図（最初に読む）: [docs/current/architecture/00-overview-ja.md](docs/current/architecture/00-overview-ja.md)
- 説明文（日本語）: [docs/current/product/PUBLIC_DESCRIPTION_JA.md](docs/current/product/PUBLIC_DESCRIPTION_JA.md)
- Codexトークン節約運用ルール: [docs/current/agent/codex_token_usage_rules.md](docs/current/agent/codex_token_usage_rules.md)
- リモートCodex安全運用セットアップ: [docs/current/ops/REMOTE_CODEX_SETUP_JA.md](docs/current/ops/REMOTE_CODEX_SETUP_JA.md)
- Google Cloud運用前提: [docs/current/ops/GCP_OPERATION_JA.md](docs/current/ops/GCP_OPERATION_JA.md)
- Google Cloud無料運用（初心者向け手順）: [docs/current/ops/GCP_FREE_BEGINNER_JA.md](docs/current/ops/GCP_FREE_BEGINNER_JA.md)
- 運用条件ファイルガイド: [docs/current/product/OPERATION_CONDITIONS_GUIDE.md](docs/current/product/OPERATION_CONDITIONS_GUIDE.md)
- 現在の判定フロー: [docs/current/architecture/06-decision-flow.md](docs/current/architecture/06-decision-flow.md)
- 東・南・西アレイ発電予測: [docs/current/product/PV_ARRAY_FORECAST_JA.md](docs/current/product/PV_ARRAY_FORECAST_JA.md)
- 消費電力量予測モデル仕様: [docs/current/product/CONSUMPTION_FORECAST_MODEL_JA.md](docs/current/product/CONSUMPTION_FORECAST_MODEL_JA.md)
- 不在予定入力シート仕様: [docs/current/product/OCCUPANCY_SCHEDULE_JA.md](docs/current/product/OCCUPANCY_SCHEDULE_JA.md)
- Google Cloud料金情報CLI: [docs/current/ops/GCP_PRICING_CLI_JA.md](docs/current/ops/GCP_PRICING_CLI_JA.md)
- Google Cloud実費確認CLI: [docs/current/ops/GCP_ACTUAL_COST_CLI_JA.md](docs/current/ops/GCP_ACTUAL_COST_CLI_JA.md)
- ダッシュボードPNG: [docs/images/dashboard.png](docs/images/dashboard.png)

## データ保存（段階運用）

- ローカル/検証: `artifacts/` に実行ごとの `summary.json` とCSVを保存
- 本番: `DATA_BACKEND=firestore` で Firestore に永続化（無料枠運用しやすい）
- 代替本番: `DATA_BACKEND=postgres` で Compute Engine 上 PostgreSQL に永続化
- 復旧用バックアップ: 03:00ジョブ内で Firestore データを Google Drive へ退避

注意: Cloud Run のコンテナファイルシステムはインメモリで、インスタンス停止時に永続化されません。  
クラウド本番で履歴を残す場合は Firestore / PostgreSQL などのDB連携を使ってください。  

## 1. 事前準備

- Python 3.12+
- `pip install -r requirements.txt`
- `playwright install chromium`
- `.env.example` をコピーして `.env` を作成し、URL/セレクタ/認証情報を埋める
  - 予報サイトは東京都府中市向け Open-Meteo 設定を初期値として同梱済み

PowerShell:

```powershell
Copy-Item .env.example .env
```

## 2. ローカル実行

`.env` を読み込んで実行します（シェルでの `export` は不要）。

```powershell
python main.py
```

初期値の `.env.example` は `LOCAL_DEV_MODE=true` です。  
この場合は監視サイトへログインせず、`LOCAL_MONITOR_CSV_PATH` のCSVを使って判定・履歴保存まで完走します。

- `LOCAL_FORECAST_HOURS_OVERRIDE` が空: Open-Meteoへアクセスして翌日予報を取得  
- `LOCAL_FORECAST_HOURS_OVERRIDE=4.5` のように設定: 固定値で予報処理を疑似実行

初期値では `DRY_RUN=true` のため、設定変更は実行されません（ローカルでは疑似更新扱い）。  
本番サイトまで含めて動かすときは `LOCAL_DEV_MODE=false` にして、`MONITOR_*` とセレクタを実値に設定してください。

## 3. KP-NET実機フロー（ログイン→CSV→設定変更→ログアウト）

HAR解析ベースで、以下の実フローを自動実行するエントリを追加しています。

1. ログイン
2. CSVダウンロード（指定月 + 最新月）
3. 夜間グリーンモードプロファイル確認/登録（既定）
4. （任意）グリーンモードプロファイル確認/登録
5. ログアウト
6. CSVグラフ生成（`kpi_plot.png`）

実行:

```powershell
python kpnet_main.py
```

実行モード（分離）:

- `KP_WORKFLOW_MODE=csv` : ログイン→CSV取得→グラフ→ログアウト
- `KP_WORKFLOW_MODE=settings` : ログイン→設定変更→ログアウト
- `KP_WORKFLOW_MODE=all` : 両方実行（既定）
- `KP_SETTINGS_SEQUENCE=forced-only` : 夜間グリーンモードのみ（既定）
- `KP_SETTINGS_SEQUENCE=forced-then-green` : 夜間グリーンモード適用後にグリーンモードも適用
- `KP_DYNAMIC_FORCED_PROFILE=true` : `artifacts/night_charge_plan.json` から
  - 必要充電量(kWh)
  - 7時目標SOC
  - 夜間実測充電レート(kW推定)
  を使って、夜間グリーンモードの `SOC下限` / `SOC上限` を自動算出
  - 03:00夜間コントローラで当日計画を生成し、すぐ強制充電を開始
  - 既定条件: 曇り/雨相当（低日照予報）の日は `充電終了=07:00`
- `KP_DYNAMIC_MODE_SWITCH_BY_TIME=true` : 現在時刻で設定先を自動選択
  - 夜間(23:00-07:00): グリーンモード + SOC下限(安心)=最大値
  - 日中(放電開始は予報連動): 晴れ予報=06:00開始 / 曇り予報=07:00開始（終了は23:00）
  - この設定が `true` のときは `KP_SETTINGS_SEQUENCE` より時刻判定を優先
- 03:00夜間コントローラ（`CLOUD_JOB_SLOT=03`）:
  - CSVを1回取得
  - 当日の最新天気予報と実測値から計画を毎回再生成
  - 強制充電を即時開始し、充電完了予想時刻の5分前を目安に再確認
  - 設定SOC到達後は待機モードへ切り替え、7時まで放電/過充電を抑える
  - 7時に日中向けグリーンモードへ戻し、以後は従来どおり充電/放電を許可
  - DB/ダッシュボード更新、Sheetsエクスポート、Driveデータバックアップを実行
- `KP_OPERATION_CONDITIONS_PATH`:
  - 固定条件 / 変動条件 / 優先順位 を外部JSONで管理
  - 既定: `config/operation_conditions.json`
  - 固定条件「0時跨ぎ禁止」「開始=終了禁止」を最優先で強制

主な環境変数（`.env`）:

- `KP_MONITOR_USERNAME`, `KP_MONITOR_PASSWORD`
- `KP_ENFORCE_HTTPS=true` : `KP_BASE_URL` を https に制限
- `KP_ALLOWED_HOSTS=ctrl.kp-net.com` : 接続先ホストを許可リスト化
- `KP_WORKFLOW_MODE=csv|settings|all`
- `KP_SETTINGS_SEQUENCE=forced-only|forced-then-green`
- `KP_FORCE_SETTINGS_PROFILE=auto|forced|green|standby`
- `KP_DYNAMIC_FORCED_PROFILE=true|false`
- `KP_DYNAMIC_MODE_SWITCH_BY_TIME=true|false`
- `KP_OPERATION_CONDITIONS_PATH=config/operation_conditions.json`
- `ADJUST03_SUN_EPSILON_H=0.05`
- `ADJUST03_TEMP_EPSILON_C=0.2`
- `ADJUST03_SOC_EPSILON_PERCENT=1.0`
- `ADJUST03_KWH_EPSILON=0.2`
- `KP_NIGHT_PLAN_PATH=artifacts/night_charge_plan.json`
- `KP_NIGHT_CHARGE_WINDOW_START=23:00`
- `KP_NIGHT_CHARGE_WINDOW_END=07:00`
- 上記2値は履歴推定・夜間判定の論理窓です。実機スケジュールは00:00以降の同日内へ制限されます。詳細は `docs/current/product/OPERATION_CONDITIONS_GUIDE.md` を参照してください。
- `KP_DAY_DISCHARGE_WINDOW_START=07:00`
- `KP_DAY_DISCHARGE_WINDOW_END=23:00`
- `PV_ARRAY_FORECAST_ENABLED=true`（`config/pv_arrays.json` の東・南・西などの面別アレイをOpen-Meteo hourly GTIで予測）
- `PV_ARRAY_CONFIG_PATH=config/pv_arrays.json`
- `PV_ARRAY_CALIBRATION_LOOKBACK_DAYS=45`（実測発電量でperformance_ratioを補正する履歴日数）
- `NIGHT_RESERVE_SOC_PERCENT=0`（固定の翌朝SOC目標下限を設けず、料金最適化に委ねる）
- `OVERNIGHT_DISCHARGE_GUARD_CAP_KWH=0`（最新計測時刻から7:00までの残り夜間放電見込みの上限。`0`は上限なし）
- `WEATHER_ARCHIVE_CHUNK_DAYS=14`（過去気象を分割取得し、成功した期間をキャッシュへ保存）
- `EVENING_LOAD_TEMPERATURE_MIN_EFFECTIVE_SAMPLES=5`（類似温度の有効標本が未満なら回帰を抑止）
- `LOAD_TEMPERATURE_HIGH_FLOOR_ENABLED=true`（高温時は温度補正だけで消費予測を減らさない）
- `LOAD_COMFORT_MODEL_ENABLED=true`（固定温湿度しきい値を使わない適応快適・熱慣性HGBで時間別消費を予測）
- `LOAD_COMFORT_MODEL_MIN_SAMPLES=336`（14日相当の時間別実績に満たない場合は既存補正へフォールバック）
- `KP_DEFAULT_CHARGE_POWER_KW=4.0`（夜間実測が取れない場合のフォールバック。実測の強制充電中央値に合わせる）
- `NIGHT23_SETTINGS_PROFILE=standby`（23:00は外部データ取得/予測をせず、4時判断まで待機モードへ寄せる）
- `ADJUST03_REGENERATE_PLAN=true`（03:00で当日計画を毎回再生成）
- `ADJUST03_MIN_TARGET_SOC_PERCENT=0`（03:00制御の固定SOC下限を設けない）
- `ADJUST03_FORCE_CHARGE_RATE_FALLBACK_PERCENT_PER_HOUR=40`（03:00制御でSOC実測レートが取れない場合のフォールバック）
- `ADJUST03_COMPLETION_CONFIRM_BEFORE_MINUTES=5`（充電完了予想時刻の5分前に再確認し、未達なら再計算して7時まで継続）
- `ADJUST03_POST_CHARGE_HOLD_PROFILE=standby`（設定SOC到達後の7時までの維持プロファイル）
- `KP_CSV_TARGET_MONTHS=2026-04,2026-05`
- `KP_DOWNLOAD_LATEST_MONTH=true`
- `KP_CSV_OUTPUT_FORMAT=太陽光発電＋蓄電池`
- `KP_CSV_AGGR_TYPE=30分データ`
- `COST_TARIFF_MODE=night8_tiered`（`flat` も可）
- `NIGHT8_DAY_START_HHMM=07:00`
- `NIGHT8_DAY_END_HHMM=23:00`
- `NIGHT8_DAY_TIER1_UPPER_KWH=90`
- `NIGHT8_DAY_TIER2_UPPER_KWH=230`
- 昼間・夜間の電力量単価は環境変数ではなく、適用開始日つきの料金表（`app/configuration/electricity_tariff.py`）で管理。予測生成と実績取り込みのたびにスプレッドシートの `TEPCO_月次料金明細` を読み、読めたときは必ずその値を使う。読めないときは最後に読めた値（Firestore `electricity_tariff/current` に保存）を使う
- `SOC_EXPORT_CONTRACT_STATUS=inactive`（売電契約状態。`active|inactive|unknown` を明示）
- `SOC_EXPORT_VALUE_MODE=neutral`（売電未開始・売電収入0円のため、売電を収入にもペナルティにも算入しない）
- `SOC_SELL_REVENUE_YEN_PER_KWH=0`（`active + revenue` の場合は正の契約単価が必須）
- `DAY_RATE_YEN_PER_KWH=31`（`COST_TARIFF_MODE=flat` 時に使用）
- `DATA_DB_PATH=artifacts/solar_monitor.db`
- `DATA_BACKEND=sqlite|postgres|firestore`
- `DATA_DB_SYNC_ENABLED=false`（既定。逐次Cloud Storage同期は無効化）
- `DATA_DB_WRITE_ONLY_23=false`（03:00ジョブでDB永続化を許可）
- `DATA_WEEKLY_BACKUP_ENABLED=true`（週1回だけ差分バックアップ）
- `DATA_WEEKLY_BACKUP_WEEKDAY=5`（土曜）
- `DATA_WEEKLY_BACKUP_DIR=artifacts/backups/weekly`
- `DRIVE_BACKUP_FOLDER_ID`（Google Drive の共有フォルダID。完全復旧用の退避先）
- `DRIVE_BACKUP_MODE=all|data|source`（Cloud Runの03:00ジョブでは `data` を指定。`source` は手動またはソース更新時に実行）
- `DRIVE_BACKUP_REPO_ROOT`（空ならリポジトリルートを自動使用）
- `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`（`DATA_BACKEND=postgres` 時）
- `FIRESTORE_PROJECT_ID`, `FIRESTORE_DATABASE_ID`（`DATA_BACKEND=firestore` 時）
- `DRY_RUN=true` の間は設定登録は行わず、確認画面到達までを検証

当日予測から自動で設定登録する手順（ローカル実行）:

```powershell
# 1) 最新CSV取得
$env:KP_WORKFLOW_MODE='csv'
python kpnet_main.py

# 2) 当日予測と実績から必要夜間充電量を算出
python energy_model_main.py

# 3) 設定実登録
$env:KP_WORKFLOW_MODE='settings'
$env:DRY_RUN='false'
python kpnet_main.py
```

ローカルで翌朝7時に自動実行する補助スクリプト（Windows タスク スケジューラ）:

```powershell
# 1回だけ（明日7:00）
powershell -ExecutionPolicy Bypass -File .\scripts\register_7am_task.ps1

# 毎日7:00
powershell -ExecutionPolicy Bypass -File .\scripts\register_7am_task.ps1 -Daily
```

実行結果は `artifacts/<run_id>/` に保存されます。
- `csv/*.csv`
- `kpi_plot.png`
- `confirm_night-green.html`（`KP_SETTINGS_SEQUENCE=forced-only`）
- `confirm_night-green.html`, `confirm_green-mode.html`（`KP_SETTINGS_SEQUENCE=forced-then-green`）
- `kpnet_summary.json`

## 4. Google Drive バックアップ

完全復旧を目指す場合は、ソースとデータを Drive に分けて退避します。

- ソース: `scripts/backup_drive.py --mode source`
  - `app/`, `scripts/`, `docs/`, 設定ファイルなどを ZIP 化
  - 変更がないときは再保存しない
- データ: `scripts/backup_drive.py --mode data`
  - Firestore の全コレクションを JSON gzip で保存
  - `DRIVE_BACKUP_DEVICE_READBACK=true` の本番ジョブでは、KP-NETの現在設定read-backも同じ世代IDで保存
  - 1.7MB 規模なら毎日フルで十分
- `all` モード
  - ソースは更新時だけ上書き
  - データは実行ごとに世代ID付きで新規保存
- 本番のCloud Run運用
  - 03:00ジョブ内で `scripts/backup_drive.py --mode data` を実行
  - ソースバックアップはソース更新時に手動または別手順で実行
  - バックアップ専用の Cloud Scheduler / Cloud Run Job は作成しない

Drive 側は、共有フォルダを Cloud Run の実行サービスアカウントに編集権限で共有してください。
このフォルダにはソースの最新ファイルと、`data_snapshot-<世代ID>.json.gz` / `data_manifest-<世代ID>.json` 形式のデータ世代バックアップを置きます。

ローカルで直接実行する場合は、Drive への書き込み権限を持つ認証が必要です。
- サービスアカウント鍵を使うなら `GOOGLE_APPLICATION_CREDENTIALS=/path/to/key.json`
- ユーザー認証を使うなら Drive スコープ付きの ADC を作る

この認証がないと、`insufficient authentication scopes` で止まります。

### 30分CSVの保存先

- 通常の監視CSVダウンロードは各実行の `artifacts/<run_id>/` に保存されます。
- KP-NET の 30分データは `artifacts/<run_id>/csv/` に保存されます。
- `history.csv` は要約履歴なので、元CSVのコピーを探すときは上記の run ディレクトリを見てください。

### CSVを1つにまとめる

必要なときだけ手動で使う補助スクリプトです。

```powershell
python .\scripts\merge_csvs.py --input-root artifacts --include-source-file
```

- `artifacts/**/csv/*.csv` を探して 1 つの CSV にまとめます
- 既定の出力先は `artifacts/combined_csv/merged-<timestamp>.csv` です
- `--include-source-file` を付けると元ファイルの相対パスを `source_file` 列に残します
- 同一行は重複除外し、先に見つかった行だけを残します

## 5. Cloud Run Jobs デプロイ例

本番更新では、個別値をコマンドラインへ再入力せず、Git管理外の `.env` を設定元にする統合スクリプトを使用します。

```powershell
pwsh -NoProfile -File .\scripts\check_production_env.ps1 -CheckCloud
pwsh -NoProfile -File .\scripts\deploy_production_from_env.ps1
```

統合スクリプトはpre-release、Cloud Run Jobs、Scheduler、Dashboard、DRY_RUN smoke、KP-NET CSV読込、Firestore反映、Google Driveデータバックアップを順に実行します。個別工程だけ再実行する場合も値は `.env` から読み込みます。

```powershell
pwsh -NoProfile -File .\scripts\run_kpnet_import_from_env.ps1
pwsh -NoProfile -File .\scripts\run_drive_backup_cloud_from_env.ps1
```

`.env` の必須値が空なら、外部更新やビルドを始める前に停止します。認証情報、フォルダID、Spreadsheet ID、project固有値はリポジトリへコミットしません。

内部では `deploy_gcp_jobs.ps1` が 23:00 / 03:00夜間コントローラ / 07:00 ジョブと Scheduler を一括登録します。通常はこの低レベルスクリプトを直接呼ばず、上記の `deploy_production_from_env.ps1` を使います。

上記は以下を実施します:
- API有効化
- Artifact Registry 作成
- Docker build/push（Cloud Run Jobs runner は `requirements-runner.txt` を使い、未使用のPlaywright/Chromiumは含めない）
- Secret Manager に監視ログイン情報登録
- 実行用 / Scheduler用の専用サービスアカウント作成
- Cloud Run Job 3本（23時モード変更 / 03スロット夜間コントローラ / 7時用）デプロイ
- Cloud Scheduler 3本（`0 23 * * *`, `0 2 * * *`, `0 7 * * *` JST）作成/更新。03スロットの起動時刻は `app/runtime/night_soc_time_contract.py` の `NIGHT_CHARGE_START` に従う
- `solar-battery-run-23` は待機モードへの変更用として有効化
- SheetsエクスポートとDriveデータバックアップは03スロットのジョブ内で実行
- 既存の `solar-sheets-export*` / `solar-drive-backup*` 専用Job・Schedulerは削除
- 東京リージョン（`asia-northeast1`）の既存Schedulerは `pause` して停止（削除しない）
- Schedulerは3本に集約するため、Cloud Scheduler無料枠内に収まります

```powershell
# 例: 環境
$PROJECT_ID="YOUR_PROJECT"
$REGION="us-central1"
$JOB_NAME="solar-battery-controller"
$IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/solar-controller/runner:latest"

# Artifact Registry (未作成なら作成)
gcloud artifacts repositories create solar-controller `
  --repository-format=docker `
  --location=$REGION `
  --project=$PROJECT_ID

# Build & push
gcloud builds submit --tag $IMAGE --project=$PROJECT_ID

# Job 作成
gcloud run jobs create $JOB_NAME `
  --image=$IMAGE `
  --region=$REGION `
  --project=$PROJECT_ID `
  --task-timeout=1800 `
  --max-retries=1 `
  --env-vars-file=.env.prod
```

## 6. 07:00/02:00/23:00 実行の Scheduler 設定例

```powershell
$SCHEDULER_REGION="us-central1"
$PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format="value(projectNumber)")

gcloud scheduler jobs create http "solar-battery-run-23" `
  --location=$SCHEDULER_REGION `
  --schedule="0 23 * * *" `
  --time-zone="Asia/Tokyo" `
  --uri="https://run.googleapis.com/v2/projects/$PROJECT_ID/locations/$REGION/jobs/solar-battery-23:run" `
  --http-method=POST `
  --oauth-service-account-email="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"

gcloud scheduler jobs create http "solar-battery-run-03" `
  --location=$SCHEDULER_REGION `
  --schedule="0 2 * * *" `
  --time-zone="Asia/Tokyo" `
  --uri="https://run.googleapis.com/v2/projects/$PROJECT_ID/locations/$REGION/jobs/solar-battery-03:run" `
  --http-method=POST `
  --oauth-service-account-email="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"

gcloud scheduler jobs create http "solar-battery-run-07" `
  --location=$SCHEDULER_REGION `
  --schedule="0 7 * * *" `
  --time-zone="Asia/Tokyo" `
  --uri="https://run.googleapis.com/v2/projects/$PROJECT_ID/locations/$REGION/jobs/solar-battery-07:run" `
  --http-method=POST `
  --oauth-service-account-email="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"
```

## 7. 安全運用の注意

- Cloud Scheduler は at-least-once 実行です（重複実行の可能性あり）
- この実装は「現在値と同じなら更新しない」ことで冪等性を高めています
- 認証情報は本番では Secret Manager 連携を推奨します
- サービス利用規約に反しない範囲で利用してください

## 8. リリース前チェック

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\pre_release_check.ps1
```

実行内容:
- Pythonコードのコンパイル検証
- ユニットテスト（`pytest`）
- セキュリティ設定チェック（`scripts/security_check.py`）

## 9. DB保存方針（今回の運用）

- DB形式: `DATA_BACKEND=firestore`（推奨）または `sqlite` / `postgres`
- 03:00ジョブで `db_pipeline_main.py` を実行し、以下をDBに反映
  - モニタリングCSVの30分データ
  - 日照・天気予報・当日計画
  - 03:00設定結果 + 7時予定設定
- 23:00ジョブは待機モード設定のみで、CSV取得・予測・DB反映は行わない
- 07:00ジョブは日中グリーンモード設定のみで、DB反映は行わない
- 毎回のCloud Storage追加は行わない（無効化）
- 週1回のみ、直近7日で更新された行を差分バックアップ（JSON）として保存

## 10. ダッシュボード（Web）

ローカル起動:

```powershell
python dashboard_server.py
```

`http://127.0.0.1:8080` で以下を確認できます:
- 日照予測/実績/差分
- 日次・月次の自家消費量と節約額
- 蓄電池設定値と実績（kWh軸とSOC(%)軸を分離）
- 計画の決め方と使用中の値（夜間充電の計画、料金単価、蓄電池の応答と劣化の係数。計画が実際に使った値だけを表示）
- 表示期間は `1ヶ月(日)` / `年(12ヶ月)` / `全て(日)` ボタンで切替。`前` / `後` で集計月または集計年を移動
- 集計月は既定で前月15日〜当月14日を当月分として扱います。締め日は `DASHBOARD_AGGREGATION_CLOSE_DAY` で変更できます
- 最新計画の1時間ごとの予想発電量・予想充電量・予想消費電量
- UIは日本語表示、スマホ幅ではグラフを縦並び表示
- 複数Y軸グラフは補助線の間隔を揃えて可読性を確保
- 初期表示は事前生成済みの `bootstrap.json.gz` を取得し、最新31日の日次データ・最新24時間予測・静的情報を表示
- 「年」「全て」や過去月へ移動したときだけ `history.json.gz` を追加取得し、全日次履歴をマージ
- 2つのスナップショットはDB/予報更新後にgzip済みでGCSへ保存し、HTTPでは `Content-Encoding: gzip` とETagを付与
- 再表示時は `If-None-Match` / `304 Not Modified` により未変更データの本文転送を省略
- スナップショット保存先は既定で `NIGHT_PLAN_ARCHIVE_GCS_PREFIX/dashboard_snapshots/`。未生成時は従来のDB読込APIへフォールバック
- 履歴は23時スロットで1日1回全再構築し、03/07・予報更新ではbootstrapだけ更新する。後からhistoryを読み込んでも最新bootstrapと重なる日付は上書きしない。31日より古い履歴を訂正・バックフィルした直後は `DASHBOARD_SNAPSHOT_FULL_HISTORY_REBUILD=true` で即時全再構築できる
- ローカルJS/CSSは内容ハッシュ付きURL・事前gzip・ETag・immutable cacheで配信する

認証URL（毎回の入力を省略）:

- `DASHBOARD_BASIC_USER` / `DASHBOARD_BASIC_PASSWORD` 設定時は Basic認証が有効になります。
- 次の形式で初回アクセスすると、認証情報をURLセーフBase64化した `auth` クエリからセッションCookieを発行し、`/` にリダイレクトします。
- `http://127.0.0.1:8080/?auth=<urlsafe_base64("user:password")>`
- Cookieは `HttpOnly` / `SameSite=Strict`（HTTPS時は `Secure`）です。既定の有効期限は1年です。

PNGモック生成:

```powershell
python dashboard_mock_png.py
```

出力先: `artifacts/dashboard_mock.png`
