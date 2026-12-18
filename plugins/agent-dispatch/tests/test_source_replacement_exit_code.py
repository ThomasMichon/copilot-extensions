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
        ({"ok": False, "rolled_back": True, "successor_exit_confirmed": True, "error": "new daemon unhealthy"}, 78),
        ({"ok": False, "rolled_back": True, "successor_exit_confirmed": False, "error": "termination failed"}, 1),
        ({"ok": False, "rolled_back": True, "error": "missing confirmation"}, 1),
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


@pytest.mark.parametrize(("poll_result", "expected_confirmed"), [(1, True), (None, False)])
def test_run_coordinator_confirms_successor_exit_without_incumbent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    poll_result: int | None, expected_confirmed: bool,
) -> None:
    from types import SimpleNamespace
    import zdd.cutover as zdd_cutover

    root = tmp_path / "dispatch"
    root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)

    class _FakeOrchestrator:
        def __init__(self, *_args: object, spawn_passive: object = None, **_kwargs: object) -> None:
            self._spawn_passive = spawn_passive

        def run(self, **_kwargs: object) -> SimpleNamespace:
            assert callable(self._spawn_passive)
            self._spawn_passive(43210)
            return SimpleNamespace(
                to_dict=lambda: {"ok": False, "rolled_back": True, "error": "unhealthy"},
            )

    monkeypatch.setattr(zdd_cutover, "CutoverOrchestrator", _FakeOrchestrator)
    handle = SimpleNamespace(pid=99999, poll=lambda: poll_result)
    outcome = source_start.run_coordinator(
        dispatch_config.Config(), root, token=None,
        spawn_passive=lambda _port: handle,
        pick_free_port=lambda: 43210,
        timeout=1.0,
    )
    assert outcome["rolled_back"] is True
    assert outcome["successor_exit_confirmed"] is expected_confirmed
