"""Dual-layout current-selection and legacy marker resolution tests for procutil."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent_dispatch import procutil


def _make_slot(root: Path, version: str, *, nested: bool = True) -> Path:
    sub = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    slot = root / "versions" / version
    py = (slot / ".venv" if nested else slot) / sub
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("", encoding="utf-8")
    return py


def test_resolve_own_and_runtime_python_prefer_current_selection_with_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "app"
    v1 = _make_slot(root, "1.0.0-app-aaaa1111bbbb", nested=True)
    v2 = _make_slot(root, "2.0.0-app-cccc2222dddd", nested=True)
    prefix_v1 = v1.parent.parent
    monkeypatch.setattr(sys, "prefix", str(prefix_v1))
    monkeypatch.setattr(procutil, "__file__", str(prefix_v1 / "lib" / "agent_dispatch" / "procutil.py"))
    monkeypatch.setattr("agent_dispatch.runtime_version.install_dir", lambda: tmp_path / "data")

    # 1. Fresh dual-layout selection (current-selection only, no current-version).
    (root / "current-selection").write_text(
        "CURRENT_SLOT=1.0.0-app-aaaa1111bbbb\nROLLBACK_SLOT=\n", encoding="utf-8",
    )
    assert procutil.resolve_runtime_python(root) == v1
    assert procutil.resolve_own_runtime_python() == str(v1)

    # 2. Upgrade with stale legacy current-version: current-selection MUST win!
    (root / "current-version").write_text("1.0.0-app-aaaa1111bbbb\n", encoding="utf-8")
    (root / "current-selection").write_text(
        "CURRENT_SLOT=2.0.0-app-cccc2222dddd\nROLLBACK_SLOT=1.0.0-app-aaaa1111bbbb\n",
        encoding="utf-8",
    )
    assert procutil.resolve_runtime_python(root) == v2
    assert procutil.resolve_own_runtime_python() == str(v2)

    # 3. Legacy fallback when current-selection is absent.
    (root / "current-selection").unlink()
    assert procutil.resolve_runtime_python(root) == v1
    assert procutil.resolve_own_runtime_python() == str(v1)


def test_resolve_runtime_python_prefers_selection_rollback_before_stale_legacy_marker(
    tmp_path: Path,
) -> None:
    """When authoritative current-selection names unavailable slot C and available rollback B,
    while stale legacy current-version still names slot A, resolve_runtime_python MUST pick B."""
    root = tmp_path / "app"
    slot_a = _make_slot(root, "1.0.0-app-aaaa1111bbbb", nested=True)
    slot_b = _make_slot(root, "2.0.0-app-cccc2222dddd", nested=True)
    # Slot C has no interpreter (missing/unavailable).
    (root / "versions" / "3.0.0-app-eeee3333ffff").mkdir(parents=True, exist_ok=True)
    assert slot_a.is_file() and slot_b.is_file()

    (root / "current-selection").write_text(
        "CURRENT_SLOT=3.0.0-app-eeee3333ffff\nROLLBACK_SLOT=2.0.0-app-cccc2222dddd\n",
        encoding="utf-8",
    )
    (root / "current-version").write_text("1.0.0-app-aaaa1111bbbb\n", encoding="utf-8")

    assert procutil.resolve_runtime_python(root) == slot_b

