"""Unit tests for terminal-agnostic attachment leases and pane enrichment."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    terminal_control,
    terminal_control_attachments,
    terminal_control_cli,
)
from agent_worktrees.terminal_control_wezterm import TerminalPane


class _FakeDriverBackend:
    def __init__(self, *, name: str = "wezterm", incarnation: str = "wezterm:sock:/tmp/gui-1:1:1") -> None:
        self._name = name
        self._incarnation = incarnation
        self.panes: list[TerminalPane] = [
            TerminalPane(
                pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="",
                cwd="C:/Data/Src/demo/", is_active=True, workspace="default",
                worktree_id=None, machine=None,
            ),
        ]
        self.titles: list[tuple[int, str, str | None]] = []
        self.focused: list[int] = []

    @property
    def name(self) -> str:
        return self._name

    def is_available(self) -> bool:
        return True

    def executable_path(self) -> str | None:
        return f"/usr/bin/{self._name}"

    def incarnation(self) -> str | None:
        return self._incarnation

    def supported_ops(self) -> frozenset[str]:
        return frozenset({"capabilities", "list", "open", "focus", "close", "set_title"})

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        return list(self.panes)

    def open_pane(self, **_kwargs: Any) -> dict[str, Any]:
        return {"pane_id": 9, "tab_id": 4, "window_id": 0, "_incarnation": self._incarnation}

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        self.focused.append(pane_id)

    def close_pane(self, pane_id: int, *, timeout_s: float | None = None, expected_incarnation: str | None = None) -> None:
        pass

    def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
        self.titles.append((pane_id, title, expected_incarnation))


def test_attachment_register_enriches_ssh_pane_updates_title_and_cleans_up_on_release(
    tmp_path: Path,
) -> None:
    backend = _FakeDriverBackend()
    state_path = tmp_path / "terminal-control-state.sqlite3"
    rt = terminal_control.TerminalControlRuntime(backend=backend, state_path=state_path)
    rt.activate()

    # Before attachment registration, ssh.exe pane has no inferred worktree_id.
    before = rt.handle({"contract_version": 1, "op": "list"})
    assert before["ok"] is True
    assert before["panes"][0]["worktree_id"] is None

    # Register attachment from a live wrapper PID bound to pane 8 + exact mux incarnation.
    reg = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "worktree_id": "tinkling-staple-3024",
        "origin_env_id": "host-a:wsl",
        "machine": "host-a",
        "env": "wsl",
        "tab_title": "[host-a/WSL] tinkling-staple-3024",
        "wrapper_pid": os.getpid(),
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    })
    assert reg["ok"] is True
    assert reg["title_applied"] is True
    att_id = reg["attachment"]["attachment_id"]
    assert backend.titles == [(8, "[host-a/WSL] tinkling-staple-3024", backend.incarnation())]

    # terminal list and focus --worktree-id now resolve the SSH pane authoritatively.
    listed = rt.handle({"contract_version": 1, "op": "list", "worktree_id": "tinkling-staple-3024"})
    assert listed["ok"] is True
    assert len(listed["panes"]) == 1
    pane = listed["panes"][0]
    assert pane["pane_id"] == 8
    assert pane["worktree_id"] == "tinkling-staple-3024"
    assert pane["origin_env_id"] == "host-a:wsl"
    assert pane["machine"] == "host-a/WSL"

    focused = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "tinkling-staple-3024"})
    assert focused["ok"] is True and focused["pane_id"] == 8
    assert backend.focused == [8]

    # Across a different mux incarnation, pane 8 is NOT misattributed.
    backend._incarnation = "wezterm:sock:/tmp/gui-2:2:2"
    other_mux = rt.handle({"contract_version": 1, "op": "list"})
    assert other_mux["panes"][0]["worktree_id"] is None
    backend._incarnation = "wezterm:sock:/tmp/gui-1:1:1"

    # Releasing the attachment clears the tab title and removes the pane enrichment.
    rel = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": att_id})
    assert rel["ok"] is True
    assert rel["released"] is True
    assert rel["title_cleared"] is True
    assert backend.titles[-1] == (8, "", backend.incarnation())

    after = rt.handle({"contract_version": 1, "op": "list"})
    assert after["panes"][0]["worktree_id"] is None


def test_attachment_store_reaps_dead_wrapper_pids_and_works_on_null_driver(
    tmp_path: Path,
) -> None:
    alive_pids = {1001}
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "attachments.sqlite3",
        pid_alive=lambda pid: pid in alive_pids,
    )
    rt = terminal_control.TerminalControlRuntime(backend=terminal_control.NullTerminalBackend())
    rt._attachments = store
    rt.activate()

    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["attachments_supported"] is True

    # Attachment ops succeed even on NullTerminalBackend (terminal-agnostic truth).
    reg = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "worktree_id": "calm-otter-1a2b",
        "origin_env_id": "node-b:linux",
        "wrapper_pid": 1001,
        "anchor_driver": "wt",
        "anchor_session": "wt-session-guid",
    })
    assert reg["ok"] is True
    assert reg["title_applied"] is False

    listed = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert listed["ok"] is True
    assert len(listed["attachments"]) == 1
    assert listed["reaped_count"] == 0

    # Simulate abrupt tab kill (wrapper PID gone without firing attach_release).
    alive_pids.clear()
    after_crash = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert after_crash["ok"] is True
    assert after_crash["attachments"] == []
    assert after_crash["reaped_count"] == 1


def test_capture_terminal_anchor_and_cli_attach_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    sock = tmp_path / "gui-sock-42"
    sock.write_text("", encoding="utf-8")
    wez_anchor = terminal_control_attachments.capture_terminal_anchor({
        "WEZTERM_PANE": "8",
        "WEZTERM_UNIX_SOCKET": str(sock),
    })
    assert wez_anchor["anchor_driver"] == "wezterm"
    assert wez_anchor["anchor_pane_id"] == 8
    assert str(sock.resolve()) in wez_anchor["anchor_incarnation"]

    wt_anchor = terminal_control_attachments.capture_terminal_anchor({"WT_SESSION": "guid-1234"})
    assert wt_anchor == {
        "anchor_driver": "wt",
        "anchor_incarnation": "",
        "anchor_pane_id": None,
        "anchor_session": "guid-1234",
    }

    tabby_anchor = terminal_control_attachments.capture_terminal_anchor({"TERM_PROGRAM": "Tabby"})
    assert tabby_anchor["anchor_driver"] == "tabby"

    # CLI attach-register forwards anchor & wrapper PID cleanly.
    seen: list[dict[str, Any]] = []
    monkeypatch.setenv("WT_SESSION", "guid-9999")
    monkeypatch.delenv("WEZTERM_PANE", raising=False)
    monkeypatch.delenv("KONSOLE_DBUS_SESSION", raising=False)

    def fake_call(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        seen.append(dict(payload))
        return {
            "ok": True,
            "contract_version": 1,
            "attachment": {"attachment_id": "att-abc", "worktree_id": payload["worktree_id"], "wrapper_pid": payload["wrapper_pid"]},
            "title_applied": False,
        }

    monkeypatch.setattr(terminal_control, "call_terminal_control", fake_call)
    capfd.readouterr()
    rc = terminal_control_cli.run_terminal_control([
        "attach-register", "--worktree-id", "calm-otter-1a2b",
        "--origin-env-id", "host-a:wsl", "--wrapper-pid", "4242", "--json",
    ])
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is True
    assert seen[0]["op"] == "attach_register"
    assert seen[0]["anchor_driver"] == "wt"
    assert seen[0]["anchor_session"] == "guid-9999"
    assert seen[0]["wrapper_pid"] == 4242
