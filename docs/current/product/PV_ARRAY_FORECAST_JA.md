# 東・南・西アレイの設定と過去分析用の校正

面別アレイを合算して翌日の発電量を予想する旧経路(Open-Meteo GTIとForecast.Solarの併用)は、2026-10-12の発電モデル切替
(`c9f5312`)で使われなくなり、2026-12-27に利用者承認で削除した。現在の計画作成は次の1本だけである。

- 主経路: `app/energy_plan/ideal_max_adapter.py`。説明は [PV_IDEAL_MAX_LEDGER_JA.md](../ops/PV_IDEAL_MAX_LEDGER_JA.md)
- 能力台帳が使えないとき: `app/energy_plan/clear_ghi_adapter.py`。説明は [新100％PV予測](../architecture/pv_clear_ghi_new100/README.md)

## 面別設定(現在も使用)

設定ファイルは `config/pv_arrays.json`。`app/forecasting/pv_array.py` の `load_pv_array_configs` が読み、上の2経路と設置条件の移行が使う。

Open-Meteo の方位角は次の定義です。

| 方位 | azimuth_deg |
|---|---:|
| 東 | -90 |
| 南 | 0 |
| 西 | 90 |
| 北 | 180 または -180 |

`capacity_kw` は面別のDC容量です。合計値だけでなく東西南の比率が朝・夕方の予測に効きます。

## 実績との校正(過去分析用)

`app/forecasting/pv_array_calibration.py` は、KP CSV の実測発電量と過去日のOpen-Meteo GTIモデル発電量を比べ、全体の係数を推定する。
過去予想の再現(`scripts/generate_historical_forecast_replay.py`)だけが使い、日々の計画には使わない。

```text
PV_i(t) = capacity_i_kw * GTI_i(t) / 1000 * performance_ratio_i * shading_factor_i * temperature_factor_i(t)
calibration_factor = sum(actual_pv_kwh) / sum(modeled_pv_kwh)
```

CSVの発電量は全アレイ合算なので、面別の `performance_ratio` は個別に同定できない。係数は全アレイに同じ倍率で掛ける。
