# 本番デプロイ再現手順

この手順は、Windows / PowerShell 7 環境から本番を安全に検証・デプロイし、途中終了した場合も成功済み工程を再利用して再開するための標準手順です。

## 適用範囲

- Cloud Run Job（23時、03時、07時）のビルド・更新
- 02:30 forecast-only Cloud Run Job の限定更新
- Cloud Scheduler の確認
- 本番設定の検証
- dashboard Cloud Run service のビルド・更新
- デプロイ後のDryRunまたはdashboard read-only受入確認

認証情報、project、region、resource IDはGit管理外の `.env` と `scripts/production_env.ps1` から取得します。値をコマンド、tracked file、報告、チャットへ転記しません。

## 0. 固定した実行経路と禁止手順

コマンドを作る前にこの節で経路を確定する。成功した既存wrapper・build設定を使い、同等に見える別コマンドを組み立てない。

| 対象 | 固定する成功経路 | 完了判定 |
| --- | --- | --- |
| 共通準備 | 最終commit・clean worktree → `production_deployment_gate.ps1 -RunPreRelease` → 正式wrapper。preflightの`repository_commit`がHEADと一致し、`status=passed`かつ`checks`配列の必須項目がすべて`success`であることを確認 | source/DB backup、security、ValidateOnly、本番Firestoreの読み取り検査、全体・統合検査を省略しない |
| 分離構成の画面限定 | `deploy_production_from_env.ps1 -DeploymentScope dashboard -StatePath ...` → `cloudbuild.web.yaml` / `Dockerfile.web` → commit固定imageをdigestへ解決 → service imageだけを更新 | created/ready revision一致、Ready=True、新revisionへtraffic 100%、API/browser受入、Job/Scheduler/IAM/env/secret不変 |
| 分離構成の全体反映 | 同wrapperの`-SeparatedRuntime`又は環境設定による分離経路。`auto/full`の既存工程を順に実行 | 同commit/digestのSDK証拠、原本・派生一致、実機read-back/60秒保持/復元、backup、最終verification。個別stage成功を全体成功へ読み替えない |
| 中断からの再開 | 実行・復元をread-only照合 → 元のcommit/layout/scope/StatePathを保持 → 正式wrapperの`-Resume` | `success`工程と一致するidentity/receiptだけを再利用。未成功工程は完了確認後に正規の再開判定へ渡す |

固定の根拠は2026-10-14の全12工程成功と、その後の画面限定成功である。これらは特定commitの実証であり、将来の変更のgateを免除しない。旧単一image(legacy)構成は2026-12-27に廃止し、反映経路はこの表の分離構成だけである。

### コマンド生成時点で禁止する操作

| 失敗・誤判定しやすい操作 | 禁止手順 | 使用する代替手順 |
| --- | --- | --- |
| layout/buildの混同 | 廃止した単一imageのDockerfile・build設定を過去のcommitから戻して使う、画面限定要求を`full`へ拡大する、既存env/IAMを作り直す | 上記の明示dashboard経路。scope拒否は停止し、承認範囲内の経路を調査する |
| 手組みbuildと引数の崩れ | credential-bearingな`gcloud`の再構築、複雑なfilter/JSON/CLI flagの文字列連結、Windows cmdの引用符へ依存する再実装 | repository wrapperの検証済み引数渡し・build YAMLをそのまま使う。引数/quote変更は関連回帰と全体gateを通す |
| ログ選択・JSON解析の失敗 | `labels=null`をmapとして参照する、UTC日時の暗黙cast、欠落したfieldを0/false/成功とみなす、filter不一致を通信遅延と決めつけてretryする | 既存のbounded exact-execution receipt選択・safe summaryを使い、schema/任意fieldを確認する。build、SDK、receipt取得/解析を別判定する |
| 外側timeout後の重複実行 | `running/unknown`のまま新build・新D・新実機往復を起動する | exact executionの終端と復元をread-only確認してから、同StatePathのResume。待機終了だけではCloud失敗と判定しない |
| イメージ・fixtureの取り違え | mutable `latest`を今回の成功根拠にする、新HEADに旧fixture/承認SHA/採用receiptを付け替える | commit/digest/fixture SHA/receipt identityを照合する。source変更時は新gate・prepare・formal stateを作る |
| 手動skipによる取りこぼし | build/job/import/backupのskip flagを並べて部分再開を代用する、失敗stateを書き換える | 3節の正規Resume。`-SkipPreRelease`は同commitの必須preflight全成功又は同stateのpre-release成功がある場合だけ使用する |
| SOC取得だけの一時失敗 | SOC read失敗を理由にforced/greenのSET・保持・復元を自動で繰り返す | 既存SOC readerの読み取りだけのretry（最大3回・全体60秒）とsafe診断を使う。復元確認と失敗記録を保持する |
| 成功証拠の混同 | build SUCCESS、HTTP 200、Job受付、local fakeのPASSだけで本番全体や実機成功とする | 対象scopeの4節の全条件を確認。scheduled 03/07はその実executionとdevice read-backを別途確認する |

表の禁止事項は診断のための低レベルread-only操作を禁止するものではない。診断で成功経路を置き換えず、機密値を出力せず、元のfailed/unknown記録を保持する。

## 1. 事前確認

毎回 [失敗再発防止ルール](DEPLOYMENT_FAILURE_RULES_JA.md) を読む。
正規gateは同文書を表示し、SHA-256と`release_prerequisites`の結果をstateへ記録する。
`python -I`でAsia/Tokyoが使えない環境は全体テスト前に停止する。
local/integrationのpytestはWindows子プロセスのhandleを維持する`--capture=sys`で実行する。
必須checkをskipしたgateは非ゼロ終了し、`passed`にはならない。

### SOC API 認証と実測確認（2026-10-10）

SOC はアプリの `get-measurement-data/v2` に `measureFlg=GW` を送って取得する。
Web HTML と遅延CSVのSOC取得経路は削除済み。秘密のJSON束はGit管理外 `.env` の
`KP_SOC_API_CREDENTIALS_JSON`、Secret Manager名は `KP_SOC_API_CREDENTIALS_SECRET` に設定する。
値を表示・ログ・PRへ記録しない。ローカルの読み取り専用確認は
`scripts/run_soc_api_probe_from_env.ps1` を使う。

役割分離版の正式デプロイは `soc_api_credentials` 工程で
`scripts/configure_soc_api_from_env.ps1` を実行し、03監視と検証Jobだけにsecretを接続する。
`-ValidateOnly` はJSON構造だけを検証し、secretやJobを変更しない。
実機往復試験の前後で同じSOC取得経路を実行し、測定時刻・取得時刻・SOCを記録する。
認証キーが失効・更新された場合は同じ正式経路で差し替え、取得試験を再実行する。
API取得成功だけでは充電停止や設定復元の成功とは扱わず、従来の実機往復試験も維持する。

```powershell
git status --short
pwsh -NoProfile -File scripts/production_deployment_gate.ps1 -RunPreRelease
```

次の全条件を満たすまでデプロイしません。

- 作業ツリーがcleanである
- ローカルsource/DBバックアップが成功している（`-SkipLocalBackup`は禁止。バックアップは`.env`を含めない）
- `security_check.py`、関連テスト、全体回帰テストが成功している
- `.env` がignore対象で、stageされていない
- `-ValidateOnly` が必須設定を検証し、「No deployment was performed」と表示する
- `firestore_read_compatibility` が成功している。この検査は、反映するcommitの読取りコードを本番Firestoreへ読み取り専用で通す
  (画面の1日分・最近の範囲と件数集計と変更通知・版の確認。全体60秒以内、課金の見積もり1,000件で打ち切り)。
  単独では `pwsh -NoProfile -File scripts/check_firestore_reads_from_env.ps1` で実行する。
  `FAILED`はコードまたは索引と本番の不整合なので直す。`INCONCLUSIVE`は通信・認証・時間切れで、1回の自動やり直し後も確認できなかった状態。
  成功とは記録せずゲートを止めるので、時間を置いてゲートをやり直す(残るロックはない)

ゲートは `artifacts/deployment_state/preflight-*.json` に非機密の判定結果を保存します。ゲートが失敗した場合は本番ラッパーを起動しません。

以下の例の`-SkipPreRelease`は、このゲートの全必須チェック成功と同commitを確認した直後の重複検査を省くための指定です。旧版gateには任意skipを含んでも`status=passed`と記録するものがあるため、`checks`配列の各`name/status`も確認し、保存済みpreflightのパスを運用記録に残します。wrapper側の`pre_release=skipped_manual`は外部ゲート実行の証拠ではなく、外部preflightと組にして判定します。

## 2. 通常デプロイ

### 役割分離版への移行と継続運用

2026-10-07に承認された役割分離版は、計算・制御・画面を用途別にbuildする。
正式入口は`scripts/deploy_production_from_env.ps1 -StatePath artifacts/deployment_state/production-<開始時刻>.json`で、
Git管理外`.env`の`SOLAR_RUNTIME_LAYOUT=separated`を必須とする。
旧単一image(legacy)構成と`-AllowLegacyLayout`は2026-12-27に廃止した。`SOLAR_RUNTIME_LAYOUT`が`legacy`・不明な値なら、
`-SeparatedRuntime`の有無にかかわらず入口は更新前に拒否する。未指定は、`-SeparatedRuntime`を明示したときだけ受け付ける。
制御Jobの反映・実機probe・手動Driveバックアップも同じ判定を使う。解除は`.env`の修正だけで、残る状態はない。
`-ValidateOnly`は解決した構成を`Runtime layout:`として表示し、拒否する設定では失敗する。廃止した引数は無視せずエラーにする。
この経路は`auto/full`を受け付ける。明示`dashboard`は画面限定、明示`forecast`は下記の計算限定経路へ進む。`runner`と`control-readonly`は制御操作へ拡大せず、明示的に拒否する。
#### Job/Scheduler定義の一覧と読み取り比較

分離構成の全Cloud Run Job・Schedulerの定義(image role、command/args、環境変数、secret参照、memory、cpu、task timeout、最大再試行、cron、time zone、起動先、再試行設定)は
`scripts/separated_job_manifest.json`にまとめる。project・region・service accountなどの識別子は書かず`.env`に置き、一覧では`${キー名}`で参照する。
本番との比較は読み取り専用の次の命令で行う。差分は短い名前と設定値だけを表示し、差分があれば終了コード1になる。

```powershell
pwsh -NoProfile -File scripts/check_job_manifest_from_env.ps1
```

- 02:00充電Job(`solar-battery-03`)の最大再試行3回は保護値(`HISTORICAL_FAILURE_LOCK`)。差分が出ても一覧側を合わせて下げない。
- Jobやスケジュールを変える変更では、スクリプトと一覧を同じ変更で直す。反映前は差分が出るのが正しい。
- 環境変数の値を変える場合も、一覧を直してから下の手順で反映する。本番だけを直すと差分として表示される。
- 本番を直接変える検証(probe)の実行中は、`solar-battery-settings-roundtrip`が一時的に差分になる。

一覧の内容を本番へ反映する命令は次の1つだけにする。imageの切替、Jobの実行、削除は行わない(imageは2節の正式入口が担当する)。

```powershell
# 1. 差分と計画SHAの表示(本番は変更しない)
pwsh -NoProfile -File scripts/apply_job_manifest_from_env.ps1 -ValidateOnly
# 2. 利用者の承認後、同じcommitで実行する
pwsh -NoProfile -File scripts/apply_job_manifest_from_env.ps1 -ReviewedPlanSha256 <計画SHA>
```

- 反映するのは`PLAN`と表示した差分だけ。`MANUAL`は理由を表示して触らない(image roleの違い、一覧にない資源、余分な環境変数、
  `solar-actual-import`と`solar-charge-deadline`の新規作成)。新規作成の後2つは専用の設定スクリプトが担当する。
- 使わなくなった環境変数は、一覧の値から消して`retired_environment`へ名前を1件ずつ書く。本番に残っていれば
  `PLAN ... expected=<removed> actual=<present>`と表示し、承認後の反映で消す。ここに名前がない余分な環境変数は`MANUAL`のままで消さない。
  載せる前に、HEADと、各Jobで稼働中のimageのcommitの両方で読まれていないことを確かめる(制御用imageは計算用より古いことがある)。
- 計画SHAが違う、作業ツリーがcleanでない、07:15〜22:29 JSTの外、対象Jobが実行中のいずれかなら、変更前に終了する。条件が満たされれば再実行できる。
- 結果は`artifacts/deployment_state/job-manifest-*.json`へ記録し、読み戻した値が一覧と一致したときだけ`success`になる。
  失敗時は自動で繰り返さない。`-ValidateOnly`で残った差分を確認してから次を判断する。
- Jobを新規作成した場合は、Schedulerの起動権限(`roles/run.invoker`)も付けて確認する。

`SOLAR_RECOVERY_BACKUP_PATH`には保存済み完全バックアップのローカルパスを指定する。
保存済み原本との比較が読むのは、2026-10-04〜07の計画原本4件とその目録（`storage/bucket-*-objects.json`）だけである。
2026-12-26に10月の完全バックアップを削除した際、この4件と目録を内容を変えずに
`artifacts/backups/operational/parity-baseline-20261007`へ取り出し、`.env`はそこを指す（利用者指示）。
同じ日の計画原本が複数ある新しい完全バックアップを直接指定すると、06:55以降に発行された原本で比較が失敗する。
ゲート、保存済み原本との比較、運用設定backup、3役割build、計算Job更新・実行、
同じ制御imageでのforced/green各SET/read-backと60秒保持・元モード復元、制御Job更新、
画面更新、公式07 DryRun、Drive backup、digest/ready revision検査の順に記録する。
計算のCSV/model成功証跡は保存計画に含め、制御probeが同じ原本の鮮度・日付・SHAを検証する。
制御側ではCSV/model計算を繰り返さない。機器試験は既存mode-only往復処理を使い、SOC設定は変更しない。
`-Resume`で省略できるのは`success`工程だけ。制御工程`running`は復元・実行終端の調査前に再実行しない。
旧imageの削除は、このwrapperの完了だけで許可しない。実データ一致、画面確認、
現行imageのOCI保存・SHA検査、全Job/service/復帰revisionの参照確認を別途要求する。

移行完了後の承認済み計算修正では、`-ApprovedCalculationPatchSha256` にレビュー・テスト済みの
canonical計算差分のSHA-256を明示する。対象はparity検査が従来から保護している計算・公開ソース。
未指定なら従来どおり差分を拒否し、指定時もその正確な差分以外を拒否する。
保存原本の一致・旧監視との操作/時刻トレース検査は引き続き必須。stateに差分ハッシュを保存し、
Resumeでも同じ承認値を要求する。検証済みコミットへの固定と通常の本番ゲートは省略しない。
今回のPV欠損修正を、移行時の計算一致検査の恒久的な無効化として扱わない。

通常の制御反映は07:15〜22:29 JSTに行う。時間外の明示承認された一回限りの反映では
既存の `-AllowOutOfWindowLiveProbe` を正式入口から渡し、stateへ記録できる。
並行Jobの拒否、実機mode-only往復、60秒保持、元設定のread-back、03/07の時刻所有権は維持する。

最初は必ず高レベルの公式ラッパーを使用します。

```powershell
pwsh -NoProfile -File scripts/deploy_production_from_env.ps1 `
  -SkipPreRelease `
  -SettingsRoundTripTargetSoc 50 `
  -StatePath artifacts/deployment_state/production-<開始時刻>.json
```

低レベルスクリプトや独自の `gcloud` 更新コマンドへ置き換えません。
デプロイラッパーは工程ごとに状態を書き込みます。`running` のまま終了した工程は成功扱いにしません。

### 2.0 非制御scope: dashboard-only / forecast-only

ダッシュボード実績取込み機能を明示承認された場合に限り、分離構成の明示`dashboard`へ
`-EnableDashboardActualImport`を追加できる。通常のimage-only契約の限定例外である。
canonical wrapper内の`configure_dashboard_actual_import.ps1`が既存planner設定から専用の
`solar-actual-import`を作成し、固定digest、retry 0、CSV/実績DB/表示生成だけのcommandを確認する。
先に同commitの明示forecastを正規SDK検証経路で反映し、その稼働中planner digestを専用Jobへ再利用する。
別imageの再buildや古いplannerへのfallbackは行わない。
Web identityへ付ける権限はその専用Jobの`roles/run.jobsExecutorWithOverrides`のみで、機器資格情報やDB書込権限は追加しない。
overrideはサーバーが検証した絶対JST日付の`ACTUAL_IMPORT_TARGET_DATE`だけで、command/argsは受け付けない。
Webの環境変更は`DASHBOARD_ACTUAL_IMPORT_JOB`だけとし、通常forecast、23/03/07、Schedulerを変更しない。
状態は親StatePathの`.d/actual-import.json`へ保存する。running/unknown時はbuild/Jobを再実行せず
exact executionをread-only照合する。成功済みbuildは再buildしない。
画面操作でPOSTは1回だけ送信し、同じexecutionをGETで確認する。受付成功だけを取込み成功にしない。
保存DB更新後、bootstrap/historyの指定日部分の公開成功まで確認して完了とする。保存済み予測は削除・再計算しない。
対象日は受付時に固定する。未指定は当日、過去日は利用者が明示した場合だけ。未来と1095日超は拒否する。
CSVの保存は指定日00:00以上・翌日00:00未満かつ取得時点以前だけ。元時刻を変更しない。
対象外の表示行は保存済みcopyを保持する。直近約30日の別日のsourceが既存表示と不一致なら停止する。
それより古い日付のsource（天気の自動補充など）が変わっていた場合だけ、実績を保存する前に履歴artifactを
1回だけ作り直して続行する（2026-12-26 利用者指示）。初期表示・予測原本・保存DBは書き換えない。
過去実績の訂正で後日の夜間集計・累計が影響する場合は`partial`と対象外の関連日を報告し、暗黙に再生成しない。
本番受入では予測の原本SHA/発行時刻/値の前後一致、実績の最新観測時刻、夜間保存予測、点線/実線、
初期history 0回と明示遷移後1回、Web/専用Jobの固定digest、他Job/Scheduler不変を確認する。
この限定経路ではcontrol probeの30秒待機のsource差分は本番control imageへ反映されない。

表示用bootstrap/historyの既存不整合を一括修復する場合は、利用者の明示承認を受けた一回限りの
`repair_dashboard_views_from_env.ps1 -Stage prepare -StatePath artifacts/deployment_state/<unique>.json`を使う。
既存2artifactのgeneration/metadata/本文をprivate stateへ保存し、保存DBから全履歴を明示生成する。
prepareの差分とSHAをレビュー後、同commitの全必須preflight成功を指定して`-Stage apply`
`-ReviewedStateSha256 ... -PreflightStatePath ...`を一度だけ実行する。保存DB・予測原本・制御計画は書き換えない。
両artifactの本文、原本identity、source epochをnative readbackして初めてverifiedとする。
running/unknownでは`-Stage verify`の読み取りだけを行い、applyを再実行しない。
通常ボタンからこの全履歴修復経路を呼ばない。

時刻はすべてJST。23:00はstandby、01:30はCSV保存→予測生成→計画採用→表示公開、
02:00は採用済み計画を取得して固定した制御、07:00は日中モード復帰を所有する。
予報と制御の設定は `app/runtime/night_soc_time_contract.py` の `NIGHT_CHARGE_START` を変更し、正規の全体デプロイで反映する。既存のジョブ名に含まれる `0230` / `03` はリソース識別子として維持する。
23/07の分離制御は実績DB取込みを行わない。03の監視は06:45以上で打切り、最終standby開始は
06:50未満、外部I/Oは06:55で終了する。手動実績取込みはこの所有権と03開始時の計画を変更しない。
受付日付は日跨ぎでも不変。翌日の予報起動前に当日計画がない場合は当日実績だけを表示し、前日の予測を転用しない。
計画採用と重なった取込みは公開前後のcurrent-plan identity/source epoch不一致で停止する。
DB保存後に停止した場合はactuals_savedと公開失敗を区別し、再取込みを自動実行しない。
強制終了などで未解決のまま残った取込みは、900秒を過ぎると次の取込み(通常の30分周期または手動)が引き継げる（2026-12-26 利用者指示）。
bootstrapとhistoryの近日日付は生成時刻が異なり得る。画面の既存bootstrap優先を維持し、
古い保持範囲のsource revision不一致は、取込み開始時の履歴の作り直しを1回だけ行って解消する。
作り直しに失敗した場合や直後に再び変わった場合は、実績を保存せずに停止する。

`-DeploymentScope control-readonly` は control Job を更新できない（即時エラー）。23/03/07 の image-only 反映は `scripts/deploy_control_jobs_image_only.ps1` を使い、clean worktree と immutable digest を確認した上で、CSV/plan/実機 settings round-trip（60秒保持・read-back 復元）を含む必須 live probe が成功する場合だけ完了とする。probe が失敗したら既存 image へ rollback し、完了扱いにしない。

`-DeploymentScope dashboard` は dashboard Cloud Run service だけを更新する正式な非制御経路です。このscopeではrunner、23/03/07、02:30 forecast job、Scheduler、KP-NET import、Drive backup、機器settingsを変更しません。

`cloudbuild.web.yaml`で`Dockerfile.web`・web依存関係を使用し、現在の画面imageをcacheにしてcommit固定のimageを一度buildします。digestへ解決してserviceのimageだけを更新し、同imageのcreated/ready revision一致とReady=Trueを確認します。既存service account、IAM、env、secretは保持し、環境変数を再構築しません。通常の事前gate、状態記録、browser/API受入、非制御scopeの機器試験非該当条件は省略しません。

```powershell
pwsh -NoProfile -File scripts/deploy_production_from_env.ps1 `
  -DeploymentScope dashboard `
  -SkipPreRelease `
  -StatePath artifacts/deployment_state/production-<開始時刻>.json
```

`-DeploymentScope forecast` は計算用imageを1回buildし、`solar-forecast-daily`を新しいimageへ更新し、検証の成功後に`solar-drive-backup`のimageだけを同じdigestへ合わせる正式な非制御経路です。23/03/07 Job revision、dashboard、Scheduler、KP-NET import、機器settingsを更新しません。Drive backupは実行しません。合格判定ではdeploy前後の23/03/07 Schedulerのschedule/time-zone/targetをread-only比較し、**実効変更が0**であることを必須とします。

```powershell
pwsh -NoProfile -File scripts/deploy_production_from_env.ps1 `
  -DeploymentScope forecast `
  -SkipPreRelease `
  -AdapterProofFixturePath <固定commitのfixture> `
  -StatePath artifacts/deployment_state/production-<開始時刻>.json
```

この`forecast` scopeは明示指定専用です。`auto`は全体反映なので、レビューで変更がforecast-only ownerに限定され、23/03/07を更新しないことが証明できる場合にのみ使用します。

正式入口は明示`forecast`を`deploy_separated_forecast_from_env.ps1`へ渡す。最終merged commitの全必須preflight成功と、そのcommitに固定した`AdapterProofFixturePath`、明示`StatePath`を要求する。`cloudbuild.planner.yaml`で`Dockerfile.planner`だけを一度buildし、固定digestの既存SDK proofを成功・cleanup・専用検証Job復元まで確認してから、`solar-forecast-daily`のimageと既存の`PLAN_SOURCE_REVISION`/`PLAN_IMAGE_DIGEST`だけを更新する。23/03/07、Scheduler、web、IAM、secret、計算条件は変更しない。`solar-drive-backup`は`verification`工程まで不変を必須とし、その成功後の`backup_image`工程でimageだけを合わせる(下記「Driveバックアップ用Jobのimageの付け替え」)。SDK proofは専用settings-roundtrip Jobのテストcommandを一時更新・復元するため、そのJobのrevisionは変わり得るが設定specの前後一致を必須とする。機器SETは実行しない。通常制御Jobのrevisionは維持する。画像buildとSDK proofを別stageで記録し、SDK失敗を理由に成功済みimageを再buildしない。running/unknownからのblind Resumeは禁止する。

計算側と画面の共通表示ロジックを修正した場合は、同じcommitで明示`forecast`と明示`dashboard`を別StatePathで実行する。計算Job実行・表示データ再生成は既存`run_cloud_job_from_env.ps1 -Slot forecast -ExecutionReceiptPath ...`で終端と失敗task 0まで確認する。bootstrapに加え、既存のbounded `/api/dashboard?end_date=...&window_days=...`で請求境界を検証する。機器試験や通常制御Jobの手動実行を追加しない。

`dashboard`と`forecast`はいずれもdeployed control ownerを変更しないため、実機settings round-tripは実行せず、stateの `settings_roundtrip.status` を `skipped_not_applicable` として記録します。これは手動skipではなく、非制御scopeで制御系を触らないための標準契約です。`skipped_manual`、`running`、`failed` をこれと同一視しません。

この例外は`dashboard`と`forecast`に限ります。制御imageを更新する`runner`または`full` scopeでは(`runner`は現在の入口が拒否します)、以下のsettings round-tripを従来どおり必須とし、省略・warning化・任意化しません。

runner/full本番デプロイ後は、設定テストを必ず実行します。この工程はSchedulerを持たない専用Cloud Run Jobで、実機が受け付ける最大`SocChargeMode`である**50%**と強制充電モードを設定し、read-backで強制充電の設定を確認します。保持時間は**60秒固定**で、その後デプロイ直前のcontrolled settings全項目へ復元してread-backします。計画SOCが50%を超えても、これは機器設定の離散値であり、03時ジョブが連続値の計画SOC到達で待機へ切り替えます。強制充電設定、変更、または復元のいずれかが失敗した場合は、復元後に工程を失敗として停止します。

`-DeploymentScope auto`（既定）は`full`と同じ全体反映です。変更ファイルからのscopeの自動推定は廃止しました。画面限定・計算限定は明示指定します。全体反映ではcontrol工程の必須live probeがsettings round-tripを行い、`dashboard`/`forecast`では上記の非制御契約に従って`skipped_not_applicable`とします。

実測から、事前ゲートの待機上限は**5分**、完全デプロイの待機上限は**25分**とします。外側の短い対話タイムアウトで本番工程を終了させず、状態ファイルを監視して完了または失敗を確認します。

### 2.1 buildの再利用とDryRun

全体反映のwrapperは`smoke`工程で公式07時DryRunを1回だけ実行し、Cloud Run executionの4条件を確認します。DryRunを省略する引数はありません。dashboard/forecastの非制御scopeでは07 DryRunを新規実行しません。

3役割のCloud Buildは稼働中のimageをキャッシュ候補として再利用し、`.gcloudignore-separated`で不要なテスト・文書・生成物を送信しません。依存関係を変更した場合はキャッシュ効果が下がるため、通常より長くなることがあります。

### 2.2 失敗・手戻りを減らす実行規約

- 本番へ送る内容は、ゲート実行前に一つのcommitへ固定する。未commit差分のままビルドしない。
- 同一commitでrunnerを複数回ビルドしない。公式ラッパーのキャッシュ利用ビルドを一度だけ行い、外側の待機が切れた場合はCloud Buildの終端状態を確認してから、同じ状態ファイルで再開する。
- 設定往復テストはrunner/fullで専用Jobだけから明示実行する。Schedulerを追加せず、Cloud Runの再試行は0回とし、失敗時に同じ設定変更を自動で重ねない。
- dashboard-onlyではsettings round-tripを起動せず、`skipped_not_applicable`をstateに残し、23/03/07・02:30・Scheduler・機器settingsが変更されていないことをread-onlyで確認する。
- forecast-onlyではsettings round-tripを起動せず、23/03/07 Job revisionが不変、23/03/07 Schedulerの実効設定が前後一致することをread-onlyで確認する。必須SDK proofでは専用検証Jobの設定spec復元を確認する。
- `failed`または`running`の工程を手動で成功へ書き換えない。実機設定が復元済みであることをログから確認した後にのみ、同じ状態ファイルの`-Resume`で未成功工程を再実行する。

### 明示承認された充電・停止・復元の追加受入試験

通常のforecast反映と分けて利用者が実機試験を明示承認した場合は、既存の
`run_cloud_job_from_env.ps1 -Slot settings-roundtrip -TestExecution -SocCycleProbe`
を使う。同commitの成功済み`-PreflightStatePath`と新規`-SocCycleEvidenceDirectory`を渡す。
予報の朝SOCと、試験の現在SOC+1ポイント目標は別々に報告する。
既定は07:15以降、監視600秒+復元240秒を含め22:30より前の完了を要求する。
利用者が今回の時間外実施を明示承認した場合だけ`-SocCycleEarlyNightAuthorized`を渡せる。
この例外も同日00:00以降、全840秒を含め予報起動時刻（現在01:30）より前の完了だけを認める。
03/07の所有時間、23時処理、02:30予報実行へ広げない。flagはexecutionだけへ渡し、Job設定へ保存しない。
必要かつ承認済みなら既存`-SocCycleTemporaryWindow`を使い、充電時間帯を含め初期設定へ完全復元する。
実SOC増加1ポイント以上、forced/standby read-back、復元一致、exact executionの唯一auditが揃うまでPASSにしない。
ログ取得失敗で実機試験を再実行しない。登録スキル`solar-production-acceptance`はこの正規ツールへ案内する。

### 2.3 再現可能な準備・実server検証・復旧の判定

役割分離版のfixtureは、最終merged commitへ固定し、local/remote HEAD一致・clean worktreeを確認した後に
[正規準備wrapper](../../../scripts/prepare_server_adapter_fixture_from_env.ps1)で生成する。
wrapperは `production_env.ps1` 経由で `.env` を読み、
[local準備本体](../../../scripts/prepare_server_adapter_fixture.py)へ渡す。
prepareはCloud接続・本番書込0で、既存fixtureのコピー改変や上書きを行わない。
既存出力があれば別の明示したprivate出力先を使う。fixtureはUUID、基準時計から732日後の対象日、
source commit、環境identity、計算差分SHA（既承認のSHAとは別途照合）、canonical SHAを束ねる。
token・project/resource ID・raw値はGitignored private artifactだけに保持する。
承認noteは既に受領した承認の参照であり、operator pendingやprepare成功を本番操作の許可へ変換しない。

build前にprepareのcommit/環境identity/計算差分SHAを照合する。一つのmetadata field一致やfixture生成成功は
SDK実証ではない。候補planner digestを固定し、同digestの実server proofでSDK版・fixture SHA・exact execution・
全case・native cleanup/Job復元を確認してからbuildを成功とする。
PowerShell flags/quote/receipt guardやSDK harnessを修正した場合は、関連回帰と正規の全体gateを再実行する。
local fake/CLI helpのPASSを本番SDK PASSへ昇格させない。

SDK専用Jobのexecuteには、既存 `PLAN_SOURCE_REVISION` と `PLAN_IMAGE_DIGEST` を今回のfixture commit/digestで
execution単位に上書きする。`--update-env-vars` は [公式execute仕様](https://docs.cloud.google.com/sdk/gcloud/reference/run/jobs/execute)
に従い、保存Jobのenvを変更する経路へ置き換えない。receiptの `source_commit` と `runtime_plan_source_revision` は
ともに今回の40hex commitと一致することを必須とする。source/digest/fixture SHAが一致し12caseがPASSでも、
runtime revisionが古ければ全体成功にはしない。local readerもSDK case結果と `runtime_revision_matches` を別表示し、
全体exit0には両方の一致を要求する。

SDK実executionの終端成功と、Cloud Loggingでのreceipt検索可能時刻は一致するとは限らない。
`run_server_adapter_proof_from_env.ps1`は固定executionのreceipt検索だけを60秒の予算で繰り返す。
他execution・labels欠落を受け入れず、複数receiptは即時停止する。予算切れでも実executionを再実行しない。
失敗時は、同じfilterの再照会でログ反映を確認し、元execution・専用Job復元・cleanupを調査する。
成功済みbuildやSDK書込のblind retry、stateの手動成功化は引き続き禁止する。

分離forecastの設定spec比較は、更新・復元時にgcloudが付け替える
`spec.template.metadata.labels.client.knative.dev/nonce`だけを除外する。
その他のlabel、env、command/args、resources、secret参照、SA等は維持し、制御Jobのgeneration不変も確認する。

| 判定対象 | 成功の証拠と限界 |
| --- | --- |
| image build | Cloud Buildの終端SUCCESSと固定digest。SDK・本番統合の成功とは別 |
| 実server SDK proof | 同commit/digest/fixtureの全case PASS、receipt SHA/native cleanup/復元一致。source修復・browser・実機の成功とは別 |
| source/派生/history | 各journal receiptとnative readback/source epoch一致。最終verifyの成功とは別 |
| 本番全体 | 必須工程のidentity付き成功、同原本、最終verify、browser、control/readback/restore、backupをすべて要求 |

最新状態の確認は [local状態要約](../../../scripts/summarize_production_validation.py)でformal state・proof・repair journalを
読み、工程ごとの `PASS` / `FAIL` / `NOT_RUN` を分ける。state/receiptが不足・未到達・runningの場合は、
未評価項目の値をUNKNOWNとして扱い、不存在・false・成功を推測しない。
SDKがPASSでもcalculationがFAILなら本番全体はFAILで、未着手のcontrol/web/backupをFAIL実行済みと表現しない。
失敗はimage build、SDK実行、receipt取得/解析、source/派生/history、最終verifyのどこかを明記する。
修復のfailed receiptは `failure_frames` に最後8frameまでのtype/basename/function/lineを保存し、
message・locals・絶対path・秘密を出さない。active exceptionが無い空arrayは原因UNKNOWNであり、原因不存在ではない。
成功receiptとそのSHAは診断追加で変更しない。
後続の値をまだ評価していない場合は、その値をUNKNOWNのまま記録する。

同HEADでCloud BuildやDがrunning/unknownなら、新build・新Dをblindに起動せずexact executionの終端を確認する。
成功工程をskipするにはstateのsuccessに加え、commit/digest/fixture/receipt SHAとnative identityが一致する必要がある。
D採用済みなら固定原本と唯一の採用receiptを保持し、正規Resumeで未完投影/history/verifyだけへ進む。
新HEADへ進む場合は新prepare/fixture/formal stateと通常D一回を所有し、旧HEADのD・承認SHA・採用receiptを流用しない。
失敗stateやunknownを手でsuccessへ書き換えない。

校正のprovider gap、actual/pack/trace不一致、原本不足、未復元device状態は既存STOP条件のまま。
今回利用者が明示承認した[R03の未採用9/20 satellite gap限定例外](../architecture/pv_clear_ghi_new100/release_remediation/steps/R03-derived-history.md)だけは、
修復actual26 SHA・source48/旧35/修復13・採用raw/current・selected pack/原本の必須検証を保持し、
9/20を `journal.stages.verify.calibration.dates` の `pending_satellite_hour_missing` として残して受入を進める。
selected日のgap、retained actualgap、理由不明の未読、不一致は例外対象外で停止する。
pending日と理由を最終報告へ必ず列挙し、衛星値の補完・0埋め・非晴天認定・歴史校正完了の宣言を行わない。
他のstage/実機安全条件は免除せず、未実施deployment工程をPASSへ昇格しない。
未回答の提案・待機中operator判断を許可としてResumeや実機probeを進めない。

## 3. Windowsで途中終了した場合の再開

### 03時監視再開の限定した追加構成（2026-12-04）

利用者が監視Job分離と運用開始を明示承認した場合は、同commitの制御反映と必須live probe成功後に、
`configure_charge_resume_from_env.ps1`のprepare→レビュー→apply→verify→配送専用probeを使用する。
詳細は[監視再開の運用設計](../architecture/CHARGE_RESUME_ROLLOUT_JA.md)に従う。
既存image-only wrapperはqueue/IAM/Schedulerを作成できないため、この専用wrapperだけを追加構成の入口とする。
03 Jobへ予約用環境と限定IAMを追加し、専用queueと06:45の独立停止Schedulerを作る。
23/07・予報計算・Webへの制御資格情報・DB書込み・leaseは追加しない。
同commitの全必須preflight、固定control digest、実測速度の入力SHA、private stateを必須とする。
applyのrunning/failedや配送probeの受付不明は再実行せず、同じtask/executionを照合する。
配送probeは08:00〜21:59の期限切れ03リクエストだけを使用し、実機試験の代わりにはしない。

まず元のstateを読み、exact Cloud Build/Cloud Run executionの終端・設定復元をread-only確認します。`status=complete`は全工程完了の判定であり、中断stateを再開する前提ではありません。`failed`、`running`、`skipped_manual`は成功扱いにしません。dashboard/forecast scopeの`settings_roundtrip=skipped_not_applicable`だけは、そのscopeの正規の非該当状態です。

元のcommit/layout/scope/状態ファイルを保持して再開します。`-Resume`はJSON内の明示的な`success`工程だけをスキップし、Cloud側の現在状態から成功を推測しません。0節と2.3節のidentity/receipt照合も必要です。元の明示scopeがdashboardなら、再開でも同じscopeを指定します。

分離全体反映では、開始時の`-ApprovedCalculationPatchSha256`、`-AdapterProofFixturePath`、`-MonitoringRepairStatePath`、`-ReviewedRepairStateSha256`などの承認・fixture引数も保持する。state pathだけでこれらの入力が自動復元されると仮定しない。開始時の正規コマンドへ`-Resume`を追加し、同じ`-StatePath`を明示する。時間外操作の承認は今回の再開にも適用できることを確認し、旧セッションの一回限り承認を流用しない。

画面限定の再開例:

```powershell
pwsh -NoProfile -File scripts/deploy_production_from_env.ps1 `
  -DeploymentScope dashboard `
  -Resume `
  -StatePath artifacts/deployment_state/production-<開始時刻>.json
```

`WORKING/QUEUED`又は非終端のexecutionがある間は再開せず、監視を続けます。Cloud側だけで成功を確認した未記録工程も、stateを手動成功化したりblindに再実行したりしません。既存の正規復旧・照合手順で解消できない場合はその境界で停止し、最小修正をレビュー・検証します。

build・Job・取込み・バックアップの工程を手動で省く引数は2026-12-27に廃止しました。工程の再利用は`-Resume`のsuccess判定だけで行います。

## 4. 本番反映の合格条件

### 6本のSchedulerの起動権限の確認と修復

6本の予定について、呼び出し先のジョブ、呼び出しに使うサービスアカウント、ジョブ単位の権限をまとめて確認する。
既定と `-ValidateOnly` は読み取りだけである。`-Repair` は欠けている権限をそのジョブにだけ付け、読み直して確かめ、
結果を `artifacts/deployment_state/scheduler-access-<時刻>.json` に残す(本番の変更なので利用者の承認を得てから行う)。
呼び出し先やサービスアカウントが想定と違う予定には、権限を付けない。

```powershell
pwsh -NoProfile -File scripts/check_scheduler_job_access_from_env.ps1 -ValidateOnly
pwsh -NoProfile -File scripts/check_scheduler_job_access_from_env.ps1 -Repair
```

06:45の予定 `solar-charge-deadline` は上書き指定を付けて03ジョブを起動するため、必要な権限は
`roles/run.jobsExecutorWithOverrides` である。ほかの5本は `roles/run.invoker` を確認する。
予測には下記の個別スクリプトもある。

### 予測Schedulerの認可修復

02:30 forecast SchedulerがHTTP 403で失敗し、予測Job本体の手動実行が成功する場合は、
Scheduler用service accountの`roles/run.invoker`欠損を疑う。認可状態の検証と修復には、
`.env`を直接展開せず次の専用ラッパーだけを使用する。

```powershell
pwsh -NoProfile -File scripts/repair_forecast_scheduler_access_from_env.ps1 -ValidateOnly
pwsh -NoProfile -File scripts/repair_forecast_scheduler_access_from_env.ps1
```

修復後は`-ValidateOnly`を再実行し、Schedulerを1回実行してCloud Run executionの
`Completed=True`、`ResourcesAvailable=True`、`Started=True`、`ContainerReady=True`と
failed task 0を確認する。この修復は23/03/07 Job、機器settings、control collectionを変更しない。

### DriveバックアップSchedulerの認可修復

01:10のDriveバックアップSchedulerが権限エラー(状態コード7)で失敗し、Jobの実行が1件も作られない場合は、
Scheduler用service accountの`roles/run.invoker`欠損を疑う。本番ラッパーは権限設定を行わないため、
別の方法でJobを作り直した後は権限が付かない(2節の一覧の反映で新規作成した場合は付く)。2026-12-26にこの状態(定時実行が権限エラーで失敗し、Jobの実行が1件も残っていない)を確認し、権限を付与した。
検証と修復には、上記の6本まとめての確認スクリプトを使用する。

```powershell
pwsh -NoProfile -File scripts/check_scheduler_job_access_from_env.ps1 -ValidateOnly
pwsh -NoProfile -File scripts/check_scheduler_job_access_from_env.ps1 -Repair
```

Schedulerの呼び出し先がDriveバックアップJobでない場合は、権限を付けない。
`-Repair`は6本のうち欠けている権限をすべて付けるため、先に`-ValidateOnly`の結果で対象を確認する。
ジョブの定義、機器settings、control collectionは変更しない。

### Driveバックアップ用Jobのimageの付け替え

明示`forecast`の反映は、検証に成功した後の最後の`backup_image`工程で、同じ検証済みimageへ`solar-drive-backup`のimageだけを自動で合わせる。
`forecast`の反映の承認にはこの付け替えを含む。バックアップが実行中、または付け替えに失敗した場合も、予測の反映は成功のまま戻さない。
stateの`backup_image`を`deferred`とし、理由とやり直しの命令を警告で表示する。やり直しは、元の命令に`-Resume`を付けて再実行する
(この工程だけが動く。同じcommitの作業ツリーが必要)か、下の命令を直接実行する。直接実行は本番の変更なので利用者の承認を得てから行う。
command、args、memory、環境変数、secret参照、service account、Schedulerは変更しない。

```powershell
pwsh -NoProfile -File scripts/repin_drive_backup_image_from_env.ps1 -ValidateOnly
pwsh -NoProfile -File scripts/repin_drive_backup_image_from_env.ps1 -Apply
```

- 予測Jobが記録している`PLAN_SOURCE_REVISION`/`PLAN_IMAGE_DIGEST`と実際のimageが一致する場合だけ使う。新しいbuildは行わない。
- バックアップが実行中・未完了なら変更前に終了する。終われば再実行できる。01:10の定時実行の前後は避ける。
- 読み戻してimageの一致とそれ以外の設定の不変を確かめ、結果を`artifacts/deployment_state/drive-backup-image-*.json`へ残す。
- 反映後は`scripts/run_drive_backup_cloud_from_env.ps1`で1回実行し、成功を確認する。

### クラウドの保存量を抑える設定

どちらも既定は読み取りだけである。

```powershell
pwsh -NoProfile -File scripts/apply_firestore_index_exemptions_from_env.ps1 -ValidateOnly
pwsh -NoProfile -File scripts/cleanup_container_images_from_env.ps1 -ValidateOnly
```

- 索引: 検索に使わない夜間計画の詳細と天気予報の本文だけを外す(`-Apply`)。データは消えず、文書単位の読み取りも変わらない。
  これらの項目を検索条件に使う変更をする場合は、先に一覧から外して索引を戻す。
- image: 使用中のものと、種類ごとの最新1版だけを残す(2026-12-28 利用者指示)。明示`forecast`と`dashboard`の反映が
  成功すると、正規の入口が自動で掃除する。掃除に失敗しても反映は成功のままで、警告と手動の命令を表示する。
  それより古い版へ戻す必要がある場合は、該当commitから作り直す。

### 失敗のメール通知の設定

Cloud Run ジョブの実行失敗、Cloud Scheduler の起動失敗、Driveバックアップの累積ファイルの作り直し(ジョブは成功)をメールで知らせる。通知だけを行い、制御や配備の条件にはしない。
実績取込み(`solar-actual-import`)だけは、その後の01:30の予測ジョブが成功しなかった場合に限り、
02:00(JST)に知らせる(Cloud Run標準の指標を使うPromQL条件。ログ指標は作らない)。
取込みジョブの成功は、実績がまだない場合の正常終了を含むので、回復に数えない。
`-ValidateOnly` は、この式も読み取り専用の照会で確かめる。
宛先は `.env` の `ALERT_NOTIFICATION_EMAIL` で指定する。設定は本番の変更なので、利用者の承認を得てから行う。

```powershell
pwsh -NoProfile -File scripts/setup_failure_alerts_from_env.ps1 -ValidateOnly
pwsh -NoProfile -File scripts/setup_failure_alerts_from_env.ps1
```

再実行すると同じ名前の通知先とポリシーを更新する(増えない)。ジョブや予定の名前を増やした場合は、
スクリプトの一覧に足して再実行する。反応の内容は[トラブル別の反応一覧](TROUBLE_RESPONSE_JA.md)の8章を参照する。

### runner / full

次のすべてを確認します。

- 23時、03時、07時の3ジョブが意図した最新イメージへ更新されている
- 変更した非機密環境変数が対象ジョブへ反映されている
- SchedulerがAsia/Tokyoで有効
- Scheduler時刻が23時=`0 23 * * *`、07時=`0 7 * * *`。予報・充電制御のcronと制御のtimeoutが `python -m app.runtime.night_soc_time_contract` の出力に一致する。現設定では `30 1 * * *`、`0 2 * * *`、17700秒。
- Secret値を出力していない
- settings round-tripが成功し、元settingsへの復元read-backが成功している
- DryRunが完了している
- Cloud Run smokeの最新executionで `Completed=True`、`ResourcesAvailable=True`、`Started=True`、`ContainerReady=True` を確認している

DryRunは公式ラッパーで実行します。

```powershell
pwsh -NoProfile -File scripts/run_cloud_job_from_env.ps1 -Slot 07 -DryRun
```

非同期実行の受付だけで成功扱いにせず、最新executionの `Completed=True`、`ResourcesAvailable=True`、`Started=True`、`ContainerReady=True` を確認します。読み取り専用の診断で識別子を取得しても、報告やチャットには記載しません。

### forecast-only

次のすべてを確認します。

- stateの `jobs.status=success`
- stateの `settings_roundtrip.status=skipped_not_applicable`
- `solar-forecast-daily`が今回buildした計算用imageへ更新されている
- stateの `backup_image.status=success`(`solar-drive-backup`も同じdigest)。`deferred`なら予測の反映は成功しているが、付け替えが残っている。`reason`を確認して後でやり直す
- 23/03/07 Job revisionがdeploy前後で不変。settings-roundtrip JobはSDK proof後の設定specの復元一致
- forecast Schedulerを明示skipした場合、そのschedule/time-zone/targetが不変
- 23/03/07 Schedulerはdeploy前後のschedule/time-zone/targetが一致し、実効変更0
- 機器settings/device stateを変更していない
- Secret値を出力していない

### dashboard-only

forecastで表示用データを更新した場合もbrowser受入を別判定する。
`scripts/check_dashboard_browser_from_env.ps1` を失敗再発防止ルールの引数で実行し、
初期表示・全て→1ヶ月・mobile・console・履歴遅延取得のreceiptとPNGを確認する。
browserのFAIL/INCONCLUSIVEをHTTP 200やJob成功で上書きしない。

次のすべてを確認します。

- stateの `dashboard.status=success`
- stateの `settings_roundtrip.status=skipped_not_applicable`
- dashboard Cloud Run service が今回のcommitからbuildしたrevisionを提供している
- 23/03/07、02:30 forecast job、Schedulerの設定・revisionがこのdeployで変更されていない
- 機器settings/device stateを変更していない
- production APIで対象期間のforecast/actual/provenanceが期待どおり返る
- browserで履歴forecast-vs-actualと予想SOCが表示される
- Secret値を出力していない

## 5. commit / push前

デプロイ中にラッパーを修正した場合は、関連テストだけでなく全体回帰を再実行します。

```powershell
python -m pytest
python scripts/security_check.py
git diff --check
git check-ignore .env
git status --short
```

本番反映内容とコミット内容が一致していることを確認してから、対象ファイルだけをstage、commit、pushします。push後はローカルHEADとremote追跡HEADの一致、およびcleanな作業ツリーを確認します。

## 禁止事項

- ValidateOnlyやテストを実施せずにデプロイする
- 成功ログのない工程を推測でスキップする
- credential-bearing commandを手組みする
- `.env`、Secret値、project番号、resource IDをtracked fileや報告へ記載する
- DryRunの受付だけで本番検証成功と判断する
- 失敗したビルドや状態不明のイメージをジョブへ反映する
- 状態ファイルの `running` または `failed` を手動で `success` に書き換える
- dashboard/forecastの非制御scopeでsettings round-tripや23/03/07の手動実行を追加して「検証」を代替する
