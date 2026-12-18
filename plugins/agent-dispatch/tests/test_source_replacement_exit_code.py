"""Regression tests for source-replacement cutover exit codes."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from agent_dispatch import config as dispatch_config, source_start
from agent_dispatch.coordinator_cli import _cmd_cutover


@pytest.mark.parametrize(
    ("source_result", "expected_rc"),
    [
        ({"ok": True}, 0),
        ({"ok": False, "rolled_back": True, "error": "new daemon unhealthy"}, 78),
        ({"ok": False, "rolled_back": False, "error": "uncertain"}, 1),
    ],
)
def test_source_replacement_cutover_maps_confirmed_rollback_to_exit_78(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    source_result: dict[str, object], expected_rc: int,
) -> None:
    root = tmp_path / "dispatch"
    root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(root))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(root))
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)
    monkeypatch.setattr(source_start, "run_coordinator", lambda *_a, **_kw: dict(source_result))
    monkeypatch.setattr(dispatch_config, "load_config", lambda: dispatch_config.Config())
    args = argparse.Namespace(
        json=True, force=False, recover=False, health_timeout=1.0, drain_timeout=1.0,
    )
    assert _cmd_cutover(
        args, source_replacement=True,
        source_environment={"AGENT_DISPATCH_INSTALL_DIR": str(root)},
    ) == expected_rc
