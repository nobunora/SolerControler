# 過去の障害に基づく変更保護領域

この文書は、最近の障害と、その少し前までの修正履歴から、再変更で同じ事故を起こしやすい箇所を固定するための作業規約である。対象はファイル全体ではなく、記載したシンボル・定数・設定群に限る。

## 変更規則

2026-12-27 利用者承認の移設(旧単一image構成の廃止): 02:00充電Job(03)の再試行3回と、設定往復Jobの再試行0回・Schedulerなしの
定義は、旧`deploy_gcp_jobs.ps1`から`scripts/separated_job_manifest.json`へ移した。lockの文面は
`scripts/apply_job_manifest_from_env.ps1`の`Assert-ProtectedJobContract`へそのまま移し、一覧が保護値と違う場合は本番を読む前に拒否する。
値・再試行前の300秒待機・時刻境界は変えていない。`test_night_soc_protected_contract.py`、
`test_deploy_job03_time_ownership_semantics`、`test_historical_failure_protection.py`、`test_job_manifest_apply.py`で保護する。

2026-12-26 利用者指示の修正: 解除されないロックで処理を止めないため、実績取込みの未解決ロックに期限を付ける。
取込みworkerは900秒(Job上限600秒+余裕)を過ぎた未解決の`active`だけを引き継ぎ、画面は`busy`と、
受付から20分を過ぎた既知の実行の待ちだけを解除する。下の2026-12-05の「不明保存」の保護はこの期限内で維持する。
ブラウザ受付不明(`unknown`)のGET照合だけ・POST再送なし、解除時のPOST 0件、保存済み公開の再開条件は変更しない。
`test_dashboard_actual_import.py`の`test_unresolved_lock_is_taken_over_only_after_the_job_limit`と
`test_dashboard_actual_import.js`で期限前の拒否、期限後の引継ぎ、`unknown`の非解除を保護する。
CSV取得のやり直しは保護領域の外(`app/kpnet/csv_direct.py`)に置き、履歴回復先行の順序は保持する。

2026-12-26 利用者承認の修正(請求期間の欠損日): `validate_current_billing_history`は、現在の請求期間に
昼間の買電が1件もない日があっても計画を止めず、欠損日を返す。影響は料金段階の見積りだけで、この確認が守る保存データはない。
計画の`weather_history.history_selection`に`billing_history_status`と`billing_missing_days`を残し、
ログ`billing_history_degraded`を1行出す。欠損日がない場合の計算結果は変わらない。
引き続き保護するもの: 欠けた累積だけで安い第1段階と判定しないこと(2026-10-08の障害)、欠けた日の買電量を推測しないこと。
前の請求期間がそろっていれば既存の見込み(前期間の実績)が不足を補う。そろっていない場合だけ、
`missing_billing_days_projection`が第2段階(段階を判定しないときの既定単価と同じ)から計算する。
揃った日が1日もない場合の停止は変えない。`test_forecast_monitoring_history.py`で保護する。

2026-12-26 利用者承認の修正(予測ジョブのやり直し): `forecast_job.generate_forecast_plan`は、DB更新と計算が
早く失敗した場合だけ、それぞれ1回やり直す。初回のコマンド・環境・240秒の上限は変えない。
時間切れはやり直さない。ジョブ開始からの経過時間で判定し、600秒から起動待ちと公開の120秒、待機10秒
(DB更新では計算の60秒も)を除いて240秒残る場合だけ行う。2回とも失敗なら最初の失敗でジョブを終える。
2回目が安全な根拠: 実績・日次集計・天気・料金はキー指定の上書き、PV台帳とPV校正値は世代照合つき、
計算の出力は未公開の専用ファイルで、計画の公開は呼出し元が1回だけ行う。機器への書込みはない。
引き続き保護するもの: 履歴回復→CSV→DB更新→計算の順序、計画の公開と採用の契約、CSV取得にやり直しを重ねないこと。
`test_forecast_job.py`、`test_recovery_precedes_actual_refresh_and_current_publication`、
`test_retry_after_a_partial_database_step_does_not_duplicate_saved_rows`で保護する。

2026-12-06 利用者承認の時間境界修正: 通常の予測生成は06:45まで当日の復旧を許し、
06:45以降は翌日を選ぶ。対象日は計算・採用・保存まで固定し、終了済みの夜を現在SOCから再計算しない。
forecast_jobの履歴回復先行、原本SHA、plannerの採用後公開、夜間再予測拒否は保持する。
画面はJST当日を初期表示し、未生成を前日や0で代用しない。明示過去日は維持する。
test_forecast_calendar_boundary.py、test_forecast_job.py、test_separated_runtime.pyと
test_dashboard_hourly_display.js、test_dashboard_snapshots.pyで日跨ぎ・03時・先行読込みを保護する。
詳細はFORECAST_CALENDAR_BOUNDARY_JA.mdを参照。

2026-12-05 利用者承認の修正: 全起動時間を最小化するため、瞬間最速・曲線最短の方式を置き換える。
目標SOCの98%までの条件付き平均時間からばらつき0.5標準偏差と既存300秒余裕を引く。
最初は1時間以内に短く進捗を確認し、元の開始SOC/時刻と似た夜を重み付けして再推定・再休止できる。
固定計画版・開始情報を予約override内だけで保持し、同じ03所有時間内で監視だけを繰り返し引き継ぐ。
2曲線未満・記録範囲外は外挿せず従来監視を継続する。再開Jobはforcedを再設定しない。
時刻所有権・実目標・停止契約・予約不明時の従来監視を維持し、DB/lease/terminal stateを追加しない。
ブラウザ受付不明の手動操作はGET照合だけを許し、POST再送は許さない。
受付時刻より新しいactiveと実行受領票の保存・公開成功が一致し、activeの再読取りも不変の場合だけ、
その新しい公開結果へ表示を進める。元の不明POSTが失敗したという認定や自動再送は行わない。
`test_night_charge_curves.py`と`test_dashboard_actual_import.py/js`で境界・不明保存・競合・POST0件を保護する。
`test_charge_resume_dispatch.py::test_resumed_worker_can_repark_without_another_forced_or_standby_write`で
再休止がforced再設定や早期standbyを書かないことを固定する。

2026-12-04 利用者承認の03時監視再開候補：03時の開始時刻と同じ計画版を維持し、
過去最速の実SOC増加と起動余裕で必要増分90％前に予約した同じ03所有者の別実行へ監視だけを移す。
再開入口はforced SETを行わず、予約失敗・受付不明は元の監視を継続する。
不変の既存control_plan_versionsの読取りだけを追加し、Firestore書込み、lease、terminal-state保存、
23/07の依存は追加しない。06:45/06:50/06:55の境界、mode-only、実SOCの鮮度と連続失敗契約を維持する。
`test_charge_resume_dispatch.py`で開始一回、監視再開、予約失敗、計画版固定を保護する。
本番運用の受入は同commitの正式gate、予約の実配送、実SOC・停止読戻し・復元を別々に要求する。

2026-10-07 利用者承認の役割分離: 計算・CSV取得は計算用入口へ集約し、制御用入口は対象日・有限値・原本SHAを検証した公開計画を使用する。既存監視の操作・SOC・時刻契約は維持し、同じCSV由来の充電速度推定を任意引数で受け取る。旧入口の既定動作は維持する。`tests/test_separated_runtime.py`で原本一致、旧監視との操作トレース一致、欠損計画、23/07のDB非依存、時刻境界を検証する。移行・削除条件は `docs/current/architecture/SEPARATED_RUNTIME_MIGRATION_JA.md` に従う。

2026-10-03 利用者承認の保存復旧: 03時の計画生成直後に、独立した子プロセスで最大20秒の詳細JSON保存を行う。06:45まで60秒未満なら開始せず、保存失敗は明示して制御を継続する。これは監査データの保存だけであり、lease・過去計画fallback・07 gate・Drive末尾処理は復活させない。`tests/test_plan_snapshot_recovery.py`で失敗・期限・版保持・復元を検証する。

`HISTORICAL_FAILURE_LOCK` コメントが付いた領域は、通常のリファクタリング、簡略化、命名変更、既定値変更の対象にしない。変更が必要な場合だけ、次を満たしてから編集する。

1. 変更理由、影響する過去の障害、現行の実機または保存データによる根拠を変更説明に記録する。
2. 先に過去の失敗を再現する回帰テストを追加または更新する。
3. 外部状態を使う場合は、実機の候補値・read-back・復元結果を確認する。モックだけで成功扱いにしない。
4. `code-quality-audit` の適用チェック、対象テスト、必要なら本番ゲートを実行する。
5. 本番反映は `docs/current/ops/PRODUCTION_DEPLOYMENT_RUNBOOK_JA.md` に従い、失敗状態を手動で成功に書き換えない。

`tests/test_night_soc_protected_contract.py` は2026-08-28のSOC 0%事故用の必須ガードである。夜間SOCに限らず、ソース・設定・テスト・デプロイ変更を行う全ての変更で通常のpytest/preflightに含め、lockコメント、production default、連続した目標SOC、23→03→07のdevice read-backと時刻所有権を同時に確認する。このテストをskip、削除、warning化してはならない。

## 保護対象と根拠

| 保護対象 | 過去の根拠 | 再発防止する事故 | 拘束内容 |
| --- | --- | --- | --- |
| `app/operations/forecast_snapshot.py::_forecast_run_id` | `102b954`の時刻metadata追加を含む`4661fc7`で2026-11-05の正式gateがoriginal:run_mismatchにより停止 | 派生表示時刻の追加で、保存された予測原本を別runと誤認し容量・SOCを未検証にする | 従来の予測値・発行時刻・出典のidentityを保持する。派生interval_start/interval_end/forecast_soc_atだけはID入力から除外する。時刻metadataはデータ層に保持し、`test_derived_time_metadata_preserves_legacy_forecast_identity`の固定IDとnative原本照合を緩めない。 |
| `app/kpnet/workflow.py::run_kpnet_mode_only_profile(profile="forced")`、`app/runtime/cloud_job.py::_RunnerMonitorDevicePort.apply_profile` | 2026-08-23以降の実機確認を2026-09-18に更新: 強制充電モードは `SocChargeMode` の値に依存せず動作する | `SocChargeMode` 候補取得・設定・read-backを強制開始条件にすると、不要な設定API失敗で強制充電そのものが開始できなくなる | 03時forced mode-onlyは `BatteryOperatingMode` をforced候補へ変更するだけとする。`SocChargeMode` は候補取得せず、設定せず、read-back判定対象にせず、現在値を保持する。充電停止は引き続き03時監視の実SOCと最終計画SOCで判断する。 |
| `app/runtime/slot_orchestration.py::_run_night_23` / `_run_adjust_03` / `_run_day_07`、`app/runtime/night_soc_time_contract.py` | 2026-08-29 利用者承認による `d1d7792` / `f2cfa51` の cross-slot ownership 置換。2026-09-18、07時点で実機がstandbyのまま残っている事象を確認し、利用者要件として07時の復帰先をeconomy、`SocEconomyMode=0%`へ明示変更。2026-09-22、economyは売電を優先し蓄電池へ充電できないため `fa3ef5c` で復帰先をgreenへ戻した | 03の失敗・再試行や遅い03書込みが07の日中モード復帰を止める、または07後にstandby/forcedで上書きする | 23はstandby一回、07はgreen一回を無条件read-backし、07では `BatteryOperatingMode` だけを変更する。`SocEconomyMode` を含むSOC設定、充放電時間帯、契約電流、停電時設定は現在値を保持する。03は06:45 realtime監視停止・06:50最終standby開始停止・06:55 I/O停止の単独所有とする。時刻は `night_soc_time_contract.py` を唯一の実行根拠とし、23/07へcross-slot依存を戻さない。2026-09-18のstandby残留は、この仕様変更とは別に07 Job実行・SET・read-backログを調査する。|
| `scripts/deploy_production_from_env.ps1::Get-DeploymentStageRecord`、`Invoke-DeploymentStage` | `0bc046b`, `92c32d0`, `5e46ff8` | 実行済みCloud操作が状態ファイルへ保存されず、再実行で不要な再ビルド・再実行や手戻りが発生する | OrderedDictionary と PSCustomObject の両方を明示的に扱う。成功した段階だけを resume でスキップし、stage状態の動的メンバー解決に戻さない |
| `app/forecasting/pv_physical.py::HOURS`、`OUTPUT_HOURS`、補正スケール | `4af0d59`, `f35a74f` | 05:00の物理PV出力を追加する際に、既存の07:00以降のSOC計画・校正スケールまで変わる | 出力時間窓の拡張と、既存計画時間の校正を分離する。時間窓・EWMA/実績比率の意味を変更する場合は同一入力の前後比較を行う |
| `static/cards/hourly_forecast.js::estimateHourlyForecastSoc`、`static/dashboard_calculations.js::forecastSocFromLatestActual` | 2026-09-05 ローカル画面で計画SOC欠落時に予想SOC系列が全点null | 保存計画が一時的に欠けただけで時間別予測グラフの予想SOCが消える | 計画SOCが有効なら従来の07:00目標起点を維持する。計画SOCが欠けても時間別実測SOCがあれば、最新実測値を起点に以後を予測して系列を残す。実測SOCもない場合だけ表示不能とする。 |
| `static/cards/hourly_forecast.js` の `compute` にある00〜06時SOC合成ブロック、`static/dashboard_calculations.js::forecastNightSocAtHourStart`、`scripts/pre_release_local.ps1` の時間別表示テスト実行 | `1dd21ae` の夜間実測復旧後、保存07〜23時SOCの導入で夜間が再度消失。`848c3cf` / PR #78で復旧。2026-10-14利用者指示で保護を追加 | 日中の保存計画がある場合やスナップショット更新後に00〜06時SOCが全点nullとなる | 保存07〜23時SOCの有無にかかわらず夜間合成を実行する。有効実測0〜100（0を含む）は計画・容量が欠けても表示し、欠損実測は同日計画・単一容量・有効予測・全7夜間区間がそろう場合だけ07時起点の時間開始SOC参考値を使う。参考値0も欠損扱いしない。真の欠損を実測として埋めず、保存07〜23時の値と計画ピークを変えない。`tests/test_dashboard_hourly_display.js`、`tests/test_dashboard_calculations.js`、`tests/test_dashboard_forecast_soc_contract.py`で検証し、時間別表示テストを通常リリースゲートから外さない。保護範囲はこのブロックと関数・テスト実行であり、描画関数全体ではない。 |
| `app/energy_plan/monthly_projection.py::previous_billing_period_for_target`、本番の月次料金環境値 | `541cd60` | 当月前半の観測だけ、または根拠のない第3段階ペナルティを使い、SOC目標に余計なバイアスを加える | 前月の実績を基準にし、料金・売電・ペナルティの未確認契約値を発明しない。料金入力はCSV読込から目的関数まで通し、raw集計と計画値を比較する |
| `app/kpnet/settings_roundtrip.py::run_settings_roundtrip`、`scripts/separated_job_manifest.json` と `scripts/apply_job_manifest_from_env.ps1::Assert-ProtectedJobContract` の設定テストJob(`solar-battery-settings-roundtrip`)、`scripts/deploy_production_from_env.ps1` の `settings_roundtrip` stage | `ee84e43`, `bf48f42`, `5e46ff8`、2026-09-04 非制御scope境界、PR #42 指示 | 実機設定を変更したまま戻らない、実行済みテストがデプロイ状態に記録されない、またはdashboard/forecast-only検証のためだけに無関係な実機設定変更を発生させる | runner/fullではsettings round-tripを必須とし、実行時だけ有効、保持時間60秒固定、初期スナップショットへ復元してread-back確認、Cloud Run retryは0回、Schedulerは作らない。復元処理と状態記録を削除・省略しない。dashboard-only と control Job revisionを変更しない明示`forecast` scopeでは実機round-tripを起動せず、stageを`skipped_not_applicable`として記録する。`control-readonly` は更新経路として拒否し、23/03/07 の更新は clean worktree、immutable image、必須 live probe を強制する `deploy_control_jobs_image_only.ps1` のみを使う。これらのscopeで`skipped_manual`へ緩めない。 |
| `app/settings/forced_charge.py::ForcedChargeSettings.from_env`、03 Job target | 2026-08-29 利用者承認 | 計画値と実機制御値の差を隠す | 0/30/50/80/100 を連続した実効目標とし、0は直ちにstandbyへ遷移する。|
| `app/runtime/cloud_job.py::_RunnerMonitorDevicePort.read_soc`、`_monitor_partial_forced_and_stop` | 2026-09-06 設定SOC 100%に対して実績65%で停止（`c6de93c`）。2026-10-10 利用者承認で古いWeb SOC経路をアプリAPIへ置換 | 遅延CSV・キャッシュ済みHTMLが03制御へ混入すること、またはSOCの単発取得失敗で強制充電を早期終了すること | 03制御SOCは `measureFlg=GW` の完了応答だけを使い、測定時刻が今回の要求以降であることを検証する。HTMLパーサー・CSV fallback経路は削除し復活させない。監視中の取得失敗は連続回数で数え、正常取得でリセットし、`max_consecutive_soc_failures` 到達時だけstandbyへ遷移する。60秒の取得予算と06:45/06:50/06:55の時刻所有権は維持する。`test_soc_api.py` と既存監視回帰テストで保護する。 |
| `app/kpnet/workflow.py::_preserve_night_soc_fields` (`EVIDENCE_20260829_SLOT23_PRESERVE`) | 2026-08-28 23:00実機読戻しでgreen=1のまま。2026-09-18、利用者要件としてmode切替時の不要な設定変更を禁止 | `batteryOperatingMode`までpreserveするとstandby=5をgreen=1で上書きする。一方、mode以外の値を固定profile由来にするとSOC・時間帯・契約電流・停電設定などを不要に変更し得る | `batteryOperatingMode`はpreserveせずstandby候補だけを書き、その他の書込み対象フォーム値はすべて直前の現在値を保持する。forced mode-onlyは`BatteryOperatingMode`だけ、07 greenも`BatteryOperatingMode`だけ変更する。回帰テストで差分項目を固定する。 |
| `app/kpnet/profile_builder.py::_pick_battery_operating_mode_code` (`EVIDENCE_20260829_STANDBY_CANDIDATE`) | 2026-08-29実機候補値（0=economy, 1=green, 3=forced, 5=standby） | 旧standby=0 fallbackは経済モードを書き、待機read-backの意味を壊す | standbyは候補ラベルから5を選び、候補不在はfail closedする。実候補4値の回帰テストを必須とする。 |
| `scripts/separated_job_manifest.json` の03 Job `max_retries: 3` と `scripts/apply_job_manifest_from_env.ps1::Assert-ProtectedJobContract`、 `app/runtime/cloud_job.py::_wait_for_03_platform_retry` (`EVIDENCE_20260909_JOB03_RETRY`) | 2026-09-09に03強制充電設定が時間予算例外で失敗し、実績SOCが0%のままになった。2026-08-29の無待機再試行は別plan_id/lease不整合を起こした | retryが即時に03制御へ入り、07:00所有権や元のread-back失敗を覆い隠す | Cloud Run retryは3回まで、retry taskは03 controller前に300秒待機して構造化ログを出す。06:45/06:50/06:55の既存I/Oフェンスと23/07の独立性を維持する。timeoutは14100秒を下限とし、設定された開始から06:55までを覆う。03:00では14100秒、02:00では17700秒。局所lock・一覧の03定義・待機ログ・開始時刻別timeoutの回帰テストを必須とする。 |

`app/runtime/cloud_job.py::_monitor_partial_forced_and_stop` は、03制御結果の監査用として、単独のJSON stdout行（`message="03-terminal-audit"`）を最大1件出力してよい。この出力はbest-effortで、失敗しても制御・exit code・07へ影響してはならない。Firestore、DB、lease、owner、cross-slot hand-off、terminal-state保存は引き続き禁止する。

## 2026-10-17 夜間SOC表示契約の承認済み置換

利用者が原因調査と修正案を承認し、修正・マージ・本番反映を指示したため、上表の
`forecastNightSocAtHourStart` による07時からの逆算と実測による計画線上書きは退役する。
開始時刻欠損で04〜07時へ置換した結果、04時の表示0%と実機39%が乖離したことが根拠である。
新契約は [夜間SOC表示計画](../architecture/NIGHT_SOC_DISPLAY_PLAN_JA.md) に従う。
保存夜間計画は計画線、実測SOCは独立線とし、実測0を含め計画欠損時も実測を表示する。
保存夜間計画が欠けた区間は未確定とし、架空の時間帯・均等配分で補わない。
07〜23時の保存値・日中ピーク、異なる計画版の結合拒否、実機制御時刻と停止条件は保持する。
`tests/test_dashboard_hourly_display.js` の実測0・独立系列・保存夜間計画・欠損回帰と
`tests/test_dashboard_forecast_soc_contract.py` の保存出典契約で旧障害の保護を継続する。
時間別表示テストを正式gateから外さない。

2026-12-28、利用者の承認により `estimateHourlyForecastSoc` と00〜06時SOC合成ブロックを
`static/dashboard.js` から `static/cards/hourly_forecast.js` へ、内容を変えずに移した。

## 2026-12-27 利用者承認で退役した保護契約(使われていないコードの削除)

利用者が「使われていないコード判定を個別に確認してから削除する」条件で承認した。次の契約は、守る対象の
コードがどの実行経路からも呼ばれないことを確認し、コードと同時に退役した。動作中のコードを守るlockは変更していない。

- `app/runtime/plan_persistence.py`の夜間SOC所有権取得(`acquire_night_soc_lease`)。守っていた障害は、
  Firestore transactionを開始する前に読み取る、またはgeneratorの戻り値を扱えないことで、所有権を誤って
  拒否・上書きする事故(`79361c4`、`f910b98`、`0a804f4`)。最後の呼出し元は2026-08-30の`badd209`で
  03時制御から外れた。23/03/07の制御にleaseやDB依存を戻さない契約は、上表と`slot_orchestration.py`、
  `cloud_job.py`、`separated_runtime/control.py`のlockで引き続き保護する。
  同じファイルに残っていたSOC判断フィードバックの書込み処理は、2026-12-27に利用者が機能ごとの削除を決めたため、
  ファイルと一緒に削除した。この書込み処理と読取り処理にlockはなかった。
- `app/energy_plan/pv_selection.py::_build_selected_pv_forecast`のlock。守っていた障害は、SQLiteの校正履歴が
  選択済みの7日を広げ、旧PV校正に範囲外の日を混ぜる事故(2026-10-08の修正`ebe998b`で追加)。最後の呼出し元は
  2026-10-12の`c9f5312`で新しい発電モデルへ置き換わった。予測履歴を完全な実測7日に限る契約は、
  `app/energy_plan/monitoring_history.py`のlockと`test_forecast_monitoring_history.py`で引き続き保護する。
- `app/forecasting/correction_model.py::_physical_vector_residual_correction`のlock。守っていた障害は、欠損した
  発電実績を実測0として残差学習し、予想を7.6392 kWhから3.5021 kWhへ下げた事故(2026-10-07、`5bd41fa`)。
  同じ`c9f5312`で呼出し元がなくなった。欠損を0にしない契約は、消費補正が今も使う
  `app/forecasting/correction_calculations.py::actual_hourly_totals_by_day`のlockと
  `test_physical_pv_residual_quality.py`で引き続き保護する。

## 履歴の扱い

### 2026-11-03 実績SOCの時点整合

利用者が時間境界の厳密な整合を指示したため、夜間SOCの独立実績系列は新artifactで毎正時の
`actual_soc_at_hour_start_percent`を使う。旧`actual_soc_percent`は時間内最終値として保存契約を維持し、
旧artifactを読む場合はラベルで区別する。07:30を07:00へずらさず、正時の0%を有効値として保持し、
正時欠測を30分値で補わない。計画の独立表示・保存17点・ピーク・03/07制御時刻は変更しない。
`test_soc_actual_compares_exact_hour_and_does_not_substitute_half_hour`と既存時間別表示回帰を必須とする。

### 予測履歴7日と請求期間の分離（2026-10-08障害）

`app/energy_plan/monitoring_history.py` の `HISTORICAL_FAILURE_LOCK` は、予測に
直近の観測が揃った7日を使い、最新CSVの月で期間を切らない契約である。
当日・未来・欠損・非有限・負の発電/消費を含む日を学習せず、有効な実測0は保持する。
SQLite校正履歴が選択済み7日を広げることを禁止していた`pv_selection.py`のlockは、2026-12-27に旧PV経路と同時に退役した。
料金評価はこの7日に切らず、永続監視実績から現在と直前の請求期間を取得する。
現在の請求期間に欠けた日がある場合は正常な料金累積を発明しない。2026-12-26の利用者承認により、
停止はせず、欠損日を記録し、欠けた累積だけで料金段階を決めずに続ける(冒頭の同日の項を参照)。
10/8の障害では9月分145.960 kWhが欠落し、累積27.161 kWhで朝5%を採用した。
正しい累積173.121 kWhだけを渡す再計算では朝57%となった。
既存`541cd60`の直前請求期間参照と、PV欠損を0にしない保護は維持する。
`tests/test_forecast_monitoring_history.py` が月跨ぎ・年跨ぎ・欠損日・CSV金融値の
集計・重複排除・期間欠落時に欠けた累積だけで安い段階を使わないことを固定する。ダッシュボードSOC起点の契約は変更しない。

2026-10-15の消費学習修正では、利用者承認により消費専用の学習窓を分離した。
`recent_forecast_rows` の既定7日とPVの選択済み7日を維持し、消費学習のみ明示日数を指定する。
完全日・実測0・未来除外・請求期間の契約は同じである。
学習窓は [消費学習履歴契約](../architecture/LOAD_TRAINING_HISTORY_JA.md) に従い上限を設け、
`tests/test_load_training_history.py` で学習適用とPV入力期間の分離を追加検証する。

### PV残差の欠損と実測0（2026-10-07障害）

`app/forecasting/correction_calculations.py::actual_hourly_totals_by_day` の
`HISTORICAL_FAILURE_LOCK` は、欠損・NULL・非有限・負のPVを実測0として学習しない契約である。
10/6の保存入力では139件中111件が欠損で、物理予想7.6392 kWhが3.5021 kWhへ下方補正された。
有効な実績との組だけでは8.1773 kWhとなった。この差を天気の誤差として扱わない。
無効な計測区間を含む時間はPVキーを除外し、後続の有効区間で復活させない。
日別の比率学習にもこの欠損を0として戻さない。実測0は保持する。
`tests/test_physical_pv_residual_quality.py` が欠損、集計順序、実測0の回帰を固定する。
残差補正`_physical_vector_residual_correction`のlockは、2026-12-27に旧PV経路と同時に退役した。
保存済みの過去予想は当時の原本として保持し、この修正で後日の計算値へ置き換えない。

### 予想履歴と表示の共通契約（2026-10-06障害）

保護対象は `app/operations/forecast_recovery.py::recover_missing_forecast_snapshots`、
`app/runtime/forecast_job.py::main`、`app/operations/domain.py::extract_hourly_forecast_from_plan`、
`app/operations/forecast_persistence.py::_complete_hourly_rows`、
`app/dashboard/aggregation.py::_build_energy_daily`、
`app/dashboard/firestore_repository.py::_build_firestore_daily_reviews`、
`app/dashboard/history_reconstruction.py::_metadata_matches_forecast_row` の
`HISTORICAL_FAILURE_LOCK` コメントと以下の契約である。

- 7月16日の `93e8c3c` は予想抽出を共通化し、9月3日の `7899423` / `76f1e91` は原本スナップショットから履歴を回復した。9月18日の `a69146b` はSOC表示の正本を統一した。いずれも予想ジョブ失敗後の保存済み制御計画の取り込みを保証しておらず、レビューのPV直接参照が残っていた。
- 9月3日の `894e9f3` で予想専用ジョブを追加し、9月24日の `9692635` で実績取り込みを追加したが、当日対象・計画取り込み無効のため過去の欠損を回復しなかった。10月6日の起動失敗では、計画の最終PV 3.5021 kWhが残る一方、グラフのPVは欠損、消費は過去実績の代替推計になった。
- レビューとグラフのPV・消費は同じ日別集計・同じ選択済み時間別予想を使用する。別の計画結果や日別PVから片側だけを上書きしない。
- SQLite検証用読取モデルも予想の実行ID・当時の生成時刻を保存・同期・表示まで保持する。`app/operations/sync.py::TABLE_SPECS` と `app/dashboard/sqlite_repository.py::load_sqlite_query_snapshot` のlockを保護し、実データのbackend parityで出典の脱落を無視しない。
- 2026-11-03の指定日実績取込みで追加した正時SOCはSQLiteの読取SQLにも同じ観測時刻で付加する。`f52d104`の原本run/issued-at保持は変更しない。744行の実データparity不一致を無視するのではなく、`tests/test_dashboard_actual_display.py`で正時0・半時代用禁止・run保持・読取時のDB不変を回帰し、native parityを再実行する。
- 同照合で残った68行の保存夜間予測は、同じFirestore読取結果からSQLite専用の`dashboard_retained_night_forecasts`へ値とrun/issued-atを保存する。既存primary forecast列を上書きせず、逆同期の`TABLE_SPECS`へ加えない。期間指定readと消去・0保持・原本ID保持を回帰し、parityから除外しない。
- 非制御の予想ジョブは実績・表示更新より前に、直近31日以内の欠損原本だけを保存済み計画から取り込む。有効な原本は保持し、当時の生成時刻・実行IDを維持する。過去日の再予想や後日再計算を当時の原本として保存しない。
- 時間別値の欠損・非有限値をゼロに偽装しない。モデル出力窓外の夜間PVゼロは維持し、24時間の数値検証に失敗した結果で有効な保存値を置き換えない。
- ダッシュボードGETからアーカイブを取得しない。初期bootstrap・履歴遅延読取・事前生成データの高速経路を維持する。実機制御の時刻所有権やDB非依存性は維持する。

変更時は `tests/test_forecast_history_contract.py` と
`tests/test_night_soc_protected_contract.py` を必須とする。コメント削除・契約変更は利用者の明示承認と、上記障害の回帰検証を伴う場合だけ許可する。

上表のコミットは、単なる設計案ではなく、このリポジトリで実際に行われた障害対応または再発防止修正の境界である。新しい設計へ移行する場合も、旧境界を先にテストで置き換え、保護対象の削除理由を同じ変更に記録する。

## 03時の実機確認基準

2026-11-04 利用者承認のローカル時刻契約修正：実績0と保存原本を保持したまま、
CSV SOCを元ラベルの瞬時値とする表示を廃し、電力量区間とSOC時点を分離する。
`MEASUREMENT_TIME_CONTRACT_JA.md`（architecture）とmeasurement_timeの回帰を参照。
制御のAPI測定時刻は移動せず、本番反映は今回の作業に含めない。

時刻境界の自動テストは、締切後に新しいHTTP要求・再試行・retry sleepを開始しないことを確認する。既にKP-NETへ送出済みの非同期要求をクライアントだけで取り消せる保証ではない。本番反映後は、03実行ログとKP-NETのread-backで、06:45以後にSOC realtime要求がないこと、06:50前に開始した最終standbyが候補5でread-backされること、07:00のgreenが実機候補ラベルから選択され、read-backされることを確認する。`SocEconomyMode` を含むその他の設定値は07時処理前の値を保持する。

ダッシュボードの朝SOC目標判定は、07:00の日中green切替後に同時刻の放電が反映される競合を避けるため、切替前の最終30分実績（通常06:30）のみを使う。06:30実績がない場合に07:00以後のSOCで代用してはならない。変更時は、06:30で目標到達後に07:00で低下しても未達警告を出さないことと、06:30で真に未達なら警告することを回帰テストで固定する。

`docs/current/architecture/NIGHT_SOC_SINGLE_OWNER_IMPLEMENTATION_SPEC_JA.md` は退役済みの歴史的設計であり、現行指示として扱わない。現行の23/03/07責務と時刻境界は `app/runtime/night_soc_time_contract.py` のみを根拠とする。退役文書の旧ゲート、手動スロットskip、再適用を現行契約へ戻してはならない。
