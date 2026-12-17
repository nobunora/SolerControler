# 夜間充電開始時刻の単一設定化：クラス・関数・変数の変更台帳

2026-12-17 JST、source commit `176fd0635941ae2cd7fcd3877205d76f86f557a1`。関連：[調査・リスク・テスト実行記録](2026-12-17-night-charge-start-single-setting-investigation-ja.md)。

前倒しを実装する場合の変更内容・変数・非対象は、[最新の実装仕様](2026-12-17-night-charge-start-implementation-plan-ja.md)を使用する。本台帳の旧クラス案・関数引数案は経緯の参照用。

**制約見直し（2026-12-17）：以下のクラス名・metadataは実装上の候補であり、全て追加する必須要件ではない。新しいdigest一致gate・metadata必須gate・通常開始の下限gateは追加しない。** 目的は時刻1項目への連動であり、既存の正常動作を拒否する条件を増やすことではない。

根拠と撤回内容は[親文書の過剰な安全策の点検・訂正](2026-12-17-night-charge-start-single-setting-investigation-ja.md)に記録。開始を後ろへ変更しても有効な旧予約を拒否せず、曲線上限も既存の許容範囲を縮めない。通常の充電可否判定は増やさない。

## Result / Expected / Observed

### 夜間負荷の修正を再照合した結果

時刻変更の台帳に加え、別途実装した夜間負荷の修正を再照合した。CSVの負荷は30分区間の電力量。予測日より前の完備したペアから、前半・後半に配分する比率を得る。補正済みの1時間の予測電力量は保ち、30分平均の電力に換算した家庭負荷を5 kW枠から引いてから、蓄電池の充電速度上限と比較する。PVは既存の1時間平均を両区間で使う。配分を得られない時間帯は従来の時間平均へ戻る。

- `run_current_optimizer` はこの配分を通常の候補・各シナリオ・費用最適化なしの経路へ渡す。`_build_energy_model_output` も同じ入力履歴と対象日から同じ配分を求め、既存の `night_soc_projection` に時間別のSOCと買電充電量を保存する。
- `extract_hourly_forecast_from_plan` と `build_forecast_snapshot_rows` は保存値を引き継ぐ。Firestore投影とダッシュボードが使う既存の項目・読取経路はそのまま。時間別グラフの保存値と、別に表示する機器設定・推定時刻は区別する。
- 通常の履歴取得では既に予測日より前に絞るが、CSVを直接与える経路もあるため、配分の集計で対象日以降の行を除外した。欠損や除外行を理由とする実行拒否はない。計画に記録する計算根拠も、30分配分が任意であることを明示した。
- CSVから読む回帰例では、03:30から1.5 kWh、06:30から締切の06:45までに0.75 kWh。合計2.25 kWh、朝の予測SOCは22.5%。対象日の逆向きデータを渡しても値が変わらず、保存スナップショットが同じ時間別値を持つことを確認する。
- 関連9ファイル174件はすべて通過。負荷、配分比率、太陽光、開始からの経過時間を組み合わせた420条件でも、独立した15分刻みの参照計算と買電・太陽光・SOCが一致した。ローカル品質ゲートも通過し、全体pytestは2,400件成功・1件skip、Nodeの必須5本は成功した。

この修正は過去の平均的な30分配分から今夜を推定する。暖房の稼働が毎晩同じという仮定は置かず、実機の負荷やSOCとの差は本番の同日データで照合する。01:30／02:00への前倒しは別の変更で、以下の時刻台帳に記録している。

**FAIL：現行実装には単一の開始入力から全処理へ渡す経路がない。** 今回はソースのsymbol・引数・属性・保存キーまで特定した。下記の「追加案」は未実装であり、実在するsymbolとは区別する。

利用者確認済みの冬期暖房負荷による充電電力不足を前提とする。開始02:00なら予報01:30、充電可能窓02:00〜06:45に連動させる。変更する運用入力は開始1項目。06:45/06:50/06:55/07:00の安全境界は維持する。実装・本番設定・実機は変更していない。

## 1. 再照合後の最小案（以下の旧案に優先）

`app/runtime/night_soc_time_contract.py` に `NIGHT_CHARGE_START = time(2, 0)` を追加する案を採用候補とする。通常変更する値はこの1個。既存の終了定数と組み合わせ、分単位で処理する。PowerShellは同じモジュールを読み、2つのcron、timeout、既存試験・展開ガードの境界を導出する。値を受け取る既存の展開経路を利用し、Scheduler/timeoutへの反映経路は明示する。

| 対象 | 最小変更 |
| --- | --- |
| 計画と費用 | `simulate_night_charge_capacity` と `night_charge_ac_kwh` が共通開始を読む。`run_current_optimizer`、`_load_execution_context`、`latest_night_soc_observation`、`build_night_soc_projection` の固定時刻を同じ値へつなぐ。既存 `night_charge_start_offset_hours` の単位・中継を維持。直接呼出し側は結果を回帰確認する |
| 予約・監視 | `reserve_time`、`dispatch_from_env`、`run_resume` の既存の3時判定を見直す。新規予約に共通開始を使い、すでに開始した充電は予約の実起点と版を保持する。設定を後ろへ変えた際も既存の再開を新しい開始下限で拒否しない。`validate_night_curves` / `adaptive_night_duration` / `measure_night_curves` の長さ上限は必要分だけ拡張し、旧曲線の許容範囲を維持する |
| 展開・試験 | `deploy_gcp_jobs.ps1` の2つのcronと14,100秒、分離構成の正規反映経路、既存の試験ガード3箇所を連動させる。反映時に実値を照合する。候補timeoutは02:00なら17,700秒で、既存保護契約との検証が必要 |
| 保存・表示 | `night_soc_projection` の既存 `charge_start_time` / `charge_end_time` を使う。日時・計画版・既存SHAの仕組みを維持する |

`NightChargeScheduleConfig`、`NightChargeWindow`、設定JSON、`config_sha256`、`EnergyModelContext` / `SocOptimizationRequest` の追加属性、別の保存schemaはこの案では不要。既存関数で直接共通値を使えるため、`compute_night_charge_target` とempirical経路への時刻中継引数も不要。`Dockerfile.control` はすでに `app` をコピーしている。以下の旧案のクラス・引数・メタデータは探索記録であり、実装対象はこの節に従う。`CALCULATION_PATHS` の検討対象は新規JSONやローダーから既存時刻契約モジュールに絞る。既存のデプロイ時承認に計算条件を含める話であり、充電・監視再開の判定には使わない。

### 今回見つかった追加箇所

- [schedule._build_latest_schedule_from_events](../../../app/dashboard/schedule.py#L153) は開始の実績・イベントが欠けた際、`night_charge_kwh / estimated_charge_power_kw` で開始を逆算する。[slice_assembler.merge_latest_plan_into_schedule](../../../app/dashboard/slice_assembler.py#L319) は同日計画のSOCと電力量を写すが、保存済み `night_soc_projection` の時刻は写さない。新しい開始を画面にも出す場合は、既に読み込んだ同日計画の `charge_start_time` / `charge_end_time` を予定表示に利用し、実績イベントを上書きしない。現在の時刻定数で過去日の表示を作らない。追加HTTP/DB読取やJSの開始定数は不要。`test_dashboard_data.py` と `test_dashboard_snapshots.py` で、同日予定の表示と実績優先を確認する。
- [historical_forecast_replay.default_single_run_for_target](../../../app/operations/historical_forecast_replay.py#L68) の02:30は旧予報の再現条件を説明する記述。実際に選択する値は前日12:00 UTCで、現行Schedulerの設定値ではない。再現条件として維持する。
- [forecast_inputs.build_hourly_load_forecast](../../../app/energy_plan/forecast_inputs.py#L102) はすでに2時台を含み、履歴がない時間は既存のフォールバックを適用する。入力が実測に由来するかは別の論点で、今回、新しい履歴必須判定は追加しない。2時台の暖房負荷を持つCSVで、該当hourが容量・費用に届くことを確認する。

### 今回の検証

CodebaseMemory `ready`、同じsource HEADで27件の直接呼出しを照会。固定値と呼出しを `rg`・sourceで突合し、表示の経路は保存projectionから通常の読取・スナップショットまで確認した。前回未実行だった直接API・constructorの6ファイルに、表示・スナップショット・forecast投影の3ファイルを加えて実行し、**9ファイル220件PASS、skipなし**。既存Firestore SDK警告4件。Ruff、Import Linter 3契約、mypy 265ファイル、JS/Python構文、security checkは通過。Oxlintの既存警告1件は`static/dashboard.js:373`。今回は現行コードを検証したため、定数を変えた実装の連動検証には、03:00／02:00／02:30の同一入力から計画、予約、cron、timeoutが変わる回帰が必要。コードおよび本番設定の変更は行っていない。

## 旧案の参照情報（クラス追加は採用対象外）

| 新規配置案 | symbol / field案 | 責務・値 |
| --- | --- | --- |
| `config/night_charge_schedule.json` | `schema_version`、**`charge_start_time`** | 運用で変更するのは`charge_start_time`だけ。今回希望は`02:00`。timezone・予報の先行分・終了時刻を別の運用つまみにしない |
| `app/configuration/night_charge_schedule.py` | `NightChargeScheduleConfig`、`load_night_charge_schedule()` | immutableな読込値。`charge_start_time`を厳密な`time`へ変換し、`schema_version`・`config_sha256`を保持。runtime/storageへの依存なし |
| 既存`app/runtime/night_soc_time_contract.py`へ追加 | `NightChargeWindow`、`resolve_night_charge_window(target_date, config)` | 対象日・Asia/Tokyoを持つimmutable値。`start_at`、`forecast_at`、`monitor_cutoff_at`、`final_standby_start_cutoff_at`、`control_cutoff_at`、`config_sha256`を導出 |
| 同上 | 導出property：`monitor_window_seconds`、`control_timeout_seconds`、`curve_elapsed_limit_seconds` | 02:00ならそれぞれ17,100、17,700、18,000秒候補。最後の値は監視窓＋既存15分余裕。安全規約上の承認・回帰を伴う候補式 |
| 同上 | `elapsed_hours(as_of)`、時間区間の交差計算 | 全て同じ`start_at`基準。開始前はelapsed=0、締切後は窓長までに制限。minuteを切り捨てない。通常制御を新たに拒否する開始predicateは追加しない |
| `scripts/resolve_night_charge_schedule.py` | `main()`、JSON出力キー案：`control_cron`、`forecast_cron`、`control_timeout_seconds`、`config_sha256`、各guard境界 | Python契約を再利用するだけのCLI。PS1に時間算術の別実装を作らない。02:00ならcronは`0 2 * * *` / `30 1 * * *` |

設定を反映する前に、時刻形式・対象日・締切と既存device操作予算を確認する。runtimeの各層へ同じ新gateを繰り返し追加しない。03専用設定は遅延解決し、設定欠落で23/07の独立処理を壊さない。設定そのものの不正と、旧planに新metadataがない場合を混同しない。

以後の表で「window引数」と書くものは、上記の解決済み値を渡す追加案。同じ処理の途中でJSONや現在時刻を再読込して別の窓を作らない。

## 2. Pythonのクラス・引数伝播

| 現存クラス | 現存field / method | 必要な変更・非変更 |
| --- | --- | --- |
| [workflow.EnergyModelContext](../../../app/energy_plan/workflow.py#L179) | `target_date`、`latest_soc_percent`、`config` | `night_charge_window`を保持する追加案。`_load_execution_context`で対象日に束縛した値を作り、観測選択・最適化・原本出力まで同じ値を渡す。`dataclasses.replace(context, ...)`を使うempirical経路でも保持されることを確認 |
| [workflow.EnergyModelConfig](../../../app/energy_plan/workflow.py#L106) | 現行環境設定群 | 別の`night_start`環境変数を追加してJSONと二重化しない。時刻をここへ持たせる実装を選ぶ場合も入力源はJSON一つ |
| [workflow.NightChargePreparation](../../../app/energy_plan/workflow.py#L246) | `inputs`、`result`、`result_payload`、`charge_rate_info` | 計算結果の保持形式は維持可能。後段`prepare_empirical_planning`が`result`と`result_payload`を再計算するため、その呼出しにも同じ窓を渡す |
| [workflow.PvForecastBundle](../../../app/energy_plan/workflow.py#L258) | `hourly_load_kwh`、`hourly_pv_kwh`、`hourly_pv_max_kwh` | field追加は原則不要。新開始から締切までの必要hourが揃うことを要求。2時台欠損を0へ補完しない |
| [soc_cost.SocOptimizationRequest](../../../app/energy_plan/soc_cost.py#L251) | `night_charge_start_offset_hours`、`night_charge_rate_percent_per_hour`、`night_grid_limit_kw`、`night_charge_soc_per_kwh` | 現在offsetだけで絶対的な開始窓がない。`night_charge_window`を追加してrequest→optimizer→candidate→通常/シナリオ容量計算へ渡す。offsetの原点も同じ窓へ変更 |
| [night_charge_capacity.NightChargeCapacity](../../../app/energy_plan/night_charge_capacity.py#L28) | `hourly_soc`、`hourly_charge_kwh`、`hourly_pv_charge_kwh`、`end_soc_percent`、`charge_kwh`、`pv_charge_kwh`、`reached_offset_hours` | class形は維持可能。hourキーに2等が加わる。`reached_offset_hours`は3時ではなくwindow開始基準にする。到達済み0.0と未到達Noneの区別を維持 |
| [optimization.OptimizationDecision](../../../app/energy_plan/optimization.py#L33) | `result_payload`、`optimization_payload`、`cost_optimization_payload` | class形は原則維持。内部のSOC/電力量/窓metadataが同じ窓に基づくことを確認 |
| [soc_cost.SocCandidate](../../../app/energy_plan/soc_cost.py#L176) / `SocCostOptimizationResult` | `target_energy_kwh`、`required_night_charge_kwh`等の結果 | 今回だけの時刻fieldを大量追加せず、windowを使った計算結果が既存fieldへ反映されることを確認。機器停止目標と到達予測SOCを混同しない |
| [models.PlanDocumentV1](../../../app/energy_plan/models.py#L9) | `decision_rationale`、`to_payload()` | 既存dict内へschedule metadataを追加する案ならclass fieldとtop-level schemaを増やす必要はない。`to_payload()`が既存のまま内容を保持することを確認 |
| [separated_runtime.plan.PublishedPlan](../../../app/separated_runtime/plan.py#L14) | `raw_json`、`sha256`、`version_id`、`from_bytes()`、`from_document()`、`to_document()` | 新原本にscheduleを記録すればSHA/版IDに既に含まれる。新fieldを外側documentへ重複保存する必要は原則ない。保存原本の検証と、現在controlで採用可能かの検証を分ける |
| [charge_resume_policy.Reservation](../../../app/runtime/charge_resume_policy.py#L40) | `plan_version`、`start_soc`、`target_soc`、`wake_soc`、`wake_at`、`monitor_cutoff` | field形は維持可能。`reserve_time`がwindow開始を検証し、既存`monitor_cutoff`が06:45と一致することを維持 |
| [charge_resume_policy.MonitorState](../../../app/runtime/charge_resume_policy.py#L167) | `failures`、`stop_requested`、`finished` | 開始変更によるfield変更は不要。連続SOC失敗・stop/read-back状態を温存 |
| [night_soc_controller.NightPlanSnapshot](../../../app/runtime/night_soc_controller.py#L36) | `content_hash`、`plan_id`、`generated_at_utc`、`make_plan_snapshot()` | 全planをcanonical hashするため新metadataもidentityに既に含まれる。開始値をclassへ複製する必要は原則ない。既存の原本相関契約を保持 |
| [battery_response.BatterySocResponse](../../../app/energy_plan/battery_response.py#L29) | `hourly_charge_soc_per_kwh`、`charge_coefficient(hour)` | 0〜23時を扱えるためclass変更は不要。呼出し側が2時・開始部分hourの係数を使うようにする。全て3時係数で済ませない |

## 3. 計画・容量計算の変数単位台帳

| 現存symbol | 現在の変数・固定式 | 変更する意味・呼出し先 |
| --- | --- | --- |
| [workflow._load_execution_context](../../../app/energy_plan/workflow.py#L837) | `planning_at`、`target_start=midnight+timedelta(hours=3)`、`observation`、`latest_soc` | `target_start=window.start_at`。`latest_night_soc_observation(..., window=同じ値)`へ渡し、採用SOCと保存projectionの起点を一致させる |
| [workflow.build_energy_plan](../../../app/energy_plan/workflow.py#L1194) / `_run_soc_optimization` | `context`、`explicit_as_of`、`as_of`、`night_charge`、`pv_bundle` | context上の窓を後段へ伝播。観測採用時の実時計`planning_at`と、テスト/再現用`as_of`の差も確認。開始境界付近で片方だけ別日/別窓にしない |
| [optimization.run_current_optimizer](../../../app/energy_plan/optimization.py#L256) | `start=time(hour=3)`、`elapsed=min(3.75,...)`、`night_rate`、`night_coefficient` | `start=window.start_at`、elapsed上限=監視窓長。`SocOptimizationRequest`とfallback `simulate_night_charge_capacity`に同じwindowを渡す |
| 同上・保存dict | `cost_payload['night_grid_capacity']['elapsed_hours_after_03']`、`optimization_payload['night_grid_capacity']['elapsed_hours_after_03']` | 2箇所とも対象。既存キーを無断改名しない。互換キーを残す場合は従来3時基準の値として保持し、新規`elapsed_hours_after_charge_start`に正しい新起点値を記録する案。既存キーに新しい意味だけを黙って入れない |
| [soc_cost.optimize_soc_request](../../../app/energy_plan/soc_cost.py#L947) | `request.night_charge_start_offset_hours`等をkeywordへ展開 | 新`request.night_charge_window`を`optimize_soc_by_expected_cost`へ中継 |
| [soc_cost.optimize_soc_by_expected_cost](../../../app/energy_plan/soc_cost.py#L790) | keyword `night_charge_start_offset_hours`、候補評価call | 同じwindow引数を追加し、各SOC候補の`evaluate_soc_candidate`へ中継 |
| [soc_cost.evaluate_soc_candidate](../../../app/energy_plan/soc_cost.py#L585) | `schedule`、`scenario_night`、`scenario_load`、`scenario_pv`、`target_energy`、`night_cost` | windowを通常容量計算と各scenarioの容量計算の両方に渡す。片方だけ変更すると最適化目的と朝SOCがずれる。`night_charge_ac_kwh`にも同じ窓を渡す |
| [night_charge_capacity.simulate_night_charge_capacity](../../../app/energy_plan/night_charge_capacity.py#L38) | 引数`start_offset_hours`、2つの`range(3,7)`、`interval_start=max(hour-3.0,offset)`、`interval_end=min(hour-2.0,3.75)` | window引数を追加。入力検証hour集合と積分hour集合を同じ窓から導出。`hour-開始分/60`と`hour+1-開始分/60`で部分時間を算出し、elapsedと窓終端で切る |
| 同上・物理変数 | `headroom_kw`、`effective_rate`、`duration`、`gain`、`battery_kwh`、`active_hours` | 前2つの式は維持し、時間窓だけ変更。`headroom_kw=max(0,5-load+pv)`、既存SOC増加速度とのminを維持し、暖房負荷の二重控除をしない |
| [battery_dispatch.night_charge_ac_kwh](../../../app/energy_plan/battery_dispatch.py#L25) | `response.charge_coefficient(3)`、`range(3,7)`、`duration=0.75 if hour==6 else 1.0`、`gain`、`portion`、`energy` | window引数を追加。開始hour係数・全交差hour・部分時間を使用。締切後の不足量を価格評価する末尾の6時係数は終了hour基準として維持。締切自体は変えない |
| [energy_model.compute_night_charge_target](../../../app/energy_plan/energy_model.py#L374) | 引数`night_charge_rate_percent_per_hour`、`projected_soc`、`e_night_charge` | window引数を追加し、`night_charge_ac_kwh`へ渡す。ここを飛ばすと容量計算だけ新しくてもAC換算が3時固定で残る |
| [empirical_planning.prepare_empirical_planning](../../../app/energy_plan/empirical_planning.py#L156) | `percent_per_hour`、`night.result`、`night.result_payload`、`night.charge_rate_info` | `compute_night_charge_target`再計算callにcontextのwindowを追加。`context=replace(...)`と`night=_prepare_night_charge_from_hourly(...)`経路も窓を保持する。前回のファイル一覧から今回具体化した直接caller |
| [clear_ghi_adapter._prepare_night_charge_from_hourly](../../../app/energy_plan/clear_ghi_adapter.py#L66) / [workflow._prepare_night_charge](../../../app/energy_plan/workflow.py#L995) | `compute_night_charge_target(context.coefficients, inputs)` | 同APIの直接callerとしてwindow引数を中継。empirical再計算前だからと未変更にしない。削除・統合はしない |
| [night_soc_projection.latest_night_soc_observation](../../../app/energy_plan/night_soc_projection.py#L16) | `start=midnight+3h`、`min(generated,start)`、`stamp=csv_soc_effective_at(...)` | `start=window.start_at`。CSVラベルと実効観測時刻の既存契約を維持し、開始後の充電済みSOCをstandby起点へ混入させない |
| [night_soc_projection.build_night_soc_projection](../../../app/energy_plan/night_soc_projection.py#L35) | `start`、`cutoff`、`generated`、`forecast_start`、`reached_at=start+reached_offset_hours`、fallback `arrival` / `soc_at()` | windowを追加。容量あり/なし両経路の起点、開始後拒否`generated>start`、到達時刻、全hourly出力を一致させる。forecast生成の時刻と実際のdevice SET時刻は別に記録 |
| [result_builder._build_energy_model_output](../../../app/energy_plan/result_builder.py#L51) | `night_projection`、`result_payload`、`document.decision_rationale` | contextのwindowをprojectionへ渡し、常にschedule metadataを保存。`night_projection.status=unavailable`でも時刻情報を失わない。既存のoptimizer/projection SOC一致検証を維持 |

## 4. 制御・監視再開・履歴曲線の変数単位台帳

| 現存symbol | 現在の変数・条件 | 変更箇所・保持事項 |
| --- | --- | --- |
| [night_soc_time_contract.may_start_03_io](../../../app/runtime/night_soc_time_contract.py#L26) | 現状は`now<CONTROL_HARD_CUTOFF`だけ | 既存上限predicateは維持。開始下限・追加の開始専用gateは作らない。これらは今回の時刻連動に必須ではなく、standby救済・明示試験を止める原因になる |
| [separated_runtime.control.run_slot](../../../app/separated_runtime/control.py#L32) | `slot`、`now`、`after_read`、`plan`、nested `dispatch` | 23/07の早期returnより後で必要な窓を解決しnested `dispatch`へ渡す。新しい予定開始前拒否や設定digest照合を制御許可条件に追加しない |
| [control._validate_current_plan](../../../app/separated_runtime/control.py#L22) | `issued`、`plan.inputs_verified`、`plan.producer_source_revision` | 現在の日付/freshness/source検証のままとし、追加runtime gateは不要。旧metadata欠落・設定digest差だけの拒否はしない。この関数は実機試験からも使われるため厳格化を波及させない |
| [cloud_job._read_plan_meta](../../../app/runtime/cloud_job.py#L134) | `raw`、`snapshot`、返却dictの`target_soc_7_percent`等 | 現在はschedule metadataを返さない。coreに窓を明示注入するか、ここから検証済みscheduleを返す経路を実装で一つ選ぶ。無条件な現在JSON再読込はしない |
| [cloud_job._monitor_partial_forced_and_stop](../../../app/runtime/cloud_job.py#L230) | `resume_dispatch`、`resume_only`、`initial_reference`、`initial.observed_at`、`plan`、`now()` | 必要な窓情報を予約側へ渡す。新しい開始専用判定は追加しない。実際の開始観測`reference_at`は予定開始へ置換せず、06:45以後の停止・06:50/06:55のbudgetを維持 |
| [charge_resume_policy.reserve_time](../../../app/runtime/charge_resume_policy.py#L49) | `now.hour<3`、`cutoff`、`available`、`predicted`、`delay` | window開始との分/秒比較へ変更。`available=(cutoff-now)`、startup margin、98%目標基準はそのまま。`Reservation.monitor_cutoff`とwindowの一致を検証 |
| `validate_night_curves` / `adaptive_night_duration` | `_finite(seconds,...,14400)`、`_finite(elapsed_seconds,...,14400)`、`curves` | 必要な長さへ上限を広げる。予定開始を遅くした場合も既存の許容範囲を縮めて旧曲線を拒否しない。schema変更や新metadataの必須化はしない。外挿禁止・最低2完全曲線は維持 |
| [charge_resume_dispatch.dispatch_resume](../../../app/runtime/charge_resume_dispatch.py#L18) | `cutoff`、`reference`、`reservation`、`latest_wake`、`at`、`payload` | windowを`reserve_time`へ渡す。`latest_wake=cutoff-5分`、予約応答確認後だけdetach、queue失敗なら継続監視を維持。window下限の修正をここだけで済ませない |
| [charge_resume_dispatch.dispatch_from_env](../../../app/runtime/charge_resume_dispatch.py#L87) | `origin.hour<3`、`reference`、`origin`、`elapsed`、`duration`、`margin`、`rate`、`evidence` | 起点を採用planのwindowと比較。`elapsed=reference-origin`は実際の起点のまま。adaptive policyへ上限を渡す。再開起点が02時なら03時以後の再予約でも拒否しない |
| [control.run_resume](../../../app/separated_runtime/control.py#L73) | `now.hour<3`、`payload['plan_version']`、`plan=fetch_version(...)`、nested `dispatch` | 旧hour guardを分単位にし、取得したimmutable版の窓へ束縛。再予約へ`charge_started_at`・`charge_start_soc`・窓を渡す。再開時のforced再設定はしない |
| [control.main](../../../app/separated_runtime/control.py#L103) | `CHARGE_RESUME_REQUEST`、`CHARGE_RESUME_DEADLINE_REQUEST`、`slot` | 独立deadline guardは既存の06:45基準を維持。通常開始・再開・deadlineの分岐へ設定の読込失敗を波及させる位置を確認 |
| [measure_fastest_charge.measure_night_curves](../../../scripts/measure_fastest_charge.py#L73) | `at`、`180<=minute<405`、`groups`、`terminals`、`curve`、`curve[-1][0]<=14400` | 新2時台を含める。履歴の開始条件と上限を保持し、`curves`・`dates`・`targets`・`starts_at`の同じindexの関係を崩さない |
| [backtest_charge_resume.backtest](../../../scripts/backtest_charge_resume.py#L36) | `data['curves']`、`data['starts_at']`、`origin`、`elapsed`、`peers` | `validate_night_curves`と`adaptive_night_duration`へ同じ履歴窓情報を渡す。実起点`origin`を現在予定開始に置換しない |
| [configure_charge_resume_from_env.ps1](../../../scripts/configure_charge_resume_from_env.ps1#L44)・`Stage=curves` | `$curveText`、`$validator`、`$evidenceSha`、`CHARGE_RESUME_NIGHT_CURVES_JSON` | インラインPython validatorも拡張上限に対応。既存JSON形・サイズ制限を維持することを優先し、新metadataは必須化しない。guardの`45 6 * * *`は維持 |

今回具体化した注意：`CHARGE_RESUME_REQUEST`は既にplanの版IDと実起点を持つ。scheduleをpayloadへ重複追加せず、これらを保持する。時刻情報がある場合は当該版の条件を使い、既存形式は従来条件で扱う。新しいmetadata欠落・設定digest差を再開拒否理由に追加しない。

## 5. 保存キーと互換性

| 保存先 | 現存キー / 追加案 | 取扱い |
| --- | --- | --- |
| `decision_rationale.night_soc_projection` | 既存`charge_start_time`、`charge_end_time`、`target_reached_at`、`charge_stop_at`、`hourly_soc_percent`、`hourly_grid_charge_kwh`、`hourly_pv_charge_kwh` | 名前は維持し、値と部分時間だけを新窓へ。時刻はJSTのaware datetimeから作る |
| `decision_rationale.night_charge_schedule`（追加案） | `schema_version`、`timezone_name`、`charge_start_time`、`forecast_at`、`start_at`、`monitor_cutoff_at`、`final_standby_start_cutoff_at`、`control_cutoff_at`、`config_sha256` | 原本に常に記録。実際のdevice起動時刻とは分離。projectionがunavailableでも読める位置 |
| `daytime_soc_optimization.night_grid_capacity`とcost payload | 既存`elapsed_hours_after_03`、追加案`elapsed_hours_after_charge_start` | 互換名に新しい意味を黙って上書きしない。既存キーの廃止/改名が必要なら別途契約として扱う |
| `result` | `target_soc_7_percent`、`expected_morning_soc_percent`、`required_night_charge_kwh` | 目標・予想到達SOC・購入側充電量の意味を維持。開始前倒しで値が変わっても名前を変更しない |
| published document | `raw_json`、`sha256`、`version_id`、`producer_source_revision`、`inputs_verified` | identityは既存機構を使う。設定を変えた新原本は新versionとなる。旧原本へmetadataを後付けしない |
| resume payload | `date`、`plan_version`、`charge_started_at`、`charge_start_soc` | 後2つは実測・実起点。将来の予定開始へ書き換えない。版IDで保存窓に結び付ける |
| 曲線evidence | `schema_version`、`curves`、`dates`、`targets`、`starts_at`、`source_sha256` | 既存schemaのまま扱うことを優先する。窓metadataの必須化は不要。単なる開始値変更時に旧有効データを捨てず、曲線不足は既存の継続監視fallbackへ |

## 6. PowerShell・image・反映stateの変数単位台帳

| ファイル / symbol | 現在の変数・literal | 対応 |
| --- | --- | --- |
| [deploy_gcp_jobs.ps1::Upsert-SchedulerRunJob](../../../scripts/deploy_gcp_jobs.ps1#L747) | `$Schedule`、`$SchedulerName`、`$TargetJobName`、cron literal 2箇所 | `$Schedule`を共通resolver出力から渡す。Job名・target・Asia/Tokyoは維持。Job03の`--task-timeout 14100`も同じresolver値へ |
| [deploy_separated_runtime.ps1](../../../scripts/deploy_separated_runtime.ps1#L52) | `$stageNames`、`$state.stages`、`$state.image_digests`、`repository_commit`、`$ownerMinutes` | 既存wrapper/stateを使い旧新cron/timeoutの反映とread-backを記録する。専用の新state機構は不要。digestを追加するなら監査用とし、制御の許可条件へは持ち込まない。guard165〜195分もresolverへ |
| [deploy_control_jobs_image_only.ps1](../../../scripts/deploy_control_jobs_image_only.ps1#L164) | `$entryArgs`、`$immutableImage`、`$previousImages`、`$previousEntrypoints`、`$updatedJobs` | この経路はimage/entrypointのみを維持。timeout/cronを追加する別stage側にはそれぞれ旧値保存・一部成功照合が必要。ここにtimeoutを足すだけでは復旧対象から漏れる |
| [deploy_separated_forecast_from_env.ps1::Comparable-Schedulers](../../../scripts/deploy_separated_forecast_from_env.ps1#L198) | `$before.schedulers`、`$after.schedulers`、Scheduler不変assert | forecast-only契約を維持。schedule変更の正規stageをこの比較の外側に明示し、変更を「無関係な差分」として隠さない |
| [run_cloud_job_from_env.ps1](../../../scripts/run_cloud_job_from_env.ps1#L50) | `$nowJst`、`$probeFinishJst=$nowJst.AddSeconds(840)`、`$earlyNight`、150分 | 夜間限界を`forecast_at`由来へ。840秒の復元予算は維持。PS1と下記Pythonの結果を一致させる |
| [kpnet_soc_cycle_probe.py::probe_window_allowed](../../../scripts/kpnet_soc_cycle_probe.py#L53) | `finish`、`start_minute`、`finish_minute`、`2*60+30`、`MAX_MONITOR_SECONDS`、`RESTORE_RESERVE_SECONDS` | 2:30固定を予報開始へ置換。finish側も検証し、明示早夜承認と日付条件を維持。定数の秒数は開始前倒しを理由に縮めない |
| [run_kpnet_soc_setting_probe_from_env.ps1::Assert-SocProbeWindow](../../../scripts/run_kpnet_soc_setting_probe_from_env.ps1#L28) | `$NowJst`、`$AllowOutside`、`$minutes`、165〜195分 | 03開始前後のguardだけを開始±15分へ。07/23のguardと明示承認は維持 |
| [verify_separated_runtime_parity.py::ReplayClock](../../../scripts/verify_separated_runtime_parity.py#L29) | `self.at`、`T03:00:00+09:00`、`old_clock`、`new_clock`、`start=max(...,issued+1秒)` | 保存窓を明示注入し、同一条件比較。現行02時検証と旧03時原本のhistorical replayを分離 |
| [prepare_server_adapter_fixture.py](../../../scripts/prepare_server_adapter_fixture.py#L19) | `CALCULATION_PATHS`、`patch_sha`、fixtureの`calculation_patch_sha256` | 新JSON・ローダー・runtime時刻契約を対象へ追加。承認範囲外で計算条件だけ変えられないようにする |
| [verify_separated_runtime_parity.verify_calculation_source](../../../scripts/verify_separated_runtime_parity.py#L57) | `patch`、`digest`、`approved_patch_sha256` | 拡張された同じ`CALCULATION_PATHS`を使う。config1行変更で古いSHAが拒否される回帰を追加 |
| [Dockerfile.control](../../../Dockerfile.control#L6) | `COPY app`、configのCOPYなし、import検証RUN | 共通JSONの追加COPYと読込検証。23/07を含むmodule import時に03専用設定の失敗を起こさない |

新しいresolverをPS1 guard内から暗黙に呼ぶ形にすると、現在のASTで関数だけを抽出するguardテストが依存を失う。guardへ解決済み値を明示引数で渡すか、テストharnessも同じresolverを注入する。定数だけをテスト側へ複製して通さない。

## 7. テストsymbol・fixture・assertの対応

既存26ファイル563 PASSとNode5本PASSは前回ターンの現行実装の検証結果。今回は文書だけの追加で再実行していない。以下は実装時に変更/追加する箇所。

| テスト | 具体的な対象 | 変更・追加すべき検証 |
| --- | --- | --- |
| `test_charge_resume_candidate.py` | module定数`START`、`CUTOFF`、helper `reservation()`、`test_no_new_handoff_outside_start_window` | 正規configを03:00/02:00/02:30へ変え、STARTからcutoffを導出。現在の「2時は常に拒否」を設定前/同時/後の比較へ |
| `test_charge_resume_dispatch.py` | module`NOW`、helper `dispatch()`、`test_payload_is_resume_only_and_plan_version_is_frozen`、`test_resumed_worker_can_repark_without_another_forced_or_standby_write`、`test_start_readback_time_is_not_added_to_scheduled_wake` | 02時originを維持した再予約、UTC`task.scheduleTime`、同じ版・実起点を検証。forced再設定なし/予約未確認時は継続も維持 |
| `test_night_soc_projection.py` | helper `projection(**overrides)`、`generated_at`、`rows`、`test_night_capacity_never_reuses_elapsed_charge_time`、開始後再計算/観測時点テスト | helperに同じwindowを渡す。3.75時間のelapsed fixture、hour辞書、到達時刻、遅い充電・欠測・実測0を新窓で検証 |
| `test_forecast_calendar_boundary.py` | `test_late_generation_preserves_the_upcoming_night_charge_opportunity`の`start`、`elapsed`、`hourly_load_kwh`、`hourly_pv_kwh` | 現行3時・3.75固定のテスト計算を共通値から導出。日付選択の月末/閏日は固定06:45のまま維持 |
| `test_soc_cost_optimizer.py` | `test_csv_load_reaches_the_night_capacity_and_cost_calculation`のCSV `rows`、`range(3,7)`、`candidate.*`、`test_stop_target_can_exceed_nominal_arrival_when_low_load_is_economical` | 正規CSVに2時台を含め、単一入力変更だけでload→容量→費用が変わることを検証。3.75というkWh期待値の意味を保つ |
| `test_empirical_planning_integration.py` | `test_night_cost_and_saved_hourly_charging_share_temperature_response`の`generated_at`、SOC行、response | empirical再計算・cost・保存projectionへ同じ窓と時間別係数が通ること。ここを手製dictだけで置換しない |
| `test_night_charge_curves.py` | `starts_at`、`curves`、`measure_night_curves`/`adaptive_night_duration`呼出し | 2時開始、4時間超の曲線、過去3時曲線、採集→validation→backtestの同一metadataを検証 |
| `test_charge_resume_provisioning.py` | `Stage=curves`のインラインvalidator、env/read-back fixture | 新schema/窓引数がPythonだけでなくPS1 validatorにも渡ること。guard/他env不変は維持 |
| `test_production_deploy_scripts.py` / `test_cloud_job_runner.py` | `test_production_adjust03_has_independent_time_ownership`、`test_deploy_job03_time_ownership_semantics`のcron/14100 literal assert | 導出値のassert＋固定cutoff/retry契約を検証。開始を変えてもtimeoutが旧値のままなら失敗させる |
| `test_release_probe_safety.py` | `invoke_guard()`、`test_soc_one_shot_never_bypasses_owner_transition`の時刻param | guard抽出harnessにresolver値を渡す。01:45/02:15など新guardと旧guardの非衝突、overrideでも禁止窓を越えないこと |
| `test_soc_cycle_probe.py` | `harness`、`test_probe_window_preserves_03_and_07_ownership`の02:15/02:16、早夜例外テスト | 予報01:30なら840秒budgetがその前に収まる境界へ。PS1/Pythonの同一判定、復元必須を維持 |
| `test_control_jobs_image_only_deploy.py` / `test_separated_release_contract.py` | `update_lines`、`$entryArgs`/`$restoreEntryArgs`assert、stage再開fixture | image-onlyの権限を広げず、新schedule stageの旧値・新値・一部成功・同一state resumeを別に検証 |
| `test_separated_calculation_approval.py` / `test_server_adapter_fixture_preparation.py` | `source_repo` / `repository` fixture、`CALCULATION_PATHS`、`calculation_patch_sha256` | 新JSONまたはloader/時刻契約だけの変更でも承認ハッシュが変わることを追加。新規未追跡ファイルがgit diffから落ちるfixtureにも注意 |
| `test_separated_runtime.py` / `test_forecast_snapshot.py` | `PublishedPlan` fixture、`raw_json`、保存`forecast_soc_percent`と`forecast_grid_charge_kwh` | 新metadataがない有効な旧planを拒否しないこと、02時保存hour値・SHA保持・metadataの監査用途を検証。schema/digest差だけで制御を止めるテストは追加しない |
| [test_soc_optimization_request.py](../../../tests/test_soc_optimization_request.py#L6) | `test_soc_optimization_request_forwards_legacy_arguments`、`request`、`captured`、`set(request.__dataclass_fields__)` | 追加window fieldも中継され、`captured['night_charge_window']`が同じ値であることをassert。既存の全field中継assertを維持 |
| [test_energy_model_runtime.py](../../../tests/test_energy_model_runtime.py#L114) | `test_context_uses_same_effective_night_soc_as_projection`、helper `_prepare_night_charge_with_pv_totals`、複数の`EnergyModelContext(...)` | context生成へwindowを追加し、初期SOC観測とprojectionが同じ開始境界を使うことをassert。`test_cost_optimization_request_preserves_zero_percent_cap`でもwindow伝播と既存0% capの保持を確認 |
| [test_empirical_runtime_wiring.py](../../../tests/test_empirical_runtime_wiring.py#L27) | fixture `runtime_inputs`、module `AS_OF=02:30`、`EnergyModelContext(...)`、`compute_night_charge_target(...)` | 共通窓を直接callerへ渡す。02時開始の新規plan生成試験は開始前のAS_OF、開始後拒否試験は02:30として明示的に分ける。全AS_OFを機械置換しない |
| [test_energy_model.py](../../../tests/test_energy_model.py#L510) | `test_compute_night_charge_target`等4箇所の`compute_night_charge_target(coeff, inp)` | 直接API呼出しのwindow追加へ対応し、従来03時の明示窓を使う互換結果と新02時結果を区別 |
| [test_clear_ghi_runtime.py](../../../tests/test_clear_ghi_runtime.py#L328) / [test_weather_fallback.py](../../../tests/test_weather_fallback.py#L230) | 直接`EnergyModelContext(...)`、前者の`replace(...)`経路、後者のmock `Clock` | constructor追加fieldへ対応。clear-GHI/fallbackのどちらでも同じwindowを保持し、mock時計と対象日を一致させる |
| 新規test案 | `test_night_charge_schedule.py` / `test_night_charge_schedule_integration.py` | JSON1項目を変え、実resolver出力、PS1呼出し、Python計画、予約、保存原本まで同じ設定が伝播すること。import順で値が固定され、同じprocessのテストだけ古い値を使う事故も検証 |

JS描画へ別の開始定数を追加しない。保存原本→read model→既存`charge_start_time`とhourly値を通し、既存bootstrap/時間別表示/モデル表示の5本と対応Pythonテストで表示を確認する。Web初期request数・DB読取・履歴lazyの契約は維持する。

今回のconstructor/直接API参照照合では、前回の26ファイルに含まれない上記6ファイル（request、energy_model_runtime、empirical_runtime_wiring、energy_model、clear_ghi_runtime、weather_fallback）も対象と特定した。これら6ファイルは今回sourceを確認しただけで未実行。563 PASSがこれらの合格まで含むと説明してはならない。

## 8. 不変値と実装前の判断事項

- 変更しない：`FORCED_MONITOR_CUTOFF`、`FINAL_STANDBY_START_CUTOFF`、`CONTROL_HARD_CUTOFF`、`GREEN_START`、`MODE_OPERATION_MAX_SECONDS`、`MODE_OPERATION_RELEASE_RESERVE_SECONDS`、`SOC_OPERATION_MAX_SECONDS`。
- 開始前倒しだけでは変えない：`NIGHT_GRID_LIMIT_KW=5.0`、`WAKE_SOC_FRACTION=0.98`、`FIRST_NIGHT_CHECK_SECONDS=3600`、`MIN_HANDOFF_SECONDS=120`、margin 300秒、料金校正係数・夜間料金23〜07、機器設定時間帯、23/07のmode-only責務。
- 実装で明示決定する：旧`elapsed_hours_after_03`の互換扱い、旧曲線metadataの明示復元、新controlと残存旧予約の移行手順、timeout保護契約の意図的変更。
- 保護規約：[PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md](../../current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md)。保護symbol・14100秒を実際に変更する前に引用commitを確認する。今回この規約や保護symbolは編集していない。

## Checks performed / CodebaseMemory queries / Additional files read

- 開始時は前回調査文書だけがuntracked、source HEADは上記commitのまま。`git status --short`、`git diff --name-only`を確認。
- CLI `index_status --project C-VSC-SolerControler`はready、indexed_at `2026-12-16T19:11:23Z`、9,147 nodes / 37,705 edges、partial14 / unusable0 / skipped0、watcher_disabled。
- 追加1-hop query：`MATCH (a)-[r:CALLS]->(b) WHERE b.name IN ['simulate_night_charge_capacity','night_charge_ac_kwh','build_night_soc_projection','run_current_optimizer','dispatch_resume','dispatch_from_env','reserve_time','run_resume','verify_calculation_source'] RETURN a.qualified_name,b.qualified_name LIMIT 55`、29件。表の直接caller/testのrouteに使用。
- focused `rg`で`compute_night_charge_target`/`night_charge_ac_kwh`/`simulate_night_charge_capacity`/request/context constructorの全app内直接参照を確認。graphにないempirical経路もsourceで確認した。similarity/dead-code推測で編集していない。
- 同じ直接API/constructorパターンを`tests/`へ照合し9ファイルを抽出。既存一覧の3ファイルに加え上記6ファイルのhelper/constructor/assertを確認した。ASTでは主要な現存クラス・関数28symbolの定義も検査した。
- 今回さらに読んだsource：`models.py`、`workflow`のdataclassとbuild経路、`empirical_planning.prepare_empirical_planning`、`BatterySocResponse`、`NightPlanSnapshot.make_plan_snapshot`、`cloud_job._read_plan_meta`、requestの全中継関数、PS1 curves validator、各表のfixture/guard/保存処理。全sourceやログは走査していない。
- 今回は文書のみの作業。アプリテスト・静的gate・Docker build・クラウド・実機操作は未実施。前回の563 PASSを今回の実行結果として扱わない。

## Files modified / Residual risks / Recommended next action

変更は本台帳の追加と親調査文書からのリンク・直接callerの補足のみ。source/config/testの実装変更、依存追加、commit/push、本番操作は行っていない。新規クラス名・引数名・metadataキーは提案で、利用開始された契約ではない。

symbolレベルの変更経路は特定できたが、実装後の正しさは未検証。最小の次作業は、唯一のJSON入力・immutable窓・resolverと03:00/02:00/02:30の連動契約テストを作り、本台帳の中継・消費側を接続すること。旧版互換とtimeout保護の判断を済ませてから本番反映をレビューする。
