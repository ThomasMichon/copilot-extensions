"""Real worktree-manager CLI entrypoint coverage for bounded manual continuation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import update_driver
from update_driver import _continuation as continuation
from update_driver._directory import create_queue_directory
from worktree_manager import project_update_controller, update_driver_cli as boundary


def _prepare_manager_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "update-driver"
    create_queue_directory(root)
    manager_root = tmp_path / ".worktree-manager"
    manager_root.mkdir(parents=True)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(manager_root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(update_driver, "default_root", lambda: root)
    monkeypatch.setattr(update_driver.core, "default_root", lambda: root)
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver, "participant_environment", lambda: {})
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *a, **kw: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(update_driver, "runtime_command", lambda module, args=(): (
        (str(tmp_path / "python.exe"), "-m", module, *args), {},
    ))
    monkeypatch.setattr(boundary, "_source_key", lambda: "selected:test")
    monkeypatch.setattr(boundary, "request_source_anchor", lambda: str(tmp_path))
    monkeypatch.setattr(project_update_controller, "handoff", lambda *a, **kw: None)
    return root


def test_worktree_manager_manual_update_recovers_corrupt_unguarded_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _prepare_manager_cli(monkeypatch, tmp_path)
    (root / "queue.sqlite3").write_bytes(b"corrupt manager queue bytes")

    assert boundary.cmd_update_request(["--auto", "--detach"]) == 1
    assert not (root / continuation.RETAINED_DIRECTORY).exists()

    assert boundary.cmd_update_request(["--detach"]) == 0
    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    assert (retained[0] / "queue.sqlite3").read_bytes() == b"corrupt manager queue bytes"
    rows = update_driver.status(root=root)
    assert len(rows) == 1 and rows[0].state == "pending" and rows[0].spec.repair is True


def test_worktree_manager_manual_update_refuses_corrupt_authority_guarded_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _prepare_manager_cli(monkeypatch, tmp_path)
    update_driver.change_authority(
        "project", project="example", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    (root / "queue.sqlite3").write_bytes(b"corrupt guarded manager queue")

    assert boundary.cmd_update_request(["--detach"]) == 1
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
