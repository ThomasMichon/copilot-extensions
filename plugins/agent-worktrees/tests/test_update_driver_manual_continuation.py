"""Real agent-worktrees CLI entrypoint coverage for bounded manual continuation."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import update_driver
from update_driver import _continuation as continuation
from update_driver._directory import create_queue_directory
from agent_worktrees import __main__ as core_cli, config as cfg, project_update_controller, update_driver_cli as boundary


def _args(**values: Any) -> argparse.Namespace:
    fields: dict[str, Any] = dict(
        force=False, no_anchor_sync=False, no_prune_pivots=False,
        recreate_venv=False, skip_modules=None, no_manager=False,
        detach=True, wait=False, supervised_debug=False, request_status=None,
        auth_report=False, json=False, force_runtime=None, auto=False,
    )
    return argparse.Namespace(**{**fields, **values})


def _prepare_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "update-driver"
    create_queue_directory(root)
    monkeypatch.setattr(update_driver, "default_root", lambda: root)
    monkeypatch.setattr(update_driver.core, "default_root", lambda: root)
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver, "participant_environment", lambda: {})
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *a, **kw: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(update_driver, "runtime_command", lambda module, args=(): (
        (str(tmp_path / "python.exe"), "-m", module, *args), {},
    ))
    monkeypatch.setattr(cfg, "active_project", lambda: "example")
    monkeypatch.setattr(cfg, "install_dir", lambda: tmp_path / ".agent-worktrees")
    monkeypatch.setattr(project_update_controller, "probe_for_submission", lambda _args, **_kw: False)
    monkeypatch.setattr(core_cli, "_INVOCATION_CWD", tmp_path)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    return root


def test_agent_worktrees_manual_update_recovers_corrupt_unguarded_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _prepare_cli(monkeypatch, tmp_path)
    (root / "queue.sqlite3").write_bytes(b"corrupt queue bytes")

    assert boundary.cmd_update_request(_args(auto=True)) == 1
    assert not (root / continuation.RETAINED_DIRECTORY).exists()

    assert boundary.cmd_update_request(_args(auto=False)) == 0
    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    assert (retained[0] / "queue.sqlite3").read_bytes() == b"corrupt queue bytes"
    rows = update_driver.status(root=root)
    assert len(rows) == 1 and rows[0].state == "pending" and rows[0].spec.repair is True


def test_agent_worktrees_manual_update_refuses_corrupt_authority_guarded_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _prepare_cli(monkeypatch, tmp_path)
    update_driver.change_authority(
        "project", project="example", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    (root / "queue.sqlite3").write_bytes(b"corrupt guarded queue")

    assert boundary.cmd_update_request(_args(auto=False)) == 1
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
