# 詳細計画の保存・バックアップ・復元

## 契約

03時の計画生成後、`cloud_job._archive_generated_plan`が独立した子プロセスで詳細JSONを保存する。最大20秒、06:45まで60秒未満なら開始しない。生成成功・アーカイブ成功・実機設定成功は別の事実として記録する。保存失敗時は`plan-archive`ログにfailedを出し制御を継続する。失敗したJSONはコンテナ終了で失われ得るため、failed/skipped_time_budgetを監視対象にする。

23/07の操作、03の時刻境界、古い計画の再利用禁止を維持する。lease、07 gate、03末尾のDrive/Sheets処理は復活させない。2026-10-03に承認された保存復旧として保護文書に境界を追記した。

## 保存形式

設定済みNIGHT_PLAN_ARCHIVE_GCS_PREFIX（または既存の日次prefix）配下の`decisions/<date>/<sha256>.json.gz`に、JSON原本のバイト列を保存する。作成時に世代一致条件0を付けて上書きを禁止し、同一内容の再試行は読戻し一致を確認して再利用する。

Firestoreの`night_plan_decisions/<date>--<sha256>`が各版の索引。初回だけ作成し、同じ原本の再送で生成元・初回時刻を上書きしない。`night_charge_plans/<date>`と`latest`は既存読取との互換参照として同じ詳細オブジェクトを指す。日付・生成時刻を比較するtransactionで更新し、古い再送や同時更新による巻戻りを防ぐ。生成時刻が同じ別内容は順序を確定できないため、互換参照は既存のものを保持する。GCSに保存された原本と、03-plan-provenanceログのplan_sha256を対応づける。

索引には生成時刻、原本SHA、コードのPLAN_SOURCE_REVISION、PLAN_IMAGE_DIGEST、費用モデルのハッシュを保持する。SkipBuildまたは作業差分がある場合は生成元コミットを不明とし、解決済みのimmutable image digestを残す。再利用したJSONでは現在のコード版・イメージを生成元とせず、記録処理の版として区別する。`record_status=generated`であり、実機が適用したことを示す状態ではない。03-plan-provenanceと実機read-backによる採用確認を別途行う。

GCS保存後にFirestoreが失敗しても原本は残る。索引の自動修復は今回含めていない。孤立オブジェクトは原本を回収して同一JSONの保存処理を再実行すれば索引を再作成できるが、日付/latestも更新するため、本番への再投入は日付・影響を確認して実施する。

## 独立Driveバックアップ

デプロイ処理はDriveBackupFolderIdが解決でき、DisableDriveBackupが指定されていなければ、独立Cloud Runジョブとスケジュールを作成・再開する。既定スケジュールは既存パラメータの01:10 JSTを維持するため、当日03時の計画がDriveへ入るのは通常翌日のバックアップとなる。03時の制御完了を待たせない。

同期用TABLE_SPECSは変更しない。バックアップだけにnight_charge_plans、night_plan_decisions、forecast_plans、forecast_hourly_snapshotsと、下の「バックアップ範囲」の追加分を加える。詳細計画はGCS URIだけでなく、ハッシュを照合した原本JSON文字列をplan_jsonとして同梱する。参照切れや破損はバックアップ失敗とし、完全成功として扱わない。

Driveへ書いたデータファイルを再取得しSHA一致を確認してからmanifestを公開する。既存の累積アーカイブに問題がある場合の扱いは、下の「累積ファイルの自動復旧」に従う。容量制約時の累積形式は従来どおり最大14世代。更新前の累積内容をローカルにも退避するが、使い捨てCloud Run内の退避だけで永久保全を保証しない。長期の原本はGCSのimmutable objectに残る。GCSも同時に失われる場合の保持期間は別の運用設計課題。

### 累積ファイルの自動復旧

容量制約時は、Driveに置いた固定名のファイルを上書きする。累積ファイルとmanifestは別々に更新するので、間で終了すると両者のSHAが合わなくなる。以前はこの状態になると毎晩失敗し続ける作りだったため、2026-12-27に次の規則へ変えた。どの状態で終わっても、次の実行が続きから動く。

| 状態 | 動作 | 終了 |
| --- | --- | --- |
| SHAが合わないが、累積ファイルは終端まで正しい | そのまま引き継ぐ。ログ`drive_backup_manifest_mismatch_recovered`(WARNING)に大きさと世代数を残す | 成功 |
| 累積ファイルが壊れている、または形式が不明 | Drive上の今の版を固定(`keepForever`)し、今回の1世代だけで作り直す。ログ`drive_backup_archive_corrupt`(ERROR) | 成功 |
| 手元へ受信した内容が、Driveの検査値(MD5)と違う | Drive上の破損とは扱わず、何も書かない | 失敗。次回やり直す |
| 書き込んだ内容が、読み戻しと一致しない | 検証済みの更新前の累積ファイルへ戻し、manifestは変えない | 失敗。次回やり直す |

- 壊れたファイルを別名で残さないのは、この経路が、新しいファイルの作成を容量で断られた後にだけ動くためである。代わりに同じファイルの版の履歴へ残す。版の固定は、1ファイルあたり200個まで。
- 版を固定できない場合(ログの`preservation`が`drive_default_30_days`)も作り直しは続ける。上書き前の版は、Driveが30日間残す。
- 壊れた累積ファイルから、読める世代だけを自動で拾うことはしない。必要なら、壊れた版か、その1つ前の版をDriveの「版を管理」から取り出し、下の「ローカル復元」を使う。

## バックアップ範囲

規則は「ほかのデータから再現できるなら対象外、再現できないなら対象にする」。サイズは2026-12-26の完全バックアップから測った1世代分のJSON（かっこ内はgzip後）。コレクションやGCSの保存先を増やすときは、この表へ判断を追記する。

### Firestore

| コレクション | 1世代の大きさ | 判断 | 理由 |
| --- | --- | --- | --- |
| `monitoring_samples`、`sunshine_daily`、`settings_events`、`cost_daily`、`battery_daily_metrics`、`dashboard_daily_metrics`、`model_parameters`、`pipeline_runs`、`forecast_hourly`（`TABLE_SPECS`） | 計9.2MB | 対象（従来から） | 実績と当時の予測 |
| `night_charge_plans`、`night_plan_decisions` | 計48.6MB（計画原本の同梱を含む） | 対象（従来から） | 計画原本。GCSだけに頼らない |
| `forecast_plans`、`forecast_hourly_snapshots` | 計6.3MB | 対象（従来から） | 発行時点の予測 |
| `control_plan_versions` | 18.6MB → 83KB（15KB） | **追加**（重複分を除く） | 本文の大半は`night_plan_decisions`の原本と同じ。充電速度・作成元の版だけが、ここにしかない |
| `control_plan_current` | 12.9MB → 9KB（4KB） | **追加**（版の番号だけ） | 中身は上の版のどれかと同一。どの版を採用したかだけを残す |
| `forecast_hourly_reconstructed`、`forecast_reconstructions` | 129KB（9KB） | **追加** | 2026-09に手動で再構成した予測。元の計画JSONがFirestoreにもGCSにも残っていない |
| `night_soc_execution` | 7KB（2KB） | **追加** | 2026-08の充電実行記録。書込み側は廃止済みだが、`kpnet_soc_gap_report.py`が過去日の照合に読む |
| `electricity_tariff` | 1KB未満 | 対象外（再現できる） | 利用者の料金シートから、各ジョブの`activate_electricity_tariff`が作り直す。シート自体はこのバックアップに含まれない |
| `dashboard_actual_import_runs` | 28.1MB（21.7MB） | 対象外（復旧に不要） | 取込みの実行記録と、直近の失敗をやり直すための途中データ。実績は`monitoring_samples`にある。空でも次の取込みは動く。圧縮が効かず、14世代で約300MB増える |
| `weather_forecast_cache` | 0.7MB（0.1MB） | 対象外（復旧に不要） | 読むのは当日と前日の予報だけで、次の予測ジョブが取り直す。過去の予報は計画原本に入っている |
| `control_live_probes` | 0.5MB | 対象外（復旧に不要） | 2026-10-03の動作確認の記録。読む処理がない |
| `soc_decision_feedback` | 1.3MB | 対象外 | 機能を廃止するため |

`control_plan_versions`は、原本SHAと残りの項目から元の本文を組み立て、文書ID（本文のSHA-256）と一致すると確かめた文書だけを小さくする。確かめられない文書は全文を保存する。

### GCS

| 保存先（計画の保存先prefixの下） | 大きさ | 判断 | 理由 |
| --- | --- | --- | --- |
| `decisions/`、`<年>/<月>/` | 計3.5MB | 対象（従来から） | 計画原本。`plan_json`として同梱済み。`2026-07-12`だけは、どの記録からも参照されず、記録済みのSHAとも違う別内容なので含めない |
| `pv_ideal_max/<現行の設備>/`の現在の台帳 | 0.92MB（0.7MB） | **追加** | 予測に使う発電上限。実際の発行時刻付きの予測値と実績の到着時刻は、実績だけからは戻せない |
| 同、過去のsnapshotと旧設備の台帳 | 89個で45.7MB | 対象外（復旧に不要） | 現在の台帳が過去分を含む。旧設備の台帳は更新も参照もされていない |
| `clear_ghi/` | 0.3MB | 対象外（再現できる） | 台帳が使えないときの予備の校正値。空なら`load_calibration_for_context`が、実績と衛星日射の過去データから作り直す（数値と学習時刻は完全には一致しない） |
| `dashboard_snapshots/` | 0.2MB | 対象外（再現できる） | 画面用の集計。Firestoreから`write_dashboard_snapshots`と`repair_dashboard_views.py`で作り直す。`revision-checkpoint`は自動で作り直される |
| `live-probes/` | 0.1MB | 対象外（復旧に不要） | 2026-10-03の動作確認 |
| Cloud Buildのログとソースのbucket | 約8MB | 対象外 | ソースはGitにある。ログは復旧に使わない |

追加による1世代の増分は、展開後1.2MB、gzip後0.7MB。14世代で約10MB。

台帳だけが読めないときは、警告`drive_backup_ledger_unavailable`を出し、snapshotの`pv_ideal_max_ledger.status`を`unavailable`として、ほかのバックアップを続ける。

## ローカル復元

定時・手動Driveバックアップのメモリは1Giに固定する（2026-12-28に2Giから変更）。1世代ずつ読む方式に変えた後のCloud Runの実測は、`/tmp`を含めて2Giの約24%（約490MiB）だった。下の計測から、14世代すべてが最新世代と同じ大きさになっても、`/tmp`の増加分（約190MB）を足して約680MiBと見込む。1世代が今の約1.5倍を超えて大きくなったら、2Giへ戻すか検討する。メモリ不足で止まった場合はジョブの失敗としてメールで届き、前回までのバックアップは残る。定時Jobへの反映は一覧（`scripts/separated_job_manifest.json`）と`apply_job_manifest_from_env.ps1`で行う。

2026-12-20以降は累積ファイルが14世代・展開後367MBに達し、全体を展開する旧処理が2Giを超えてOOM終了した。このため累積ファイルは展開せず、ファイルへダウンロードしてSHAを照合し、世代を1件ずつ検証してから、引き継ぐ世代を元の文字列のまま新しいgzipへ書き写す（`app/backup/data_archive.py`）。形式・ファイル名・世代数は変わらず、旧処理が書いたファイルも読める。更新前の累積ファイルは再圧縮せず、Driveと同じバイト列で`data_previous-*`へ残す。

同じ実データと偽Driveによる処理全体の最大使用メモリ（Windows、ワーキングセット）は、旧処理が2,368MiB、新処理が692MiB、下の「バックアップ範囲」の追加後が699MiB。Cloud Runでは`/tmp`のファイル（同条件で約105MB、読戻し照合中は約160MB）もメモリに数える。14世代すべてが最新世代と同じ大きさ（展開後61MB）になった場合でも707MiBで、`/tmp`は読戻し照合中に約350MBになる。使用量は世代数では増えず、1世代の大きさに比例する。

旧`night_charge_plans`には原本・参照先とも失われた要約がある。この要約はSHA等を保持し、`detail_backup_status=unavailable_legacy`、スナップショットの`plan_details_unavailable`件数を明示してバックアップを継続する。新しいdecision_id付き記録・参照先の読取失敗・ハッシュ不一致はこの例外に含めない。ローカル原本復元は明示された旧要約を除いて続行し、復元可能な原本が0件なら失敗する。

ダウンロード済みバックアップに対して、次を実行する。クラウドへの書込みは行わない。

```powershell
python scripts/restore_plan_snapshot.py <downloaded-data.json.gz> <isolated-output-directory>
```

単体collections形式とgenerations[].snapshot形式の双方を読む。全計画のハッシュと全出力先の既存内容を事前検証してから、日付・SHA由来のファイルへ保存する。既知の競合が後続ファイルにあっても先頭ファイルだけを書き込まない。同じ名前の異なる内容は上書きしない。古いバックアップが詳細JSONを含まない場合や形式不正の場合は復元可能と偽らず失敗する。書込み中のディスク障害まで含めた複数ファイルの原子性は保証しない。

計画原本に加え、次を同じ出力先へ書く。複数世代に同じ文書があれば新しい世代を使う。追加前のバックアップには含まれないので、計画原本だけを書く。

- `firestore/<コレクション名>.json`: 上の表の追加分。`_doc_id`が文書ID、それ以外がFirestoreの項目。`control_plan_*`は元の本文（`payload`）へ戻し、文書IDと照合してから書く。
- `pv_ideal_max/<設備>/ledger.sqlite3`: 発電上限の台帳。出力先を`run_pv_ideal_max_from_env.ps1 -Mode ValidateSeed -StateDirectory`へ渡して検証できる。本番へ戻す`-Mode InitializeCloud`は承認が必要で、初期化時刻は復元時の時刻になる。元の時刻はバックアップの`pv_ideal_max_ledger.pointer`に残る。

クラウドへの書戻しは自動化していない。

## 検証と本番確認

tests/test_plan_snapshot_recovery.pyは同日複数版・再送・破損・完全バックアップ・オフライン復元・保存失敗・時間不足を検証する。tests/test_drive_backup.pyはDrive読戻し破損時にmanifestを公開しないことと、累積ファイルの自動復旧を検証する。tests/test_drive_backup_streaming.pyは累積ファイルの旧処理との同一性・破損検出・メモリを、tests/test_backup_recovery_sources.pyは追加分の保存と復元を検証する。既存のnight_soc_protected_contractとデプロイテストも必須。

ローカルのテストは実サービスのIAM、容量、速度、定時起動を証明しない。デプロイは既存のPRODUCTION_DEPLOYMENT_RUNBOOK_JA.mdとラッパーを用い、実際の03時の原本SHAとGCS/Firestore/Drive読戻し、23/07の実機read-backを確認する。確認前は本番復旧完了と報告しない。
