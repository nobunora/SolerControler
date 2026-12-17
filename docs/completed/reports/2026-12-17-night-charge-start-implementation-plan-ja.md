# 夜間充電開始の単一設定化 実装仕様

調査対象 `176fd0635941ae2cd7fcd3877205d76f86f557a1` と作業ツリーの30分負荷対応差分。対象は予報02:30→01:30、制御03:00→02:00と、次回以降の時刻変更への連動。実行コードの変更はこの文書の範囲外。旧案を含む[変更台帳](2026-12-17-night-charge-start-symbol-inventory-ja.md)に優先する。

## 唯一の入力と変更範囲

既存の [night_soc_time_contract.py](../../../app/runtime/night_soc_time_contract.py) に `NIGHT_CHARGE_START = time(2, 0)` を置く。時刻変更はこの定数の値だけを編集する。Pythonはここを参照し、PowerShellは同じモジュールを `python -m` で呼んで必要な導出値を受け取る。モジュールの `__main__` ブロックでJSONを1回出力すれば足りる。追加ファイル、設定クラス、ウィンドウクラス、環境変数、設定ハッシュ、計画schemaは不要。Pythonの計算経路は既存の `app` 配下なのでDockerfileも対象外。テストでは定数を所有するモジュールを差し替え、他モジュールにコピーされた値や関数のデフォルト引数に固定しない。

| 定数の値（JST） | 予報cron | 制御cron | 06:45までの充電窓 | task timeout案 | 曲線長上限 |
| --- | --- | --- | --- | --- | --- |
| 03:00 | `30 2 * * *` | `0 3 * * *` | 225分 | 14,100秒 | 14,400秒 |
| 02:00 | `30 1 * * *` | `0 2 * * *` | 285分 | 17,700秒 | 18,000秒 |
| 02:30 | `0 2 * * *` | `30 2 * * *` | 255分 | 15,900秒 | 16,200秒 |

開始・締切の分は `hour * 60 + minute`。予報は開始の30分前。今回の対象は予報が同じJST日付に収まる開始時刻（00:30以降、06:45未満）。深夜をまたぐ予報は、既存の日付選択では前日分を選び得るため別仕様。入力範囲の確認はデプロイ時とテストで行い、毎夜の制御入口に条件を追加しない。

task timeout案は `max(14100, (06:55の分 - 開始分) * 60)`。後ろにずらした場合も既存上限を縮めない。06:45監視終了、06:50最終standby開始限界、06:55 I/O終了、07:00復帰、Cloud Run retry 3回と再試行前の300秒待機は既存どおり。**14,100秒は歴史的障害保護領域なので、変更には明示承認と回帰テストが必要。** 現行上限のまま02:00にすると継続監視が05:55頃で途切れ得る。02:00のcronだけを先に反映する手順は採用しない。[保護規約](../../current/agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md#L69)

## 計画・計算・保存で置き換える箇所

| ファイルと現存symbol | 現存変数・式 | 実装する内容 |
| --- | --- | --- |
| [night_charge_capacity.simulate_night_charge_capacity](../../../app/energy_plan/night_charge_capacity.py#L56) | 入力検査・計算双方の `range(3, 7)`、`interval_start`、`interval_end`、`start_offset_hours` | 交差する時間帯は `range(NIGHT_CHARGE_START.hour, (cutoff_minute + 59) // 60)`。現在の `begin/end` は時間単位として維持。`interval_start=max(hour + begin - start_minute/60, start_offset_hours)`、`interval_end=min(hour + end - start_minute/60, (cutoff_minute - start_minute)/60)`。既存の `duration=max(0, interval_end-interval_start)` で端数・経過済みを処理する |
| 同上の `NightChargeCapacity` / `first_half_load_shares` | `reached_offset_hours`、`hourly_soc`、`hourly_charge_kwh`、`hourly_pv_charge_kwh`、`first_half_shares` | クラス・属性・引数の変更なし。offsetの起点だけ共通開始になる。既存の30分配分、負荷kWhからkWへの換算、`headroom_kw=max(0,grid_limit_kw-load_kw+pv)`、SOC速度上限、0.5の時間平均フォールバックを維持。予測日の除外もそのまま |
| [battery_dispatch.night_charge_ac_kwh](../../../app/energy_plan/battery_dispatch.py#L25) | `charge_coefficient(3)`、`range(3,7)`、`duration=0.75 if hour == 6 else 1.0`、末尾`charge_coefficient(6)` | 速度不明時は `charge_coefficient(NIGHT_CHARGE_START.hour)`。速度がある場合、各hourの `duration=max(0, min((hour+1)*60, cutoff_minute)-max(hour*60,start_minute))/60`。未到達分の換算係数は締切直前のhour `((cutoff_minute-1)//60)` を使う。現存の引数は維持 |
| [workflow._load_execution_context](../../../app/energy_plan/workflow.py#L897) | `target_start=midnight+3h`、`planning_at`、`latest_soc` | `target_start=datetime.combine(対象日, NIGHT_CHARGE_START, tzinfo=zone)`。既存の開始前観測選択・有効なSOCの0を維持。`EnergyModelContext` に属性を足さない |
| [optimization.run_current_optimizer](../../../app/energy_plan/optimization.py#L280) | `start=time(hour=3)`、`elapsed=min(3.75, ...)`、既存 `night_charge_start_offset_hours` | 対象日の共通開始と06:45からelapsedを算出し、0〜窓長で制限。既存のrequest引数にそのまま渡す。価格最適化・シナリオ・費用最適化なしの各呼出しは共通合算関数を使用するため引数追加は不要 |
| 同上の2つの `night_grid_capacity` 診断 | `elapsed_hours_after_03` | `rg`でsource/test/scriptに読取側は確認されなかったが、保存原本のキーなので意味を変えない。新しい計画では既存キーを削除できるという判断にせず、既存キーの値だけ従来どおり対象日03:00基準とする。新キーを増設せず、実際の開始は既存 `night_soc_projection.charge_start_time` で判別する。実計算は必ず新起点の `elapsed` を使う |
| [night_soc_projection.latest_night_soc_observation](../../../app/energy_plan/night_soc_projection.py#L16) | `start=midnight+3h`、`min(generated,start)`、`csv_soc_effective_at` | 共通開始に置換し、CSVのSOCは区間終端という既存解釈を保持 |
| [night_soc_projection.build_night_soc_projection](../../../app/energy_plan/night_soc_projection.py#L35) | `start`、`projection['charge_start_time']`、`forecast_start`、`hourly_soc` / `hourly_charge` / `hourly_pv_charge`、`reached_at` / `arrival` | 共通開始を使う。予定文字列は `start.strftime('%H:%M')`、到達は`start + reached_offset_hours`。SOCは引き続き時点が `forecast_start` 以降だけ。電力量は従来の条件に加え、時の開始より計画生成が後でも未来の充電量が正なら保存する。具体的には時刻条件を `hour_start >= forecast_start or 当該hourの計算済み電力量 > 0` にする。電力予測ありの買電・PVと、速度のみのfallbackの買電に適用。開始後計画の夜間projection拒否は既存のままなので過去の充電量を生成しない。開始前の欠損hourを0で埋めない |

最後の行が旧案で抜けていた。開始02:30、生成02:10では02:00のSOCは保存対象外だが、02:30〜03:00の電力量は02時行に残す。`extract_hourly_forecast_from_plan` は既にこの2値を独立して読み、保存処理も独立フィールドなので画面やDBの追加変更は不要。画面のGantt用推定開始時刻は別経路。今回の時間別SOC・充電量の連動に不要なので、既存の推定表示には手を加えない。

`compute_night_charge_target`、`prepare_empirical_planning`、`SocOptimizationRequest`、`OptimizationDecision`、`PlanDocumentV1`、`PublishedPlan` は時刻変更のための変更対象から外す。先の30分負荷修正はそのまま合成される。`forecast_job._target_date` の06:45基準、`_validate_current_plan` の既存判定、既存JSON・SHAは維持する。

## 監視再開と曲線の置換箇所

| 現存symbol | 固定値・既存変数 | 実装する内容 |
| --- | --- | --- |
| [charge_resume_dispatch.dispatch_from_env](../../../app/runtime/charge_resume_dispatch.py#L87) | `origin`、`reference`、`charge_started_at`、`origin.hour < 3` | `origin.date() == now.date()` と既存のaware/elapsedチェックは維持する。下限判定は新規予約（`charge_started_at is None`）にだけ適用し、`origin` がその日の共通開始より早ければ既存フォールバックへ。再予約には保持済みの `charge_started_at` を使用する |
| [charge_resume_policy.reserve_time](../../../app/runtime/charge_resume_policy.py#L49) | `now.hour < 3`、`now`、`cutoff`、`delay` | 開始判定を上記の実行入口へ移し、この関数は対象日・締切・目標・marginから起床時刻を出す。`dispatch_resume` の実行経路が `dispatch_from_env` 経由であることはsource検索で照合し、現在の「開始直前は予約しない」テストは入口へ移す。`Reservation` と `MonitorState` の属性、`dispatch_resume` のpayloadは既存のまま |
| [separated_runtime.control.run_resume](../../../app/separated_runtime/control.py#L73) | `now.hour < 3`、`payload['date']`、`payload.get('charge_started_at')` | 時刻下限を分単位の共通開始へ置換。共通開始より早い場合だけ、同日で `now` 以下の有効な既存 `charge_started_at` を持つ予約を通す。旧データに値がない場合は共通開始以後なら従来どおり扱う。既存の版取得、切迫時のstandby、06:55フェンスは維持。通常起動の入口へ開始前拒否を追加しない |
| [charge_resume_policy.validate_night_curves / adaptive_night_duration](../../../app/runtime/charge_resume_policy.py#L87) | 2つの `14400` | 同policyに共通関数を1つ置いて `max(14400, 監視窓秒 + 900)` を返し、両方が使う。追加引数・曲線schema変更は不要。既存の曲線数、非単調値、外挿の扱いを維持 |
| [measure_fastest_charge.measure_night_curves](../../../scripts/measure_fastest_charge.py#L73) | `at` の`180 <= minute < 405`、`curve[-1][0] <= 14400` | 終了を既存06:45定数へ、曲線長を上記policy関数へ。対象はSOC/terminal監査ログから同日・同目標、終端確認、単調性を満たした曲線。採集に現在の開始時刻からの下限を掛けず、すでに前倒しした夜のログも将来の時刻変更で切り捨てない。空の曲線や既存の不完全データは引き続き除外 |

`configure_charge_resume_from_env.ps1` の `$validator` と `backtest_charge_resume.backtest` は既存の `validate_night_curves` を呼ぶため、入力schemaも引数も変えない。06:45の独立deadline、キュー失敗時に通常監視を継続する経路も維持する。

## PowerShell・反映の具体的な範囲

`night_soc_time_contract.py` のCLI出力に `start_minutes`、`forecast_minutes`、`control_cron`、`forecast_cron`、`control_timeout_seconds` の5項目だけを載せる。PS1の既存 `$ownerMinutes` / `$minutes` はそのまま、165/195を `start_minutes ± 15` に置換する。`run_cloud_job_from_env.ps1` の2つの150は `forecast_minutes` へ。`kpnet_soc_cycle_probe.probe_window_allowed` も同じ導出規則をPythonで使う。840秒の試験・復元予算、他時間帯、明示承認を維持する。固定値を検索した結果、対象のガードは [deploy_separated_runtime.ps1](../../../scripts/deploy_separated_runtime.ps1#L286)、[run_kpnet_soc_setting_probe_from_env.ps1](../../../scripts/run_kpnet_soc_setting_probe_from_env.ps1#L28)、[run_cloud_job_from_env.ps1](../../../scripts/run_cloud_job_from_env.ps1#L50)、[kpnet_soc_cycle_probe.py](../../../scripts/kpnet_soc_cycle_probe.py#L53) の4箇所。

| 経路 | 実装箇所と操作 |
| --- | --- |
| 既存の通常Job定義 | [deploy_gcp_jobs.ps1](../../../scripts/deploy_gcp_jobs.ps1#L721) の `$Job03Name` のtask timeoutと、`Upsert-SchedulerRunJob`を呼ぶ制御・予報の2行。既存 `$ForecastSchedulerName` の既定値は `solar-forecast-daily-0230`。リソース名に時刻が入っていても既存名のまま。`$SkipSchedulerDeploy`、`$SkipForecastSchedulerDeploy` などの適用範囲を広げない |
| 分離構成の既存正式入口 | [deploy_separated_runtime.ps1](../../../scripts/deploy_separated_runtime.ps1#L270) の `control` 成功後に、既存 `Invoke-Stage` / `$state.stages` で管理するschedule反映を1工程だけ置く。この工程でJob03のtimeout、予報Scheduler、制御Schedulerの順に、各リソースをdescribeして差があるフィールドだけ更新しread-back。既存region、timezone、ターゲット、認証、queue関連環境を維持。Schedulerは `.env` の既存 `GCP_SCHEDULER_REGION` を使用。現在のScheduler名は既存の名前・ターゲットで読取照合する。環境に別名がある場合も名前に新時刻を付けて作成しない |
| 中断再開 | 上の工程は既存commit・StatePathを使用。各read-backで一致したものは更新不要。中断後もdescribeから始め、未反映の値だけ更新する。06:45 guardや既存稼働・予約を新規作成し直さない。最終 `verification` は既存image確認のほか、この3値を読み返す。同じ変更の一部成功が起きても、全件一致を確認するまで完了扱いにしない |
| 反映対象外の入口 | `deploy_control_jobs_image_only.ps1` と `deploy_separated_forecast_from_env.ps1` は現行scopeのまま。特に予報限定はSchedulerが変化しないことを既存テストが検証する。分離構成でここを使って時刻を反映する設計は不可 |

工程全体は競合しない運用時間帯で実施する。既存のcontrol stageには旧開始付近の禁止窓がある。移行日時には旧・新のうち両方で充電や予報が動いていない既存の昼間作業枠を使えば、旧新用の設定項目や二重の時刻ガードは不要。保護されたJobの実行上限の変更と、本番反映の承認は別の判断とする。

## テストと完了判定

- `test_night_soc_projection.py` に、02:30開始で02:10発行、02:00のSOCなし・02時の充電量あり、03:00のSOCは当該電力量を反映する例を追加。負荷/PVありと既存の速度のみfallbackの2経路。02:00開始の5 kW暖房例、末尾06:45、既存の0と欠損も確認する。
- `test_soc_cost_optimizer.py` の30分暖房CSVを起点に、03:00／02:00／02:30で同じ容量関数と保存値の整合を比較する。`test_soc_optimization_request.py` の既存全属性の中継テストはそのまま。余力は `max(0, 5-load+pv)` と既存電池速度の小さい方。平均負荷だけに戻ったときは既存結果を維持する。
- `test_charge_resume_candidate.py` の開始下限ケースを `test_charge_resume_dispatch.py` の実行入口に移す。新規02:00開始時の予約、02:30開始直前の新規予約抑止、予定を後ろに変えた場合も同日の先行予約を再開できること、03:00以後の再予約、受付不明の継続監視、06:45/06:50/06:55を確認。停止・版・目標判定はガードごと維持する。
- `test_night_charge_curves.py` は02時台の採集と14,400秒超の検証を追加。既存の `starts_at` とschemaで旧曲線を読めること、既存validatorを呼ぶPowerShellとの整合を確認する。
- `test_release_probe_safety.py` / `test_soc_cycle_probe.py` のfixtureに共通CLIの導出値を渡す。02:00開始時の01:45〜02:15の既存禁止窓と、01:30までに840秒を収める境界を確認する。03:00に戻した場合の従来結果も確認する。
- `test_production_deploy_scripts.py` と `test_cloud_job_runner.py` のcron/14,100リテラルを導出結果と既存retryフェンスのassertに切り替える。`test_separated_release_contract.py` で既存stageのfake cloudを使い、旧値3件、1件だけ反映済み、全一致で書込み0、予報限定・image-onlyで変更0を確認。新しい本番試験フローは作らない。
- [prepare_server_adapter_fixture.CALCULATION_PATHS](../../../scripts/prepare_server_adapter_fixture.py#L19) には実効時刻を左右する `app/runtime/night_soc_time_contract.py` だけを追加する。`test_separated_calculation_approval.py` で定数1行が既存の承認SHAに含まれることを確認する。通常制御でこのハッシュを検証する処理は追加しない。
- [verify_separated_runtime_parity.ReplayClock](../../../scripts/verify_separated_runtime_parity.py#L29) の03:00は凍結バックアップの旧時刻を比較する入力。現行開始定数に置き換えると旧経路と新時刻を混同する。既存同等性テストは旧時刻を維持し、新時刻は上記の独立fixtureで検証する。

## 調査の根拠と残る確認

CodebaseMemoryのローカル索引 `ready`（9,149 nodes / 37,743 edges、PowerShell等のpartial 14件）。容量、AC換算、予約、再開、計算承認の直前callerを22件確認。固定リテラル、保存キー、デプロイスクリプトは `rg` とsourceで照合した。保護規約と正規ランブックの運用scopeを参照した。今回の差分は文書のみ。実コード・本番設定・クラウドの現在値は変更・検証していない。既存2400件PASSは30分負荷修正の検証結果であり、この時刻変更の合格結果ではない。
