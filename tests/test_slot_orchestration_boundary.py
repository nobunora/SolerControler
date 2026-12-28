from __future__ import annotations

import ast
from pathlib import Path


def test_scheduled_slots_do_not_depend_on_firestore() -> None:
    slots = Path("app/runtime/slot_orchestration.py").read_text(encoding="utf-8")
    tree = ast.parse(slots)
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "Firestore" not in names
