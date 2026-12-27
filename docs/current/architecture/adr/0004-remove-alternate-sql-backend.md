# ADR 0004: PostgreSQL保存先を廃止する

状態: 承認（2026-12-27、利用者承認）。[ADR 0001](0001-multi-backend-storage.md) を置き換える。

## 決定

PostgreSQL保存先を廃止し、SQLite（ローカル検証・再現）とFirestore（本番）の2つを維持する。

## 背景

本番はFirestoreを使い、本番のコンテナイメージにはPostgreSQLのドライバーがない。
代替経路のために、取込み・画面・出力・予測スナップショットの実装とテストを別に保守していた。

## 結果

- `DATA_BACKEND=postgres` は、保存先を選ぶ各入口で明確なエラーにする。SQLiteへ黙って切り替えない。
- 未知の値の扱いは変えない。
- SQLiteとFirestoreの経路、共通のドメイン処理、表示用スナップショットは維持する。

参照: [データとバックエンド](../04-data-and-backends.md)
