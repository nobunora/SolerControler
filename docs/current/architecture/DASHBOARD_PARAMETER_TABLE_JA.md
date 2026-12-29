# ダッシュボード最下部「計画の決め方と使用中の値」の表示契約

対象は `templates/dashboard.html` の11番目のカードと、`static/cards/variables_table.js` の `variableRows` です。
2026-12-26に、更新されない値・使われていない値・常に空の行を外し、計画が実際に使った値を出す形へ整理しました。

## 表示の規則

1. **計画が実際に使った値だけを出す。** 保存されていても計画・制御・残り容量のグラフのどれも読まない値は出さない。
2. **値が保存されていない行は作らない。** 常に「-」になる行を残さない。値が届いたときだけ行を追加する。
3. **採用された値を出す。** 蓄電池の応答は、計画に保存された `decision_rationale.battery_response`(今回採用・前回の学習値を継続・基準値のいずれか)を出す。`model_parameters` の `soc_per_kwh_*` は基準値であり、採用値が届いていない計画でだけ「基準値」と明記して出す。
4. **画面では再計算しない。** 採否の判定、学習、費用の試算はしない。保存値の書式を整えるだけにする。
5. **蓄電池の劣化に関する係数は残す**(利用者指示、2026-12-26)。2026-12-28の指示で、固定の仮定値から実測値へ改めた。計画に使う蓄電容量、片道の効率、初期容量、実測の残り容量、1サイクルあたりの容量低下率、気温1℃あたりの容量変化率。測り方は [BATTERY_CAPACITY_MEASUREMENT_JA.md](BATTERY_CAPACITY_MEASUREMENT_JA.md)。

行を追加するときは、その値を読む計画側のコードを確認してから追加します。読む場所を示せない値は追加しません。

## データの経路

```text
計画ジョブ(01:30) → 採用した計画の原本 → extract_pv_forecast_diagnostics
  → pv_forecast_diagnostics.plan_decision → bootstrap成果物 → GET /api/dashboard/bootstrap(1回) → 画面
```

- 追加のHTTP要求、データベース読取りはありません。初期表示は従来どおり bootstrap 1回です。
- `plan_decision` は数値・真偽値・短い文字列だけの平らな辞書で、時間別の配列は含めません。上限は2,048バイト(実計画で約1.2KB)。`tests/test_dashboard_plan_decision.py` が上限と型を固定します。
- bootstrap成果物は計画ジョブと取込み経路が書きます。実績取込みは既存の `pv_forecast_diagnostics` をそのまま引き継ぐため、`plan_decision` は**次に計画が公開されたとき**から画面に出ます。届くまでは、既に届いている `latest_schedule` の目標SOC・夜間充電量と、保存済みの基準値で表示します。
- データベース代替経路(成果物が無い場合)は `night_charge_plans/latest` を読みます。この文書には `inputs` が無いため、日中の消費予測と目標SOCの下限は出ません。

## 行と出所

| 分類 | 行 | 出所 |
| --- | --- | --- |
| 夜間充電の計画 | 目標SOC、夜間充電量、翌朝7時のSOC見込み | `result` |
| 夜間充電の計画 | 充電開始時のSOC、充電時間帯、充電速度、到達見込み、系統からの充電上限 | `decision_rationale.night_soc_projection` |
| 夜間充電の計画 | 目標SOCの下限 | `inputs.reserve_soc_percent` |
| 計画日の見込み | 発電予測、日中の買電見込み、売電見込み | `result` |
| 計画日の見込み | 日中の消費予測 | `inputs.daytime_load_forecast_kwh` |
| 計画日の見込み | 見込み費用 | `decision_rationale.cost_breakdown_yen` |
| 料金単価 | 夜間・昼間3段階・売電の単価、当月の昼間買電量 | `daytime_soc_optimization.cost_model` |
| 発電能力・補正 | 係数C、補正の採否 | `pv_forecast_diagnostics.pv_model`(従来どおり) |
| 発電予測 | 発電予測のばらつき想定 | `model_parameters.pv_forecast_error_ratio_std`(設定値) |
| 消費予測 | 気温・時間帯モデル、または負荷比率EWMAと夜間気温補正 | `forecast_correction`。その計画で使った方式だけ |
| 蓄電池の応答 | 充電・放電1kWhあたりのSOC変化、待機中のSOC低下 | `decision_rationale.battery_response` と `battery_calibration` |
| 蓄電池の劣化 | 計画に使う蓄電容量、片道の効率 | `model_parameters` |
| 蓄電池の劣化 | 初期容量、実測の残り容量、容量低下率、容量変化率 | bootstrapの `battery_health` |

## 外した行と理由

| 外した行 | 理由 |
| --- | --- |
| 朝のPV直接利用率、余剰PVの蓄電寄与率、PV自家消費率 | 保存されるだけで、読むコードがない |
| 面別PV予測の実績補正係数、物理PVの係数2つ | 2026-10-12の発電モデル切替以降、更新されず使われていない |
| PV予測倍率の中心値・分散・サンプル数 | 中心値は1.0固定、分散は未使用、サンプル数は常に0 |
| 翌朝までの予測消費 | 書き込むコードがなく、常に空だった(`overnight_load_forecast` は画面へ渡さない) |
| PV誤差(MAE) | 現在の時間別補正は保存しない。保存されている計画でだけ出す |
| 旧い式(2)〜(5)と条件A〜C | 充電開始時刻の逆算は予定ジョブでは使っていない |

外したのは画面の行だけです。`model_parameters` の保存内容と、SOC代替推定が読む値は変えていません。

## 説明欄の時刻

説明欄の 01:30・02:00・06:45・07:00 は `app/runtime/night_soc_time_contract.py` の定数と一致させます。
`tests/test_dashboard_plan_decision.py::test_explanation_times_match_the_time_contract` が、時刻のずれと旧方式の説明の復活を検出します。

## 夜間の充電速度の推定

電池は冷えると約半分の速さ(30分で約1.04kWh、毎時約22%)で充電する。暖かい夜は毎時約40%になる。
計画は`app/energy_plan/night_charge_rate.py`で、前日と当日の平均気温が近い過去90日の夜を重くみて速さを推定する。
学習できる夜が5夜未満、または気温がない場合は、従来の`estimate_forced_charge_rate_percent_per_hour`(30分1.2kWh以上の区間だけを使う)に戻す。計画作成は止めない。
この値は計画の見込み(到達時刻、時間別の充電量、目標SOCの比較)だけに使う。充電の監視へ渡す速さはplannerが従来の方法で別に求めるため、機器の制御は変わらない。
満充電の手前(95%以上)では自然に遅くなるが、この分は見込みに含めていない。
