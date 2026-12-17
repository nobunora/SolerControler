# 夜間充電開始時刻の単一設定化：再調査と実装対象

調査日：2026-12-17 JST。対象：`release/tepco-meter-calibration-20261214`、`176fd0635941ae2cd7fcd3877205d76f86f557a1`。

詳細：[クラス・関数・変数・保存キー・テストsymbolの変更台帳](2026-12-17-night-charge-start-symbol-inventory-ja.md)。新規名は提案、現存symbolはsource照合済みとして区別している。

実装には[最新の実装仕様](2026-12-17-night-charge-start-implementation-plan-ja.md)を使用する。ここに残る旧案より優先する。

**再照合後の実装案は、既存 `night_soc_time_contract.py` の開始定数1個に集約する。** 下記の設定JSONや新規クラスを前提とした記述は旧案。最新の変更範囲、表示経路で追加確認した箇所、既存テスト220件の結果は上記変更台帳の第1節を参照する。

**制約見直し（2026-12-17）：設定digestの完全一致、新metadata欠落、予定開始前という理由で新たに充電・監視再開を止める提案は撤回した。** 変更は既存固定値の単一設定への置換・必要な時間窓の拡張を中心とし、既存の正常経路を狭めない。詳細は末尾の「過剰な安全策の点検」を参照。

## Result

**FAIL：現行実装は開始時刻1項目の変更に連動しない。** 下記は実装前の調査記録であり、設定・制御・本番Schedulerは変更していない。

- 利用者からの確認済み条件：冬期の暖房負荷により、夜間SOC充電に使える電力が不足する。この原因を未確認扱いに戻さない。本調査で電力を再測定したという意味ではない。
- 今回の希望：予報Jobを02:30から01:30、充電制御Jobを03:00から02:00へ前倒しする。
- 将来要件：開始時刻の入力を1項目にし、予報・計算・制御・再開予約・timeout・Scheduler・運用ガードを連動させる。
- 06:45監視終了、06:50最終standby開始限界、06:55制御I/O終了、07:00日中モード復帰は維持する。
- 今回の作業範囲は再調査・変更箇所の特定・記録。実装、PR merge、本番反映、実機試験は未実施。

## Expected：唯一の入力と導出契約（未実装の推奨案）

新規 `config/night_charge_schedule.json` の `charge_start_time`（JSTの厳密な`HH:MM`）を唯一の運用入力とする。今回の希望値は`02:00`。JSONにschema versionを持たせても、利用者が通常変更する時刻は1項目だけとする。

| 項目 | 導出規則 | 現在03:00 | 希望02:00 |
| --- | --- | --- | --- |
| 制御Scheduler | 開始時刻をcronへ変換 | `0 3 * * *` | `0 2 * * *` |
| 予報Scheduler | 開始30分前、JST | `30 2 * * *` | `30 1 * * *` |
| 計画の充電窓 | 開始〜06:45 | 3時間45分 | 4時間45分 |
| 制御task timeout候補 | 06:55−開始時刻 | 14,100秒 | 17,700秒 |
| 再開予約・origin検証・再開入口 | 当日の開始時刻以上、既存締切未満 | 03:00以上 | 02:00以上 |
| 曲線・elapsedの時間上限候補 | 監視窓＋既存の15分余裕 | 14,400秒 | 18,000秒 |
| 旧制御開始前後の更新禁止窓 | 開始−15分〜開始＋15分 | 02:45〜03:15 | 01:45〜02:15 |
| 夜間SOC cycle試験 | 復元完了が予報開始より前 | 02:30より前 | 01:30より前 |

timeoutと曲線上限は実装時に検証する候補式であり、現行の保護契約を既に変更したという意味ではない。特に14,100秒延長は明示的な保護契約変更として扱う。

### 読み取りと依存方向

1. 新規 `app/configuration/night_charge_schedule.py` はローカルJSONの読込・形式検証のみを担当する。runtime・forecasting・storageをimportしない。
2. 既存 `app/runtime/night_soc_time_contract.py` を実行時刻の唯一の契約として維持し、開始・終了datetime、分/秒差、時間帯との交差区間などを導出する。既存cutoff定数を別ファイルへ複製しない。
3. 新規 `scripts/resolve_night_charge_schedule.py` は同じPython契約を呼び、cron・timeout・運用ガードをJSONで出力する。PowerShell側に時刻計算の別実装を作らない。
4. 各PS1はresolverの結果を読む。個別スクリプト引数・環境変数・デフォルト値へ開始時刻を重複して置かない。
5. 設定は起動時の固定値として1回解決する。Web表示のためにDBや履歴を読んで設定を推測しない。

既存`KP_NIGHT_CHARGE_WINDOW_START`（23:00）や`operation_conditions.json`の終了時刻は機器の設定時間帯であり、forced制御の開始時刻とは別概念。これらを単一入力に流用したり、同時に02:00へ変えたりしない。

### 入力範囲

- 分単位で扱い、02:30等もhour比較へ丸めない。Asia/Tokyoを使用する。
- 初回は「予報開始・制御開始・06:45締切が同じJST日付」の範囲に限定する。予報開始が前日となる開始時刻は、日跨ぎ仕様を追加検証するまで拒否する。
- 開始が締切以上、形式不正、設定欠落、準備・SOC取得・mode操作の必要予算を確保できない時刻は明示エラーにする。黙って03:00へ戻さない。
- 23/07は独立実行を維持する。新しい設定ファイルの不備で23のstandbyや07の日中復帰まで起動不能にしないよう、03専用設定は必要箇所で遅延解決する。

## Observed：変更箇所

リンク先行番号は調査commit時点。各行を実装時のチェックリストとして使う。

| 区分 | ファイル・symbol | 確認した現状と必要変更 |
| --- | --- | --- |
| 新規設定 | `config/night_charge_schedule.json`、`app/configuration/night_charge_schedule.py` | 唯一の開始入力と厳格なローダーを追加。現時点では存在しない |
| 共通時刻 | [night_soc_time_contract.py](../../../app/runtime/night_soc_time_contract.py#L16) | 締切は既に集約済み。開始時刻と導出値をここから提供。06:45/06:50/06:55/07:00は動かさない |
| 充電容量 | [night_charge_capacity.py::simulate_night_charge_capacity](../../../app/energy_plan/night_charge_capacity.py#L38) | `range(3,7)`、`hour-3`、`hour-2`、`3.75`を開始・締切との区間交差へ変更。2時台の負荷・PVも必須入力にする。欠測を0で補わない |
| 最適化 | [optimization.py::run_current_optimizer](../../../app/energy_plan/optimization.py#L256) | `time(hour=3)`、elapsedの3.75時間上限、到達時刻・容量計算を共通窓へ。`elapsed_hours_after_03`は既存契約として扱い、無断改名しない。新しい意味はschedule metadataと併記する |
| 入力SOC | [workflow.py::_load_execution_context](../../../app/energy_plan/workflow.py#L837) | `target_start=...hours=3`を変更。standby観測の採用期限を実際の開始時刻へ合わせる |
| 保存夜間予測 | [night_soc_projection.py](../../../app/energy_plan/night_soc_projection.py#L16) | `latest_night_soc_observation`、`build_night_soc_projection`の開始、観測期限、開始後の再計算拒否、到達時刻、`charge_start_time`を同じ契約から導出 |
| 電力量換算 | [battery_dispatch.py::night_charge_ac_kwh](../../../app/energy_plan/battery_dispatch.py#L25) | 03係数fallback、3〜6時の積分を実際の区間へ。半時間開始・終了の部分時間を扱う |
| 直接呼出し | [energy_model.py](../../../app/energy_plan/energy_model.py#L435)、[soc_cost.py](../../../app/energy_plan/soc_cost.py#L635) | 充電換算と容量シミュレーションへ同じ窓を渡す。scenario計算も対象。暖房負荷を差し引く既存5kW上限は維持 |
| empirical再計算の直接caller | [empirical_planning.py::prepare_empirical_planning](../../../app/energy_plan/empirical_planning.py#L156)、[clear_ghi_adapter.py](../../../app/energy_plan/clear_ghi_adapter.py#L87)、[workflow.py](../../../app/energy_plan/workflow.py#L1072) | `compute_night_charge_target`の窓引数を中継。empirical処理は`night.result`/`result_payload`を上書きするため、初回計算だけ変更して終わらせない |
| 予約policy | [charge_resume_policy.py](../../../app/runtime/charge_resume_policy.py#L49) | `now.hour<3`を分単位の開始比較へ。`validate_night_curves`と`adaptive_night_duration`の14,400秒上限も窓に対応 |
| 予約dispatch | [charge_resume_dispatch.py::dispatch_from_env](../../../app/runtime/charge_resume_dispatch.py#L86) | `origin.hour<3`を変更。実際の充電開始時刻と開始SOCを再予約で保持する |
| 再開入口 | [separated_runtime/control.py::run_resume](../../../app/separated_runtime/control.py#L72) | `now.hour<3`を変更。immutable版の監視だけを再開し、forced再設定を増やさない |
| 初期制御・期限 | [cloud_job.py::_monitor_partial_forced_and_stop](../../../app/runtime/cloud_job.py#L230)、[slot_orchestration.py](../../../app/runtime/slot_orchestration.py#L80) | 既存の締切・安全停止・retryを維持し、必要な時刻を予約へ伝播する。通常開始の新しい下限gateは追加しない。現状の上限だけのpredicateを欠陥とは扱わない |
| 曲線採集 | [measure_fastest_charge.py::measure_night_curves](../../../scripts/measure_fastest_charge.py#L73) | `180<=minute<405`と14,400秒上限を変更。旧3時開始の履歴を当時の開始条件で保持し、新2時台を切り捨てない |
| backtest | [backtest_charge_resume.py](../../../scripts/backtest_charge_resume.py) | 既存データで新窓と再開policyを比較。外挿・不完全曲線の採用を許可しない |
| 原本出力 | [result_builder.py::_build_energy_model_output](../../../app/energy_plan/result_builder.py#L134) | 開始・締切・timezone・schedule schema/識別値を原本へ記録。projectionがunavailableでも時刻契約は保存する |
| 計画採用 | [separated_runtime/plan.py::PublishedPlan](../../../app/separated_runtime/plan.py#L16)、[planner.py::main](../../../app/separated_runtime/planner.py#L176)、[control.py::_validate_current_plan](../../../app/separated_runtime/control.py#L22) | 現在の日付・SHA・freshness等の検証を維持する。時刻情報は監査用に記録できるが、metadata欠落・config digest差だけで現在有効な計画を新たに拒否しない。整合は反映時に実効時刻を照合し、保存原本は書き換えない |
| SchedulerとJob | [deploy_gcp_jobs.ps1](../../../scripts/deploy_gcp_jobs.ps1#L723) | 2つのcron、timeout、説明文字列をresolver出力へ。Job名と`CLOUD_JOB_SLOT=03`は維持 |
| 制御image | [Dockerfile.control](../../../Dockerfile.control#L6) | 現在は`config`をCOPYしていない。新しい設定ファイルだけを追加COPYし、依存を増やさず読めることをbuild時確認 |
| planner/legacy image | [Dockerfile.planner](../../../Dockerfile.planner#L9)、[Dockerfile](../../../Dockerfile#L14) | 既に`config`をCOPY。共通JSONを含むこととconfig digestを確認 |
| 分離更新 | [deploy_control_jobs_image_only.ps1](../../../scripts/deploy_control_jobs_image_only.ps1#L164)、[deploy_separated_runtime.ps1](../../../scripts/deploy_separated_runtime.ps1#L286) | 前者はimage/entrypoint更新のみ。後者にも2cronとtimeoutを一括整合させる既存stageはない。単一入力の反映stageとread-backが必要。image-only経路を無断でScheduler更新へ拡大せず、正規wrapperに対象を明示したstageを追加する |
| 更新禁止時間帯 | [deploy_separated_runtime.ps1](../../../scripts/deploy_separated_runtime.ps1#L290) | 165〜195分固定を開始±15分へ。移行時は旧・新両方のowner窓を尊重 |
| 夜間試験 | [run_cloud_job_from_env.ps1](../../../scripts/run_cloud_job_from_env.ps1#L54) | 150分固定の終了限界・エラー文を予報開始へ連動。実機試験の明示承認は引き続き必要 |

### 変更を広げない箇所

- [forecast_job.py::_target_date](../../../app/runtime/forecast_job.py#L20) は06:45基準で日付を決める。01:30への前倒しだけでは変更不要。同日・月末・閏日回帰は必要。
- [operation_conditions.json](../../../config/operation_conditions.json#L28) の機器設定終了時刻、`KP_NIGHT_CHARGE_WINDOW_START=23:00`、23/07のmode-only処理は開始入力へ機械的に置換しない。
- [operations/domain.py::extract_hourly_forecast_from_plan](../../../app/operations/domain.py#L22) は保存済み夜間SOCをhourキーで読む。開始3時の固定はないため、原則はデータ整合の回帰対象。
- [dashboard/schedule.py](../../../app/dashboard/schedule.py#L76) と [dashboard.js::renderConstraintGantt](../../../static/dashboard.js#L409) は表示経路。新計画の開始・終了情報が既存read modelまで届くか確認し、欠落する場合だけ最小修正。現在設定で過去表示を再計算しない。
- READMEやコメントの「03」は識別子・歴史の記述もある。一括置換しない。開始時刻を意味する運用文言だけ導出または更新する。

## データ経路と反映時の整合

現行分離経路：Scheduler → `planner_job_main.py` → `forecast_job.generate_forecast_plan`（CSV・DB更新・天気入力）→ energy model → immutable原本とFirestore current/version → Scheduler → `control_job_main.py` → current plan取得 → realtime SOC → forced/read-back → Cloud Tasksによる同じ版の監視再開 → 06:45停止処理 → 独立07 Job。

表示経路：採用原本 → 既存projection/read model → dashboard/bootstrap・時間別予測。設定変更のために新しいHTTP要求・履歴scanを増やす必要はない。

「1変数を変更」はソース入力の話であり、JSON編集だけで稼働中のCloud Schedulerやimmutable imageが更新されるわけではない。正規wrapperで反映して初めて有効になる。

実装する反映stageには次を要求する。

1. 旧Scheduler・timeout・image・採用計画の時刻契約を読み、旧新の競合しない時間帯でのみ反映する。既存実行・予約を盲目的に再投入しない。
2. 同じ設定からplanner/control image、計画、2つのcron、timeoutを用意する。設定内容またはdigestをstate/原本/起動ログへ記録する。
3. 実行中に不整合な組合せを使わせない反映順を決める。新plan取得前のcontrol更新や旧imageのまま新cronを有効にすることを成功扱いにしない。
4. stageごとのsuccessをstateへ保存し、外側timeout時は同じstateをread-only照合して再開する。Scheduler・Job timeoutを含む変更の一部成功を検出する。
5. 2cron、Asia/Tokyo、Job target、timeoutと実効開始時刻を反映時にread-backする。digestは追跡用であり、通常制御の新しい許可条件にはしない。
6. 同じ夜の再開予約は当初のimmutable版・実起点を保持する。設定を後ろへ変更しても既存予約を新しい開始下限で拒否しない。既存の稼働中実行の照合手順を使い、別の運用停止機構を追加しない。
7. 過去原本・forecast run ID・SHAは再発行しない。旧計画に新metadataがないことだけで読取・既存条件での制御を拒否しない。

## 歴史的障害の保護

[保護規約](../../current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md)に従い、以下は実装前に引用commitも読み、変更説明・追加回帰を揃える。今回は保護symbolを編集していない。

- 14,100秒固定・retry 3回・300秒待機（`EVIDENCE_20260909_JOB03_RETRY`）。timeout式への置換は契約の意図的変更であり、承認済みとみなさない。
- `night_soc_time_contract.py`と23/03/07の独立性。新設定欠落でも23/07を巻き添えにせず、遅い03書込みが07を上書きしない。
- 監視再開は同じ原本版・開始SOC/時刻を維持し、再開時にforcedを書き直さない。
- realtime SOC単発失敗で早期停止しないこと、UNKNOWN設定結果を盲目的にretryしないこと。
- 原本とprojectionの同一性、夜間SOC欠測と実測0の区別、既存の履歴表示。

## Checks performed / Failure evidence

初回再調査時：clean worktree、git差分、対象symbolのCodebaseMemory直接edge、上表のsource/config/Dockerfileと関連テスト・運用規約を確認した。この時点ではクラウド照会・実機操作・動作テストは実施せず、文書だけの追加だったためアプリ品質gateやpytestも再実行していなかった。その後のテスト再実行は下の「追加照合」に記録する。

同じ会話の前回調査（同じsource commit）の記録として、以下がある。今回の新規実行結果ではない。

- 既存関連pytest 310件＋時刻所有権3件がPASS。新しい開始設定の連動を検証したテストではない。
- `reserve_time(now=02:00, ...)`は`None`、容量計算は2時台の入力を渡してもhourキー3〜6のみ。
- Ruff、Import Linter 3契約、mypy、構文、security_checkが通過。Oxlintの既存の冗長spread警告1件は時刻問題と無関係。

## 必要な回帰テスト（未実施の実装完了条件）

- 開始03:00・02:00・02:30をパラメータ化。正規JSONの1項目だけを変え、PythonとPS1が同じcron・timeout・窓・運用ガードを得ることを検証する。テスト内で別の開始値を再定義するだけでは不十分。
- 2時台の暖房負荷を含む同じ時系列から充電可能量・朝SOC・購入電力量・費用・保存予測を比較する。5kW全体枠を越えず、家庭消費を二重控除しない。実データfixtureを使う際は原本CSV読込から通す。
- 部分時間（02:30〜03:00、06:00〜06:45）、開始直前/同時/直後、締切直前/同時/直後、欠損負荷・PV、開始後再計算拒否、初期SOC 0、目標到達済みを検証する。
- 2時台の予約・実行・再予約・起点保持、4時間超の曲線、queue失敗/未設定、SOC取得連続失敗、当日plan不在、予約不可時の継続監視とtask timeoutを検証する。
- 3時開始の旧原本・旧曲線を新しい2時開始として読み替えない。plan/runtime/Scheduler不一致、途中反映、同一state resumeを検証する。
- `Dockerfile.control`で設定が読め、設定不正でも23/07が起動できることを検証する。
- 既存対象：`test_night_soc_projection.py`、`test_forecast_calendar_boundary.py`、`test_charge_resume_candidate.py`、`test_charge_resume_dispatch.py`、`test_night_charge_curves.py`、`test_charge_resume_provisioning.py`、`test_production_deploy_scripts.py`、`test_cloud_job_runner.py`、`test_separated_runtime.py`、`test_separated_release_contract.py`。固定cron/14,100秒assertは単純削除せず、導出値と不変安全締切のassertへ置換する。
- 原本・表示対象：`test_empirical_planning_integration.py`、`test_forecast_snapshot.py`、夜間SOC/時間別表示Nodeテスト、`test_night_soc_protected_contract.py`。過去日の保存値、追加HTTP要求なし、初期bootstrapの履歴lazy契約も維持する。
- テスト前に`code-quality-audit`と固定品質gateの適用チェックを行う。リリース時は正規preflightと別途承認された実機受入を完了する。

## CodebaseMemory queries

- CLI `index_status --project C-VSC-SolerControler`：ready、indexed_at `2026-12-16T19:11:23Z`、9,147 nodes / 37,705 edges、watcher_disabled。前回明示更新済みでsource HEADは同じ。古い共有artifactをfreshと誤認していない。
- `query_graph`：`MATCH (a)-[r:CALLS]->(b) WHERE b.name IN ['simulate_night_charge_capacity','build_night_soc_projection','night_charge_ac_kwh','reserve_time','dispatch_from_env','run_resume'] RETURN a.qualified_name,b.qualified_name LIMIT 45`。19件。optimizer/soc_cost/result_builder/controlと直接テストへのrouteを確認。
- 解析制約：partial 14、unusable 0、skipped 0。PS1の一部はpartialのため、Dockerfile・PS1の実行行をsourceで確認した。`.env`等の除外は維持。graphは最終証拠としない。
- 一時CLIのみ。処理後に残存CodebaseMemoryプロセスがないことを確認する。今回のcompleted文書は索引対象外であり、これだけを理由に共有artifactを再生成しない。

## Additional files read / Files modified

- 追加参照：表の実装・Dockerfile・関連テスト、`config/operation_conditions.json`、`app/configuration/environment.py`、`app/separated_runtime/plan_store.py`、`docs/README.md`、agent working/token/bridge/report/shared graph/protected規約。全source・全docs走査はしていない。
- リポジトリ変更：この調査文書のみ。再発見用のユーザーメモも、利用者の「忘れないように記録」依頼に基づき別途追加する。

## 2026-12-17 追加照合：テストと検証経路の漏れ

利用者の「本当にもう見落としはない？テスト関連もチェック済み？」を受けて再照合した。**前回一覧は完全ではなく、次の追加対象が見つかった。** 以下は上の実装一覧・回帰条件へ追加する。動作実装は変更していない。

| 追加対象 | 確認した証拠 | 必要な対応・関連テスト |
| --- | --- | --- |
| [run_kpnet_soc_setting_probe_from_env.ps1::Assert-SocProbeWindow](../../../scripts/run_kpnet_soc_setting_probe_from_env.ps1#L28) | 別のSOC設定試験にも165〜195分の禁止窓が存在する | 開始±15分を共通resolverへ連動。`test_release_probe_safety.py::test_soc_one_shot_never_bypasses_owner_transition`も新旧境界をパラメータ化。既存の03:05/03:15ケースだけでは02時開始を保護できない |
| [kpnet_soc_cycle_probe.py::probe_window_allowed](../../../scripts/kpnet_soc_cycle_probe.py#L53) | PS1の外側だけでなくPython側も`2*60+30`固定 | PS1と同じ予報開始を使い、840秒の試験・復元予算全体が前に収まることを確認。`test_soc_cycle_probe.py::test_probe_window_preserves_03_and_07_ownership`の02:15許可/02:16拒否等も設定から導出。起動時だけでなく復元完了境界を検証 |
| [verify_separated_runtime_parity.py::ReplayClock](../../../scripts/verify_separated_runtime_parity.py#L29) | 再現時計が`T03:00:00+09:00`固定 | 新開始・部分時間の検証もできる時計にする。旧原本を使う比較は当時の窓を明示し、古い時計を現行設定へ無条件置換しない。baseline同等性と新時刻契約の検証を区別 |
| [prepare_server_adapter_fixture.py::CALCULATION_PATHS](../../../scripts/prepare_server_adapter_fixture.py#L19)、[verify_calculation_source](../../../scripts/verify_separated_runtime_parity.py#L57) | 計算変更の承認ハッシュ対象は列挙式。新設予定のJSON/configurationローダーと既存runtime時刻契約は対象外 | 計算に効く新設定・ローダー・時刻契約を明示的に対象追加。設定だけを変更してもpatch SHAが変わり、古い承認SHAでは拒否される回帰を追加。`test_separated_calculation_approval.py`と`test_server_adapter_fixture_preparation.py`が対象 |
| [deploy_separated_forecast_from_env.ps1](../../../scripts/deploy_separated_forecast_from_env.ps1#L198) | forecast専用更新はSchedulerが不変であることを検証する | この経路を使うだけで新cronへ連動するとは扱わない。新反映stageはscopeを明示し、既存forecast-onlyの不変契約を維持。`test_separated_forecast_deployment.py`のstubにある3時cronは現状維持用fixtureであり、実運用設定との単純置換対象ではない |
| [test_control_jobs_image_only_deploy.py](../../../tests/test_control_jobs_image_only_deploy.py#L28) | 許可するupdate行を列挙し、image/entrypointのみの更新をassertする | Scheduler/timeoutを更新する新stageをimage-only経路へ混ぜないこともテストする。既存assertを消してgateを緩めない |
| [test_soc_cost_optimizer.py::test_csv_load_reaches_the_night_capacity_and_cost_calculation](../../../tests/test_soc_cost_optimizer.py#L88) | CSV fixtureが3〜6時だけ。高負荷で充電可能量3.75kWhという期待値を固定 | 2時台の原本CSVと開始02:00/02:30を追加し、負荷取得→容量→費用まで通す。2時台が処理から落ちるケースを検出する。`test_night_grid_meter_calibration.py`も併せて校正が物理SOCを変えないことを維持 |

### 数字の一括置換を避けるための分類

- `test_soc_cost_optimizer.py`の3.75は充電電力量[kWh]の期待値。sourceの3.75時間と同じ文字列でも、開始値だけ置換してはならない。新窓・負荷から再計算してassertする。
- `test_kpnet_mode_only_time_fence.py`の`deadline_monotonic=14_100.0`は単調時計のテスト値。Job timeout設定と同一の意味ではない。
- 夜間買電校正の23:00〜07:00、課金日境界、07/23 mode遷移は別契約。強制充電の開始時刻に引きずらない。
- テストの任意の発行日時や過去原本日時と、現行Schedulerをassertする文字列を区別する。

### 今回実行した検証

同じsource commitで、テスト前に`code-quality-audit`に従ってRuff、Import Linter、mypy、JS構文、Python構文を再確認し、security_checkも実行した。結果はRuff PASS、Import Linter 3契約PASS、mypy 265 source files PASS、JS 12ファイル構文PASS、compileall PASS、security_check PASS。Oxlintは終了0、既存の`static/dashboard.js:373`の冗長spread警告1件。該当行を確認し、機能障害ではなく今回対象外の既存冗長処理と分類した。

pytestは`python -m pytest -q --capture=sys`で次の26ファイルを2群に分けて実行した。どれも現行実装の既存テストであり、未実装の単一設定化の合格証拠ではない。全体pytest/preflight・Docker build・ブラウザ・クラウド・実機受入は未実施。

**結果：主要23ファイル521 PASS（126.03秒）＋追加3ファイル42 PASS（29.76秒）＝計563 PASS、失敗・skipなし。** 前回の313件に加算した件数ではなく、今回の2群の実行結果である。

| 検証領域 | 実行対象（`tests/`配下） |
| --- | --- |
| 予測・時刻・容量 | `test_night_soc_projection.py`、`test_forecast_calendar_boundary.py`、`test_forecast_job.py`、`test_forecast_snapshot.py` |
| 予約・曲線・queue | `test_charge_resume_candidate.py`、`test_charge_resume_dispatch.py`、`test_charge_resume_provisioning.py`、`test_night_charge_curves.py` |
| 制御・事故保護 | `test_cloud_job_runner.py`、`test_night_soc_protected_contract.py`、`test_separated_runtime.py`、`test_kpnet_unknown_guard.py` |
| 展開・試験の境界 | `test_production_deploy_scripts.py`、`test_control_jobs_image_only_deploy.py`、`test_separated_release_contract.py`、`test_release_probe_safety.py`、`test_soc_cycle_probe.py`、`test_soc_api_deployment.py`、`test_separated_forecast_deployment.py`、`test_control_probe_evidence.py` |
| CSV・費用・物理量 | `test_soc_cost_optimizer.py`、`test_night_grid_meter_calibration.py`、`test_empirical_planning_integration.py`、`test_soc_financial_contract.py` |
| 計算変更承認 | `test_separated_calculation_approval.py`、`test_server_adapter_fixture_preparation.py` |

Nodeは固定gateの5スクリプト（`test_dashboard_calculations.js`、`test_dashboard_modules.js`、`test_dashboard_bootstrap.js`、`test_dashboard_hourly_display.js`、`test_dashboard_model_display.js`）を実行してすべて終了0。bootstrapの42 scenarios、hourly display、model displayのPASS出力も確認した。

CodebaseMemoryは同じHEAD・readyを再確認。追加queryは`MATCH (a)-[r:CALLS]->(b) WHERE b.name IN ['Assert-SocProbeWindow','_assert_window','evaluate_soc_candidate','night_grid_calibration_evidence'] RETURN a.qualified_name,b.qualified_name LIMIT 35`（19件）。料金計算の直接caller/testとSOC guardへのrouteを使い、Python/PS1 sourceで確認した。残存CodebaseMemoryプロセスなし。

**今回の結論：前回の調査に漏れがあり、上表で補った。関連既存テストの実行と、単一設定化の新規契約テスト作成・実行は別であり、「もう漏れがない／変更して安全」とはまだ保証しない。**

## 2026-12-17 過剰な安全策の点検・訂正

利用者の「余計な安全策を追加していないか」を受け、実行コードと提案を分けて点検した。

**実行コードには何も追加していない。** `git status --short`の差分は本調査文書とsymbol台帳の2ファイルだけで、どちらもuntracked。tracked/stagedのsource/config/test差分なし。今回の作業によって稼働コードが厳格化された証拠はない。ただし本番動作を今回観測したという意味ではない。

一方、先の提案には既存契約を越える条件が含まれていたため、次のように訂正した。

| 分類 | 条件 | 判断 |
| --- | --- | --- |
| 新提案・撤回 | runtimeでconfig digestとplan metadataの完全一致を要求する | 文字表現・metadata有無だけでも有効計画を拒否し得る。digestは記録用途、実効時刻の整合はデプロイ時のread-backで扱う。充電許可の新gateにはしない |
| 新提案・撤回 | 新schedule metadataがない既存計画・曲線・予約を拒否する | 移行当日から動かなくなる原因になる。既存のschema・plan版・実起点を保持し、metadata追加を既存データの有効条件へ変えない。curve schemaの変更自体も必須ではない |
| 新提案・撤回 | 通常起動に「予定開始前ならforced不可」という下限gateを追加する | 今回必要なのはScheduler時刻の導出。既存の明示操作・試験を狭める別仕様は足さない。`may_start_03_io`へ下限を追加するとstandby救済にも影響し得る |
| 必要な置換 | 予約/再開の3時固定下限を予定開始に対応させる | 既存guardの時刻を連動させる変更。設定を後ろへ動かした場合も、実行済みの開始・有効な既存予約を新しい下限で拒否しない |
| 必要な拡張 | 曲線/elapsedの14,400秒上限 | 前倒しで必要な長さへ拡張する。開始を後ろへ動かした時に既存許容範囲まで縮める厳格化はしない。曲線が不十分なら既存の継続監視へ戻る |
| 既存制約・維持 | 当日plan、原本SHA、freshness、realtime SOC、06:45/06:50/06:55、23/07独立性、設定復元 | 今回新設したものではない。開始変数化を理由に増やしたり、無断で撤去したりしない |
| 実装候補・必須ではない | 新しいclass群、metadata、反映stage、digestの各所への重複保存 | 全て実装するチェックリストではない。既存の値・原本・wrapper/stateを使って最小限に接続する。新しいサービス・監視daemon・承認フローは不要 |

sourceで確認した因果経路：`_validate_current_plan`は通常03だけでなくsettings-roundtripと`kpnet_soc_cycle_probe.run_soc_cycle_probe`からも利用される。ここへ新schedule必須gateを足すと、既存の実機検証まで止め得る。`dispatch_from_env`は予約できない場合にFalseを返し、`_monitor_partial_forced_and_stop`は既存監視を続ける。このfallbackを維持する必要がある。なお継続監視が新窓の最後まで動くようtimeoutを連動させることは必須である。

追加回帰条件：同じ有効planについてmetadataなし・digest表現差だけで充電/再開が拒否されないこと、旧予約が新しい後ろの開始下限で消えないこと、曲線不足で充電開始まで抑止しないこと、23/07・standby救済・明示試験に新設定の依存を増やさないことを検証する。

今回の検査：同じsource HEADとCodebaseMemory readyを確認し、25件の1-hop caller/callee queryと上記関数のsourceを照合した。アプリ変更なしのためテストは再実行していない。前回563 PASSを訂正案のテスト済み証拠にはしない。本節と台帳の訂正が先の拒否gate提案に優先する。

## Residual risks / Recommended next action

単一設定化は未実装で、本番の現在設定も今回read-backしていない。前倒しで確保できるSOC増分は2時台の家庭負荷・充電速度に依存し、1時間増えれば目標到達が保証されるわけではない。無制限な前日開始・timezone変更はこの案の対象外。

**次の最小作業：開始設定ローダーと共通時刻resolverを、03:00互換・02:00・02:30の契約テスト付きで実装する。** その後に上表の消費側・反映stageを同じ論理変更として接続し、timeout保護契約の意図的変更をレビューする。本番反映は別途の明示承認後。
