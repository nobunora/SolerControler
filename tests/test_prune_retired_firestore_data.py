"""使われなくなったデータの削除が、対象と順序を守ることを確かめる。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts import prune_retired_firestore_data as prune


def _snapshot(name: str, row: dict) -> SimpleNamespace:
    return SimpleNamespace(id=name, reference=name, update_time=f"time-{name}", to_dict=lambda: dict(row))


RUNS = {
    "done": {"status": "succeeded", "publication_resume": {"x": 1}},
    "no-copy": {"status": "succeeded"},
    "resumable": {"status": "failed", "stage": "display_publication", "actuals_saved": True, "publication_resume": {"x": 2}},
    "running": {"status": "running", "publication_resume": {"x": 3}},
    "failed-early": {"status": "failed", "stage": "actual_download", "actuals_saved": False, "publication_resume": {"x": 4}},
}


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def collection(self, name: str) -> SimpleNamespace:
        rows = {"soc_decision_feedback": {"old": {"points": [1]}}, "dashboard_actual_import_runs": RUNS}[name]
        return SimpleNamespace(stream=lambda **_: [_snapshot(key, row) for key, row in rows.items()])

    def write_option(self, *, last_update_time: str) -> str:
        return last_update_time

    def batch(self) -> SimpleNamespace:
        return SimpleNamespace(delete=lambda ref, option: self.calls.append(("delete", ref, option)),
                               update=lambda ref, value, option: self.calls.append(("update", ref, value, option)),
                               commit=lambda **_: self.calls.append(("commit",)))


def test_only_retired_documents_and_unusable_checkpoints_are_removed(tmp_path) -> None:
    client = _Client()
    feedback, runs = prune.collect(client)
    assert [item.id for item in feedback] == ["old"]
    assert [item.id for item in runs] == ["done", "failed-early"]
    path = prune.save_copy(tmp_path, feedback, runs)
    assert path.exists() and client.calls == []
    prune.prune(client, feedback, runs, "DELETE")
    assert client.calls == [
        ("delete", "old", "time-old"),
        ("update", "done", {"publication_resume": "DELETE"}, "time-done"),
        ("update", "failed-early", {"publication_resume": "DELETE"}, "time-failed-early"),
        ("commit",),
    ]


def test_nothing_is_removed_when_the_saved_copy_does_not_match(tmp_path, monkeypatch) -> None:
    feedback, runs = prune.collect(_Client())
    monkeypatch.setattr(prune.gzip, "decompress", lambda _: b'{"soc_decision_feedback": {}, "dashboard_actual_import_runs.publication_resume": {}}')
    with pytest.raises(ValueError, match="nothing was deleted"):
        prune.save_copy(tmp_path, feedback, runs)


@pytest.mark.parametrize("extra, expected", [([], []), (["--include-checkpoints"], ["done", "failed-early"])])
def test_checkpoints_are_removed_only_when_named(extra, expected, tmp_path, monkeypatch) -> None:
    from app.operations import firestore as operations

    monkeypatch.setattr(operations, "open_firestore", _Client)
    monkeypatch.setattr(prune, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["prune", "--apply", *extra])
    removed: list[list[str]] = []
    monkeypatch.setattr(prune, "prune", lambda _, feedback, runs, __: removed.append([item.id for item in runs]))
    prune.main()
    assert removed == [expected]
