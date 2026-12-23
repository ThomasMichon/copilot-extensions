"""Terminal monitor discovery for a directly installed application footprint."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from worktree_manager import terminal_bridge


@pytest.mark.parametrize(
    "case", ["ready", "missing", "foreign-cell", "invalid-selector", "missing-slot", "indirect-versions"],
)
def test_terminal_monitor_resolves_selected_shared_app_without_migration_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    suite = tmp_path / ".copilot-extensions"
    app = suite / "apps" / "agent-worktrees"
    legacy = tmp_path / ".agent-worktrees"
    manifest = json.dumps({
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    })
    for root in (legacy,) if case == "missing" else (legacy, app):
        slot = root / "versions" / "1.2.3"
        interpreter = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        (slot / ".install-complete.json").write_text("{}", encoding="utf-8")
        (root / "current-version").write_text(slot.name, encoding="utf-8")
        (root / "deploy-manifest.json").write_text(manifest, encoding="utf-8")
    suite.mkdir(exist_ok=True)
    (suite / "install-footprint").write_text(
        "invalid" if case == "invalid-selector" else "new", encoding="utf-8",
    )
    if case == "foreign-cell":
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(suite / "unproven-cell.json"))
    if case == "missing-slot":
        (app / "current-version").write_text("1.2.4", encoding="utf-8")
    if case == "indirect-versions":
        from worktree_manager import _dual_layout_fs

        ordinary_probe = _dual_layout_fs.is_link_or_reparse_point
        monkeypatch.setattr(
            _dual_layout_fs, "is_link_or_reparse_point",
            lambda path: path == app / "versions" or ordinary_probe(path),
        )
    assert terminal_bridge._default_runtime_home() == (app if case == "ready" else None)
