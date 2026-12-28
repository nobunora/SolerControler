# ダッシュボードのカードの書き方

画面のJSは、カードごとの `static/cards/*.js` と、共有の `static/dashboard*.js` に分かれます。
どのカードも同じ形で宣言し、描き直しは共有の実行部が宣言に従って行います。
描き直しの呼び出しをカードや操作の側に書き並べません。

## カードを足す手順

1. `templates/dashboard.html` に置き場所を足す。
2. `static/cards/` にファイルを足す（下の例）。
3. `static/dashboard_bundle.json` の `dashboard.js` より前に1行足す。

サーバーは起動時にこの一覧の順でつなぎ、`/static/dashboard.bundle.js` の1本で配信します。
既存カードの表示を変えるときは、そのカードの1ファイルだけを直します。

```js
// カードの説明。
(function (Dashboard) {
  const { formatKwh } = Dashboard.format;

  Dashboard.cards.registerCard({
    name: "today-pv",
    elements: { value: "todayPvValue" },
    redrawOn: ["data", "day"],

    compute(store, { today }) {
      return { text: formatKwh(store.energy.get(today)?.actual_pv_kwh) };
    },

    draw(view, { value }) {
      Dashboard.dom.setText(value, view.text);
    },
  });
})(globalThis.Dashboard ??= {});
```

## 宣言する項目

| 項目 | 内容 |
| --- | --- |
| `name` | 重複しない名前。エラーの記録に出る |
| `elements` | 描画で使う名前と要素のid。`#` で始めるとCSSの指定になる。1つの要素を書くカードは1枚だけ |
| `chart` | `{ id, config }`。グラフを1度だけ作り、`parts.chart` で渡す。`redrawOn` に `resize` が要る |
| `redrawOn` | 描き直すきっかけ。一覧は `static/dashboard_cards.js` の `TRIGGERS` |
| `actions` | 入力を受けるカードだけ。`"要素の名前:イベント": (app, 入力要素) => app.操作()`。操作は `static/dashboard.js` の `commands` にある |
| `compute(store, context)` | 表示内容を作って返す。計算だけを行い、引数以外のデータ・画面・通信に触れず、引数を書き換えない。`null` を返すと前の表示を残す |
| `draw(view, parts)` | `view` を画面へ書く。共有データは読まない |

`context` は `today`、`period`（選択中の期間）、`limits`（表示できる範囲）、`range`、`weekly`、`buckets`（横軸の目盛りごとの日付）です。

同じ形のカードが2枚以上あるときは、宣言を返す関数を1つ作って複数回登録します（`cards/forecast_actual.js`、`cards/period_totals.js`）。

## 共有ファイルの分担

| ファイル | 責任 |
| --- | --- |
| `dashboard.js` | 組み立て。期間・表示日の操作と、描き直しのきっかけ |
| `dashboard_cards.js` | カードの登録、要素とグラフの用意、描き直し |
| `dashboard_loader.js` / `dashboard_api.js` | 読込と共有データへの反映 / 通信 |
| `dashboard_store.js` | 共有データの入れ物と読み方 |
| `dashboard_period.js` / `dashboard_dates.js` | 表示期間と期間ごとの集計 / 日付の計算 |
| `dashboard_charts.js` | 縦軸の範囲、共通の見た目、`drawChart` |
| `dashboard_format.js` / `dashboard_dom.js` | 数値と文字 / 要素への書き込み、集計カード、表 |
| `dashboard_calculations.js` / `dashboard_pv_model.js` | SOCの推定 / 発電予測モデルの検証と説明文 |
| `dashboard_actual_import.js` | 実績取込みの送信と結果確認。表示は `cards/actual_import.js` |

## 守られていることの確認

`node tests/test_dashboard_card_format.js` が次を止めます。通常ゲートでは `test_dashboard_modules.js` から実行します。

- 一覧に入っていないJS、共通の囲みがないJS、存在しない共有部品の名前
- `compute` での画面・通信の使用と引数の書き換え、カードからの共有データの直接参照
- 読んだ値に合う `redrawOn` の宣言漏れ、2枚のカードによる同じ要素への書き込み

表示そのものは `tests/test_dashboard_render_characterization.js` が固定値と照合します。

1枚のカードで例外が起きても、ほかのカードは表示されます。原因はブラウザのコンソールに「カード 名前 を表示できません」と出ます。
行番号は1本につないだ後のものなので、その行より上にある直近の `/* ===== static/... ===== */` が元のファイルです。

`cards/hourly_forecast.js` には保護対象が2か所あります。変更前に
[保護対象の一覧](../agent/PROTECTED_HISTORICAL_FAILURE_REGIONS_JA.md)を読みます。
