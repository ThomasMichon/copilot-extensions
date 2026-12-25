"""Strictly-typed tests for Manager tmux status-bar format initialization and self-heal."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import mux_daemon, mux_daemon_live, mux_discovery, mux_status_publication
from worktree_manager.mux_mapping_registry import MuxMappingRegistry


def _mapping_payload(
    *,
    mux_bin: str = "tmux",
    session_incarnation: str = "$20:1797315701",
    mapping_revision: int = 1,
) -> dict[str, Any]:
    return {
        "project": "project",
        "worktree_id": "one",
        "worktree_path": "workspace",
        "mux_session": "wt-one",
        "mux_bin": mux_bin,
        "session_incarnation": session_incarnation,
        "attached_clients": 1,
        "mapping_revision": mapping_revision,
    }


@pytest.mark.parametrize("mux_bin", ["tmux", "/usr/bin/tmux"])
def test_non_discovered_managed_tmux_session_initializes_bar_formats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mux_bin: str,
) -> None:
    mux_status_publication._FORMATTED_LEGACY_SESSIONS.clear()
    registry = MuxMappingRegistry(tmp_path / "mapping.json")
    registry.register(_mapping_payload(mux_bin=mux_bin))
    entry = registry.get("project", "one")
    assert entry is not None and entry["native_session_incarnation"] is None

    monkeypatch.setattr(mux_daemon, "_mux_session_alive", lambda *_a: True)
    monkeypatch.setattr(
        mux_daemon_live, "publish_live_observation", lambda *_a, **_kw: {"applied": True},
    )
    options: dict[str, str] = {}
    calls: list[list[str]] = []

    def apply(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[1] == "set-option":
            assert "-g" not in argv
            options[argv[4]] = argv[5]
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mux_daemon, "run_mux_child", apply)
    compute = mux_daemon.build_compute(registry)
    status: dict[str, Any] = {
        "project": "project",
        "worktree_id": "one",
        "values": {"@aw_ctx": "CTX", "@aw_seg": "SEG"},
        "rendered_at": "2026-10-22T12:00:00Z",
        "mapping_revision": 1,
        "mux_session": "wt-one",
        "session_incarnation": "$20:1797315701",
    }

    assert compute(mux_daemon.KIND, status)["applied"] is True
    assert options["status"] == "on"
    assert options["status-interval"] == "15"
    assert options["status-left-length"] == "100"
    assert options["status-left"] == "#{@aw_ctx} "
    assert options["status-right-length"] == "150"
    assert options["status-right"] == "#{@aw_seg} %H:%M "
    assert options["window-status-format"] == " "
    assert options["window-status-current-format"] == " "
    assert options["@aw_ctx"] == "CTX"
    assert options["@aw_seg"] == "SEG"

    # Steady-state segment-only tick emits zero extra status-* subprocesses.
    calls.clear()
    seg_only = dict(status, values={"@aw_seg": "SEG2"}, rendered_at="2026-10-22T12:00:05Z")
    assert compute(mux_daemon.KIND, seg_only)["applied"] is True
    assert [argv[4] for argv in calls] == ["@aw_seg"]


def test_manager_only_restart_self_heals_on_first_segment_only_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Surviving status-monitor suppresses @aw_ctx and sends only @aw_seg after Manager restart."""
    mux_status_publication._FORMATTED_LEGACY_SESSIONS.clear()
    registry = MuxMappingRegistry(tmp_path / "mapping.json")
    registry.register(_mapping_payload(mux_bin="tmux"))
    registry.record_applied_render("project", "one", "2026-10-22T12:00:00Z", mapping_revision=1)

    monkeypatch.setattr(mux_daemon, "_mux_session_alive", lambda *_a: True)
    monkeypatch.setattr(
        mux_daemon_live, "publish_live_observation", lambda *_a, **_kw: {"applied": True},
    )
    calls: list[list[str]] = []

    def apply(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mux_daemon, "run_mux_child", apply)
    compute = mux_daemon.build_compute(registry)
    base: dict[str, Any] = {
        "project": "project",
        "worktree_id": "one",
        "mapping_revision": 1,
        "mux_session": "wt-one",
        "session_incarnation": "$20:1797315701",
    }

    # First @aw_seg-only update after Manager restart initializes bar formats once.
    first = dict(base, values={"@aw_seg": "SEG3"}, rendered_at="2026-10-22T12:00:10Z")
    assert compute(mux_daemon.KIND, first)["applied"] is True
    written = [argv[4] for argv in calls]
    assert "status-left" in written
    assert "status-right" in written
    assert "window-status-format" in written
    assert "window-status-current-format" in written
    assert "@aw_seg" in written

    # Subsequent @aw_seg-only update stays quiet.
    calls.clear()
    second = dict(base, values={"@aw_seg": "SEG4"}, rendered_at="2026-10-22T12:00:15Z")
    assert compute(mux_daemon.KIND, second)["applied"] is True
    assert [argv[4] for argv in calls] == ["@aw_seg"]


def test_failed_format_self_heal_remains_retryable_on_next_segment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    mux_status_publication._FORMATTED_LEGACY_SESSIONS.clear()
    registry = MuxMappingRegistry(tmp_path / "mapping.json")
    registry.register(_mapping_payload(mux_bin="tmux"))
    registry.record_applied_render("project", "one", "2026-10-22T12:00:00Z", mapping_revision=1)

    monkeypatch.setattr(mux_daemon, "_mux_session_alive", lambda *_a: True)
    monkeypatch.setattr(
        mux_daemon_live, "publish_live_observation", lambda *_a, **_kw: {"applied": True},
    )
    failing = [True]
    written: list[str] = []

    def apply(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1] == "set-option":
            written.append(argv[4])
        rc = 1 if failing[0] and argv[1] == "set-option" and argv[4] == "status-right" else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

    monkeypatch.setattr(mux_daemon, "run_mux_child", apply)
    compute = mux_daemon.build_compute(registry)
    payload: dict[str, Any] = {
        "project": "project",
        "worktree_id": "one",
        "values": {"@aw_seg": "SEG3"},
        "rendered_at": "2026-10-22T12:00:10Z",
        "mapping_revision": 1,
        "mux_session": "wt-one",
        "session_incarnation": "$20:1797315701",
    }

    assert compute(mux_daemon.KIND, payload)["reason"] == "apply-failed"
    assert ("wt-one", "$20:1797315701") not in mux_status_publication._FORMATTED_LEGACY_SESSIONS

    failing[0] = False
    written.clear()
    assert compute(mux_daemon.KIND, payload)["applied"] is True
    assert "status-left" in written and "status-right" in written
    assert ("wt-one", "$20:1797315701") in mux_status_publication._FORMATTED_LEGACY_SESSIONS


def test_initial_status_values_ignores_unattributed_or_non_tmux_entries() -> None:
    entry = {"mux_bin": "fixture-mux", "mux_session": "wt-1", "worktree_id": "wt-1"}
    values = {"@aw_ctx": "CTX", "@aw_seg": "SEG"}
    assert mux_discovery.initial_status_values(entry, values) == values
    bare_tmux = {"mux_bin": "tmux", "mux_session": "example-session"}
    assert mux_discovery.initial_status_values(bare_tmux, values) == values
