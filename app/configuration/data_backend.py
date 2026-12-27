"""廃止した保存先を、DATA_BACKENDを選ぶ全ての入口で拒否する。"""


def reject_removed_backend(backend: str) -> None:
    """SQLiteへ黙って切り替わり、空や古いデータを使わないように停止する。"""
    if backend.strip().lower() == "postgres":
        raise RuntimeError(
            "DATA_BACKEND=postgres is no longer supported: the PostgreSQL backend was removed. "
            "Use DATA_BACKEND=firestore or sqlite."
        )
