# TEPCO明細との毎月の比較

SolerControlerが画面に出す昼夜の買電量と電力量料金が、同じ請求期間のTEPCO明細とどれだけずれているかを調べます。

## 実行する時期と方法

毎月、締め日（14日）の後に確定した明細がスプレッドシートへ入ったら、次を1回実行します。20秒ほどで終わります。

```powershell
pwsh -NoProfile -File scripts/run_tepco_bill_comparison_from_env.ps1
```

結果は画面に表示し、`artifacts/tepco_bill_comparison/tepco-bill-comparison-<最新の請求月>.md`（と`.json`）に保存します。
明細がまだない月は、その旨を表示します。シートと保存DBは読み取るだけで、書き換えません。

## 比べ方

- 明細：スプレッドシートの`TEPCO_月次`にある昼間・夜間の使用量と電力量料金。
- SolerControler：締め日の予実レビューに出る累計と電力量料金。画面と同じ関数（`_billing_usage_summary`）で計算します。
- 単価：`TEPCO_月次料金明細`の値。画面と同じく、期間途中で改定があった月も締め日の単価を全期間に使います。
- 基本料金・燃料費調整額・再エネ賦課金は、画面の料金に含まれないため比較に入れません。
- 48件の実績がそろわない日が1日でもある請求期間は、推定で埋めずに対象外とします。

## 結果の読み方

- 「計測した使用量の差」は、KP-NETの計測とTEPCOの電力量計の違いによる金額です。
- 「単価・段階計算の差」は、明細の使用量に画面の計算を当てはめても残る金額です。改定のない月に0から離れたら、料金の計算か単価を調べます。
- 使用量か料金が2%（最小1 kWh・50円）を超えてずれた月は「要確認」です。基準は`-WarnPercent`で変えられます。
- 夜間の倍率が充電計画の補正値から離れ続けるときは、補正値（`TEPCO_NIGHT_GRID_METER_FACTOR`）の見直しを検討します。

## 必要なもの

`.env`の`FIRESTORE_PROJECT_ID`と`SHEETS_SPREADSHEET_ID`、Google Cloudへのログイン、
およびGit管理外の読み取り用の鍵（`artifacts/private/`）を使います。
