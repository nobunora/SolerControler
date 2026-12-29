# 実績取り込みの成功位置からの差分照合

## 目的と固定する境界

前回成功後の追加・訂正・削除だけをFirestoreから受信し、既存の全範囲revisionと同じ結果を算出する。
30分更新で全履歴を再取得しない。課金の規則と現在の照合の順序は「課金される読取りを減らす照合」を正とする。
観測日を24時間に切る方式ではなく、古い観測日の変更も対象とする。
PV予測、SOC、料金計算、CSVの値・観測時刻、採用計画、公開する値と出典は変更しない。

現経路は、ブラウザ → POST API → 専用Job → CSV取得 → 指定日保存 → 表示生成 → GCS公開 → 受領票GET。
この経路とHTTP回数は維持する。初期bootstrap、明示履歴、静的資源のcache/ETagも変更しない。

```text
① 前回成功時のGCS checkpoint（metadata・read_time・再開token）
   ↓ 世代固定取得・checksum・DB identity・schema・件数を検査
② Firestore Listenを再開 → 追加/訂正/削除/結果集合からの除外を適用
   ↓ 全12 targetのCURRENTと全体read_timeがそろって初めて確定
③ 固定時点のmetadata query adapter → 既存のrevision計算と同じscope/digest
   ↓ 保存前 / 保存後 / 公開前後で②へ戻り、新しい整合点を取得
④ CSV保存・表示公開・受領票とactive状態の成功確定
   ↓ 成功・partialだけ（failed/busy/保存結果不明では進めない）
⑤ checkpointをGCS世代CASで1回保存 → 次回の①
```

## 責任

| 所有者 | 責任 |
| --- | --- |
| `revision_changes` | 初回の固定read_time全取得、native変更stream、CURRENT/RESET/存在件数/削除、有限retry・期限・取消 |
| `revision_manifest` | 単一時点の読取り専用metadata query。DB fallback・業務値・書込みを持たない |
| `incremental_revisions` | checkpoint取得/検査、差分状態、段階の共有、既存revisionへの接続、成功後CAS保存、観測ログ |
| `snapshots` | 従来のscope・除外日・native update_time・digest・上限・公開順序検査 |
| `actual_import` | 既存の受付・保存・公開・受領票の状態遷移と、成功確定後だけのcheckpoint保存 |

全書込み経路へ独自journalを挿入せず、DBのnative変更通知を使う。
アプリ外の書込みや過去日の削除も、同じqueryの再開位置から取得する。
常駐watcherは設けず、Jobの検査時だけstreamを開き、確定・失敗・期限のいずれでも取消する。
Listenはselect非対応のため、受信後に日付・時刻・名前・analog参照とnative update_timeだけを保持する。
12 targetのうちsettingsは従来必要な最新40件の集合を追跡し、集合への補充・除外も反映する。
実SDKではこのlimit付きtargetが再開時にRESETされるため、上限40件の設定確認を固定補助読取りとして
`bounded_reset_targets`/`settings_document_reads`へ別計上する。履歴targetのRESETとは区別し、
通常モードで全履歴の再取得が発生していないことを検査する。

## 課金される読取りを減らす照合(2026-12-28)

切断から30分を超えてListenを再開すると、差分しか届かなくても対象全件の読取りとして課金される
([公式の課金規則](https://firebase.google.com/docs/firestore/pricing))。30分以上の間隔で動く取込みでは、
ログが `document_reads: 40` でも約22,000件が課金されていた。そのため、1回目の照合は次の順で行う。

| 確認 | 間隔 | 見つける変化 | 課金の目安 |
| --- | --- | --- | --- |
| `updated_at` / `ingested_at` などの書込み時刻が、前回の照合の2時間前以降の文書 | 毎回 | アプリの書込み(日付を問わない) | 変わった件数。最低は集まりごとに1件 |
| コレクション全体の `count()` | 毎回。同じ処理の中では60秒ごと | 追加・削除(日付を問わない) | 約30件 |
| 修復ツールが残す依頼 `dashboard_revision_requests/full_check` | 毎回。前回の照合からの時間は問わない | 古い時刻のまま書き戻す修復 | 2件 |
| 最近4日以降の範囲の読み直しと、設定の最新40件 | 6時間ごと | 時刻も依頼も残さない最近の書換え | 約700件 |
| 全件照合 | 30日ごと | 時刻も依頼も残さない古い日付の書換え | 約22,000件 |

同じ処理の2回目以降は、最近の範囲と書込み時刻の範囲だけをListenで監視する。前回から25分以内なら、
従来どおり全12対象のListenを再開する(課金は差分だけ)。

- どれかが合わない、または範囲の照合が失敗したときは、同じ処理の中で全件照合へ切り替える。取込みは失敗させない。
- 公開済みの版と照合結果が食い違ったときも、範囲の照合だけが根拠なら全件を照合してから判断する。
- 30日の期限は照合結果(checkpoint)の `full_read_time` で決まる。範囲だけの照合では更新しない。
- 間隔は2026-12-28に利用者の承認で72時間から30日へ延ばした。日々の更新は古い行を読み直さないが、通常の変化は上の毎回の確認で見つかる。
- 古い日付の行をFirestoreの画面で直接直したときは、`dashboard_revision_requests/full_check` の `requested_at` を現在時刻へ書き換える
  (文書がなければ作る)。値が変われば、次の取込みが全件を照合して反映する。行の `updated_at` / `ingested_at` を現在時刻へ直してもよい。
- 期限の値は `app/dashboard/revision_window.py` の定数。複合索引は使わない。

ログは `estimated_billed_reads`(この照合で課金される見積もり)と `estimated_billed_reads_total`(処理の累計)を出す。
`document_reads` は受信件数で、課金件数ではない。全件照合の理由は `dashboard_revision_full_verification` に出る。

### 照合済みの内容の使い回し

checkpointは各文書の内容も、照合で得た `update_time` と対にして保存する(1件が大きい夜間計画は版だけ)。
次の読取りは、照合を今の時点まで進めてからこの内容を使う(`open_verified_reads` / `verified_reads`)。

| 読取り | checkpointを進められないとき |
| --- | --- |
| 実績取込みの料金計算と表示用データ | 全件照合へ切り替える |
| 予測ジョブの公開(前後4回の照合と31日分) | 全件照合へ切り替える |
| 予測の学習履歴(監視実績、予測の補正、PV補正) | 従来の期間を直接読む |
| Driveバックアップ | 全件照合し、その結果を次の取込みへ渡す |
| リリース前の検証用SQLiteの作成 | 全件照合する。本番のcheckpointには保存しない |

対応していない形の問い合わせと、JSONで元に戻せない値を含むコレクションは、直接Firestoreを読む。
検証の比較相手(`validate_dashboard_backend_parity.py` のFirestore側)は直接読むままなので、この仕組みの誤りも検出できる。

過去の元データを手作業や新しいスクリプトで書き換えるときは、`rewriting_old_sources` で囲む。
コンソールで直接直した場合は、`dashboard_revision_requests/full_check` を作成・更新すると次の取込みが全件を照合する。

## 移行・失敗・競合

- 修復の依頼を実績取込みが受け、公開済みの初期表示と元データが合わなかったときは、`capture_date_refresh`が
  採用中の計画のまま`write_dashboard_snapshots`を1回だけ呼び、初期表示を作り直してから基準を取り直す（2026-12-29）。
  履歴も違えば続けて作り直す。ログは`dashboard_bootstrap_rebuild_required`。作り直した後も合わなければ従来どおり止める。
  依頼がない食い違いは、直近の未公開の変更を隠さないよう、作り直さずに止める。
  依頼を読めないとき（`dashboard_revision_full_check_unavailable`）は普段の照合を続け、次の実行で確認する。
- 履歴の境界日（約30日前）より古いsourceが変わった場合は、`capture_date_refresh`が保存前に
  `write_dashboard_history_snapshot`を1回だけ呼び、履歴を作り直してから基準を取り直す（2026-12-26）。
  対象は最大45日前まで遡る天気の自動補充や過去の料金の再計算で、通常の取り込みでは発生しない。
  上限は150秒で、`dashboard_history_rebuild_required`に変わったsource名を記録する。
  実測は約250日分で読取り・生成が約35秒、最大メモリ237MB（ジョブの上限は600秒・512MB）。
- 初回またはchecksum/schema/identity不一致では、固定時点の全取得から一度再構築する。通常の差分モードと区別して記録する。
- RESETは当該集合を空にしてからnative初期状態を再受信する。存在件数不一致・再開拒否は完全な再構築を要求する。
- 再開時の削除は個別通知ではなく、存在確認のBloom filterで通知される場合もある。全キャッシュ名を検査し、確実に集合外と判明した文書だけを除く。除外後の件数がserver件数に一致した場合だけ採用する。filter欠落・偽陽性・不正値で一致しない場合は従来どおり再構築する。
- 部分streamは破棄する。全targetのCURRENTだけでなく、target_ids空の整合read_timeまで待つ。
- 途中で失敗したJobはGCSの成功位置を進めない。実績保存済みの公開再開は従来のcheckpoint/receiptで扱う。
- cache/stream障害時は理由をログに残し、既存の期限付き全照合へ戻す。不完全なmetadataを正常扱いしない。
- 成功位置の保存は元のGCS世代へCASし、応答不明を再送しない。保存障害で既に成功した実績保存・公開を失敗へ戻さない。
- 公開前後およびGCS CASの各試行は新しいnative整合点を取得する。以前の段階を流用しない。
- 欠測日レビューのmetadataも差分状態を使用する。CSV値の同日比較と月内料金再計算の業務読取りは別に保持する。

## 機械的な受入条件

1. 同じnative時点の全取得と差分結果で、bootstrap/history/指定日除外の全epoch成分が一致する。
2. 前回位置から24時間の再開、古い日付の追加・訂正・削除、最後の文書削除、同時更新、settingsの集合交代を検出する。
3. 部分stream、CURRENT不足、RESET、存在件数不一致、通信断、期限切れで誤った成功位置を保存しない。
4. failed/busy/actuals_saved不明/受領票書込み失敗では保存0回、成功確定後は世代CASを1回だけ実行する。
5. 再起動後の通常差分モードで全履歴queryを発行しない。初期化・再構築・fallbackと通常モードを分けて計測する。
6. 初期HTTP件数・遅延履歴・原本SHA/出典/対象外日付・SOCを保持する。

文書readイベント、Listen target数、削除・除外数、初期全取得、圧縮checkpoint bytesを別々に記録する。
通知文書数を課金件数と同一視せず、空queryの最低読取りや課金exportは別に扱う。
99%という以前の見積もりを合格値へ自動変換せず、初回と再開後の本番実測を報告する。

仕様: [Firestore native protocol](https://cloud.google.com/firestore/docs/reference/rpc/google.firestore.v1)
および[listenerの課金](https://firebase.google.com/docs/firestore/pricing#listening_to_query_results)。
