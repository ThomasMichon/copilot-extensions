"""Unit tests for terminal-agnostic attachment leases and pane enrichment."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import replace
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
        if expected_incarnation is not None and expected_incarnation != self._incarnation:
            raise terminal_control.TerminalControlError("incarnation mismatch", code="stale-target")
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


def test_list_clears_reaped_attachment_title_before_listing_panes(tmp_path: Path) -> None:
    events: list[str] = []
    alive_pids = {2001}

    class _OrderedBackend(_FakeDriverBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
            events.append("list_panes")
            return super().list_panes(timeout_s=timeout_s)

        def set_tab_title(
            self, pane_id: int, title: str, *, expected_incarnation: str | None = None,
        ) -> None:
            events.append(f"set_tab_title:{pane_id}:{title}")
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _OrderedBackend()
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "reap-order.sqlite3",
        pid_alive=lambda pid: pid in alive_pids,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    reg = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "worktree_id": "stale-pane-1234",
        "origin_env_id": "host-a:wsl",
        "tab_title": "[host-a/WSL] stale-pane-1234",
        "wrapper_pid": 2001,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    })
    assert reg["ok"] is True
    events.clear()

    # Wrapper dies; ordinary `terminal list` must reap + clear title BEFORE querying backend panes.
    alive_pids.clear()
    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is True
    assert listed["panes"][0]["worktree_id"] is None
    assert events == ["set_tab_title:8:", "list_panes"]


def test_per_anchor_serialization_prevents_old_release_from_wiping_new_title(tmp_path: Path) -> None:
    old_entered_clear = threading.Event()
    allow_old_finish = threading.Event()

    class _BlockingBackend(_FakeDriverBackend):
        def set_tab_title(
            self, pane_id: int, title: str, *, expected_incarnation: str | None = None,
        ) -> None:
            if title == "":
                old_entered_clear.set()
                allow_old_finish.wait(timeout=2.0)
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _BlockingBackend()
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "anchor-race.sqlite3",
        pid_alive=lambda _pid: True,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    reg1 = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-old",
        "worktree_id": "first-wt-1111",
        "tab_title": "[host-a/WSL] first-wt-1111",
        "wrapper_pid": 3001,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    })
    assert reg1["ok"] is True
    att1 = store.release("att-old")
    assert att1 is not None

    # Register a newer attachment on the exact same anchor before att-old clears its title.
    reg2 = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-new",
        "worktree_id": "second-wt-2222",
        "tab_title": "[host-b/lin] second-wt-2222",
        "wrapper_pid": 3002,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    })
    assert reg2["ok"] is True and reg2["title_applied"] is True

    # Stale clear for att-old must observe att-new owns the anchor and refuse to wipe its title.
    cleared = terminal_control_attachments.clear_attachment_title(store, backend, att1)
    assert cleared is False
    assert backend.titles[-1] == (8, "[host-b/lin] second-wt-2222", backend.incarnation())

    # Concurrently: while att-new is mid-clear, att-third registers on the same anchor;
    # per-anchor locking guarantees att-third's title lands AFTER the clear finishes.
    rel_result: dict[str, Any] = {}
    t_rel = threading.Thread(
        target=lambda: rel_result.update(
            rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-new"}),
        ),
    )
    t_rel.start()
    assert old_entered_clear.wait(timeout=2.0)

    reg3_result: dict[str, Any] = {}
    t_reg3 = threading.Thread(
        target=lambda: reg3_result.update(
            rt.handle({
                "contract_version": 1,
                "op": "attach_register",
                "attachment_id": "att-third",
                "worktree_id": "third-wt-3333",
                "tab_title": "[host-c/win] third-wt-3333",
                "wrapper_pid": 3003,
                "anchor_driver": "wezterm",
                "anchor_incarnation": backend.incarnation(),
                "anchor_pane_id": 8,
            }),
        ),
    )
    t_reg3.start()
    allow_old_finish.set()
    t_rel.join(timeout=2.0)
    t_reg3.join(timeout=2.0)
    assert rel_result["ok"] is True
    assert reg3_result["ok"] is True and reg3_result["title_applied"] is True
    assert backend.titles[-1] == (8, "[host-c/win] third-wt-3333", backend.incarnation())


def test_attachment_store_sqlite_errors_return_unavailable_and_list_degrades(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeDriverBackend()
    db_path = tmp_path / "broken.sqlite3"
    db_path.write_bytes(b"")
    store = terminal_control.TerminalAttachmentStore(db_path)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    def _boom(*_a: Any, **_kw: Any) -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_connect", _boom)

    reg = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "worktree_id": "calm-otter-1a2b",
        "wrapper_pid": os.getpid(),
    })
    assert reg["ok"] is False and reg["error"]["code"] == "unavailable"

    rel = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-missing"})
    assert rel["ok"] is False and rel["error"]["code"] == "unavailable"

    alist = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert alist["ok"] is False and alist["error"]["code"] == "unavailable"

    # Ordinary terminal list degrades gracefully instead of failing when the attachment DB is down.
    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is True
    assert len(listed["panes"]) == 1
    assert listed["panes"][0]["pane_id"] == 8


def test_enrich_panes_prefers_attachment_machine_over_stale_pane_machine() -> None:
    stale_pane = TerminalPane(
        pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="[old-host/win] old-wt-0000",
        cwd="", is_active=True, workspace="default",
        worktree_id="old-wt-0000", machine="old-host/win",
    )
    att = terminal_control_attachments.TerminalAttachment(
        attachment_id="att-1",
        origin_env_id="new-host:wsl",
        worktree_id="new-wt-9999",
        machine="new-host",
        env="wsl",
        tab_title="[new-host/WSL] new-wt-9999",
        wrapper_pid=os.getpid(),
        anchor_driver="wezterm",
        anchor_incarnation="inc-1",
        anchor_pane_id=8,
    )
    enriched = terminal_control_attachments.enrich_panes_with_attachments(
        [stale_pane], [att], backend_name="wezterm", serving_incarnation="inc-1",
    )
    assert enriched[0].worktree_id == "new-wt-9999"
    assert enriched[0].machine == "new-host/WSL"
    assert enriched[0].origin_env_id == "new-host:wsl"

    # When attachment omits machine, keep pane.machine as fallback.
    att_no_machine = terminal_control_attachments.TerminalAttachment(
        attachment_id="att-2",
        origin_env_id="",
        worktree_id="new-wt-8888",
        machine="",
        env="",
        tab_title="",
        wrapper_pid=os.getpid(),
        anchor_driver="wezterm",
        anchor_incarnation="inc-1",
        anchor_pane_id=8,
    )
    fallback = terminal_control_attachments.enrich_panes_with_attachments(
        [stale_pane], [att_no_machine], backend_name="wezterm", serving_incarnation="inc-1",
    )
    assert fallback[0].worktree_id == "new-wt-8888"
    assert fallback[0].machine == "old-host/win"


@pytest.mark.parametrize(
    "argv",
    [
        ["--direct", "attach-register", "--worktree-id", "calm-otter-1a2b", "--wrapper-pid", "4242", "--json"],
        ["--direct", "attach-release", "--attachment-id", "att-abc", "--json"],
        ["--direct", "attach-list", "--json"],
    ],
)
def test_cli_rejects_direct_for_attachment_ops(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    called: list[str] = []

    def _record_direct(*_a: Any, **_kw: Any) -> dict[str, Any]:
        called.append("direct")
        return {}

    def _record_rpc(*_a: Any, **_kw: Any) -> dict[str, Any]:
        called.append("rpc")
        return {}

    monkeypatch.setattr(terminal_control_cli, "_dispatch_direct", _record_direct)
    monkeypatch.setattr(terminal_control, "call_terminal_control", _record_rpc)
    capfd.readouterr()
    rc = terminal_control_cli.run_terminal_control(argv)
    assert rc == 2
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False
    assert out["error"]["code"] == "invalid-request"
    assert called == []


def test_split_pane_tab_preserves_and_restores_surviving_attachment_title(tmp_path: Path) -> None:
    backend = _FakeDriverBackend()
    backend.panes = [
        TerminalPane(
            pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="",
            cwd="", is_active=True, workspace="default", worktree_id=None, machine=None,
        ),
        TerminalPane(
            pane_id=9, tab_id=3, window_id=0, title="ssh.exe", tab_title="",
            cwd="", is_active=False, workspace="default", worktree_id=None, machine=None,
        ),
    ]
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "split-tab.sqlite3",
        pid_alive=lambda _pid: True,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    reg9 = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-pane9",
        "worktree_id": "pane-nine-9999",
        "tab_title": "[host-b/lin] pane-nine-9999",
        "wrapper_pid": 4009,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 9,
    })
    assert reg9["ok"] is True
    assert reg9["attachment"]["anchor_tab_id"] == 3
    assert backend.titles[-1] == (9, "[host-b/lin] pane-nine-9999", backend.incarnation())

    reg8 = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-pane8",
        "worktree_id": "pane-eight-8888",
        "tab_title": "[host-a/WSL] pane-eight-8888",
        "wrapper_pid": 4008,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    })
    assert reg8["ok"] is True
    assert reg8["attachment"]["anchor_tab_id"] == 3
    assert backend.titles[-1] == (8, "[host-a/WSL] pane-eight-8888", backend.incarnation())

    # Releasing pane 8 must NOT clear tab 3 to ""; it restores pane 9's surviving live title.
    rel8 = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-pane8"})
    assert rel8["ok"] is True
    assert rel8["released"] is True
    assert rel8["title_cleared"] is False
    assert backend.titles[-1] == (9, "[host-b/lin] pane-nine-9999", backend.incarnation())

    # Simulate WezTerm reflecting tab 3's restored title onto both split panes:
    # pane 8 must NOT falsely inherit pane 9's worktree_id, so focus stays unambiguous.
    backend.panes = [
        TerminalPane(
            pane_id=8, tab_id=3, window_id=0, title="pwsh.exe", tab_title="[host-b/lin] pane-nine-9999",
            cwd="C:/Users/demo", is_active=True, workspace="default",
            worktree_id="pane-nine-9999", machine="host-b/lin",
            worktree_from_tab_title=True, machine_from_tab_title=True,
        ),
        TerminalPane(
            pane_id=9, tab_id=3, window_id=0, title="ssh.exe", tab_title="[host-b/lin] pane-nine-9999",
            cwd="", is_active=False, workspace="default",
            worktree_id="pane-nine-9999", machine="host-b/lin",
            worktree_from_tab_title=True, machine_from_tab_title=True,
        ),
    ]
    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is True
    by_id = {p["pane_id"]: p for p in listed["panes"]}
    assert by_id[8]["worktree_id"] is None
    assert by_id[8]["machine"] is None
    assert by_id[9]["worktree_id"] == "pane-nine-9999"
    focused = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "pane-nine-9999"})
    assert focused["ok"] is True and focused["pane_id"] == 9

    # When an unleased sibling carries its OWN WT_ID / WT_MACHINE user vars (even with empty tab title),
    # normalization preserves that provenance so worktree-targeted focus properly reports ambiguous-target.
    backend.panes = [
        TerminalPane(
            pane_id=8, tab_id=3, window_id=0, title="pwsh.exe", tab_title="",
            cwd="C:/Users/demo", is_active=True, workspace="default",
            worktree_id="pane-nine-9999", machine="host-b/lin",
            worktree_from_tab_title=False, machine_from_tab_title=False,
        ),
        TerminalPane(
            pane_id=9, tab_id=3, window_id=0, title="ssh.exe", tab_title="",
            cwd="", is_active=False, workspace="default",
            worktree_id="pane-nine-9999", machine="host-b/lin",
            worktree_from_tab_title=False, machine_from_tab_title=False,
        ),
    ]
    ambig_list = rt.handle({"contract_version": 1, "op": "list"})
    ambig_by_id = {p["pane_id"]: p for p in ambig_list["panes"]}
    assert ambig_by_id[8]["worktree_id"] == "pane-nine-9999"
    assert ambig_by_id[8]["machine"] == "host-b/lin"
    ambig_focus = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "pane-nine-9999"})
    assert ambig_focus["ok"] is False and ambig_focus["error"]["code"] == "ambiguous-target"

    # Once the last live attachment on tab 3 releases, the tab title clears cleanly.
    rel9 = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-pane9"})
    assert rel9["ok"] is True
    assert rel9["released"] is True
    assert rel9["title_cleared"] is True
    assert backend.titles[-1] == (9, "", backend.incarnation())


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_rejects_conflicting_attachment_id_reuse_across_panes(
    tmp_path: Path,
    use_sqlite: bool,
) -> None:
    backend = _FakeDriverBackend()
    backend.panes.append(
        TerminalPane(
            pane_id=9, tab_id=4, window_id=0, title="ssh.exe", tab_title="",
            cwd="", is_active=False, workspace="default", worktree_id=None, machine=None,
        ),
    )
    store = terminal_control.TerminalAttachmentStore(
        (tmp_path / "reuse.sqlite3") if use_sqlite else None,
        pid_alive=lambda _pid: True,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    base_req = {
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-fixed-1",
        "worktree_id": "first-wt-1111",
        "tab_title": "[host-a/WSL] first-wt-1111",
        "wrapper_pid": 5001,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    }
    first = rt.handle(base_req)
    assert first["ok"] is True

    # Idempotent retry with identical owner + anchor is allowed.
    retry = rt.handle({**base_req, "tab_title": "[host-a/WSL] first-wt-1111 updated"})
    assert retry["ok"] is True

    # Reusing the same attachment_id on a different pane or different PID must fail atomically.
    cross_pane = rt.handle({**base_req, "anchor_pane_id": 9})
    assert cross_pane["ok"] is False
    assert cross_pane["error"]["code"] == "invalid-request"

    cross_pid = rt.handle({**base_req, "wrapper_pid": 5002})
    assert cross_pid["ok"] is False
    assert cross_pid["error"]["code"] == "invalid-request"

    # Retargeting the same attachment_id to another worktree_id or clearing its title is also rejected.
    cross_wt = rt.handle({**base_req, "worktree_id": "other-wt-9999"})
    assert cross_wt["ok"] is False and cross_wt["error"]["code"] == "invalid-request"

    drop_title = rt.handle({**base_req, "tab_title": ""})
    assert drop_title["ok"] is False and drop_title["error"]["code"] == "invalid-request"

    # Original pane 8 attachment remains intact.
    live, _ = store.list_live()
    assert len(live) == 1
    assert live[0].anchor_pane_id == 8 and live[0].wrapper_pid == 5001


def test_list_live_avoids_write_tx_without_reaping_and_snapshot_bounds_timeouts(tmp_path: Path) -> None:
    seen_timeouts: list[tuple[str, float | None]] = []
    alive_pids = {6001, 6002}

    class _BudgetBackend(_FakeDriverBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
            seen_timeouts.append(("list_panes", timeout_s))
            return super().list_panes(timeout_s=timeout_s)

        def set_tab_title(
            self,
            pane_id: int,
            title: str,
            *,
            expected_incarnation: str | None = None,
            timeout_s: float | None = None,
        ) -> None:
            seen_timeouts.append(("set_tab_title", timeout_s))
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    db_path = tmp_path / "budget.sqlite3"
    backend = _BudgetBackend()
    store = terminal_control.TerminalAttachmentStore(db_path, pid_alive=lambda pid: pid in alive_pids)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    reg = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-live",
        "worktree_id": "live-wt-6001",
        "tab_title": "[host-a/WSL] live-wt-6001",
        "wrapper_pid": 6001,
        "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8,
    })
    assert reg["ok"] is True

    # Hold a concurrent SQLite write lock; list_live() must still succeed read-only when nothing is dead.
    writer = sqlite3.connect(str(db_path), timeout=0.5, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        live, reaped = store.list_live(deadline=time.monotonic() + 0.5)
        assert len(live) == 1 and reaped == []
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    # When reaping a dead attachment during _list_panes_snapshot, remaining timeout_s is threaded cleanly.
    alive_pids.discard(6001)
    seen_timeouts.clear()
    rt._list_panes_snapshot(backend, timeout_s=0.4)
    assert [op for op, _ in seen_timeouts] == ["set_tab_title", "list_panes"]
    for _, t in seen_timeouts:
        assert t is not None and 0.0 < t <= 0.4


def test_deadline_exhaustion_and_title_lock_contention_retain_pending_cleanup(tmp_path: Path) -> None:
    alive_pids = {7001, 7002}
    backend = _FakeDriverBackend()
    backend.panes = [
        TerminalPane(pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=True, workspace="default", worktree_id=None, machine=None),
        TerminalPane(pane_id=9, tab_id=4, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=False, workspace="default", worktree_id=None, machine=None),
    ]
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "pending-cleanup.sqlite3",
        pid_alive=lambda pid: pid in alive_pids,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    for idx, (pid, pane_id, tab_id) in enumerate([(7001, 8, 3), (7002, 9, 4)], start=1):
        res = rt.handle({
            "contract_version": 1,
            "op": "attach_register",
            "attachment_id": f"att-d{idx}",
            "worktree_id": f"dead-wt-{idx}",
            "tab_title": f"[host/lin] dead-wt-{idx}",
            "wrapper_pid": pid,
            "anchor_driver": "wezterm",
            "anchor_incarnation": backend.incarnation(),
            "anchor_pane_id": pane_id,
            "anchor_tab_id": tab_id,
        })
        assert res["ok"] is True

    # Both wrappers die; hold tab 3's lock so a short-budget reap skips tab 3 without hanging,
    # clears tab 4, deletes ONLY tab 4's row, and retains tab 3 for retry once unlocked.
    alive_pids.clear()
    backend.titles.clear()
    with store.acquire_title_lock(("tab", "wezterm", str(backend.incarnation()), 3)) as locked:
        assert locked is True
        t0 = time.monotonic()
        live_now = terminal_control_attachments.reap_and_clear_attachments(
            store, backend, deadline=t0 + 0.12,
        )
        elapsed = time.monotonic() - t0

    assert live_now == []
    assert elapsed < 0.8
    # Tab 3 row was retained because its lock was busy within budget; retry now clears and removes it.
    _, still_pending = store.list_live(delete_dead=False)
    assert any(a.attachment_id == "att-d1" for a in still_pending)
    terminal_control_attachments.reap_and_clear_attachments(store, backend)
    _, after_retry = store.list_live(delete_dead=False)
    assert after_retry == []
    assert (8, "", backend.incarnation()) in backend.titles


def test_konsole_fast_tab_id_and_retry_uses_latest_stored_title(tmp_path: Path) -> None:
    list_calls = 0
    inc_calls = 0

    class _KonsoleSpy(_FakeDriverBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
            nonlocal list_calls
            list_calls += 1
            return super().list_panes(timeout_s=timeout_s)

        def incarnation(self) -> str | None:
            nonlocal inc_calls
            inc_calls += 1
            return super().incarnation()

    backend = _KonsoleSpy(name="konsole", incarnation="konsole:dbus::1.42")
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "konsole-fast.sqlite3",
        pid_alive=lambda _pid: True,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    reg = rt.handle({
        "contract_version": 1,
        "op": "attach_register",
        "attachment_id": "att-k1",
        "worktree_id": "konsole-wt-1",
        "tab_title": "[borealis/lin] konsole-wt-1",
        "wrapper_pid": 8001,
        "anchor_driver": "konsole",
        "anchor_incarnation": "konsole:dbus::1.42",
        "anchor_pane_id": 7,
    })
    assert reg["ok"] is True
    assert reg["attachment"]["anchor_tab_id"] == 7
    assert list_calls == 0
    assert inc_calls == 0

    # Same-ID retry stores newer title; applying using stale object must write the latest stored title.
    stale_att = store.list_live()[0][0]
    store.register(replace(stale_att, tab_title="[borealis/lin] konsole-wt-1 v2"))
    applied = terminal_control_attachments.apply_attachment_title(store, backend, stale_att)
    assert applied is True
    assert backend.titles[-1] == (7, "[borealis/lin] konsole-wt-1 v2", "konsole:dbus::1.42")


def test_transient_title_cleanup_failure_retains_pending_record_for_release_and_reap(tmp_path: Path) -> None:
    fail_code: list[str | None] = [None]
    alive_pids = {9001, 9002}

    class _FlakyBackend(_FakeDriverBackend):
        def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
            if title == "" and fail_code[0] is not None:
                raise terminal_control.TerminalControlError("transient error", code=fail_code[0])
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _FlakyBackend()
    backend.panes = [
        TerminalPane(pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=True, workspace="default"),
        TerminalPane(pane_id=9, tab_id=4, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=False, workspace="default"),
    ]
    store = terminal_control.TerminalAttachmentStore(
        tmp_path / "transient-retry.sqlite3",
        pid_alive=lambda pid: pid in alive_pids,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    for idx, (pid, pane_id, tab_id) in enumerate([(9001, 8, 3), (9002, 9, 4)], start=1):
        res = rt.handle({
            "contract_version": 1,
            "op": "attach_register",
            "attachment_id": f"att-t{idx}",
            "worktree_id": f"flaky-wt-{idx}",
            "tab_title": f"[host/lin] flaky-wt-{idx}",
            "wrapper_pid": pid,
            "anchor_driver": "wezterm",
            "anchor_incarnation": backend.incarnation(),
            "anchor_pane_id": pane_id,
            "anchor_tab_id": tab_id,
        })
        assert res["ok"] is True

    # 1. Explicit release with transient backend failure retains non-live pending cleanup for retry.
    fail_code[0] = "command-failed"
    rel = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-t1"})
    assert rel["ok"] is True and rel["released"] is True and rel["title_cleared"] is False
    live_now, pending = store.list_live(delete_dead=False)
    assert [a.attachment_id for a in live_now] == ["att-t2"]
    assert [a.attachment_id for a in pending] == ["att-t1"]

    # 2. Dead PID reap with transient failure also retains pending cleanup; recovery clears both.
    alive_pids.discard(9002)
    alist_fail = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert alist_fail["attachments"] == [] and alist_fail["reaped_count"] == 0
    _, still_pending = store.list_live(delete_dead=False)
    assert {a.attachment_id for a in still_pending} == {"att-t1", "att-t2"}

    # Once backend recovers (or reports stale-target), pending cleanups succeed and delete cleanly.
    fail_code[0] = None
    alist_ok = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert alist_ok["attachments"] == [] and alist_ok["reaped_count"] == 2
    _, remaining = store.list_live(delete_dead=False)
    assert remaining == []
    assert (8, "", backend.incarnation()) in backend.titles
    assert (9, "", backend.incarnation()) in backend.titles


def test_wezterm_normalization_sets_tab_title_provenance_preserving_user_vars(tmp_path: Path) -> None:
    import subprocess

    sock = tmp_path / "gui-sock-99"
    sock.write_text("", encoding="utf-8")
    raw_panes = [
        {
            "pane_id": 8, "tab_id": 3, "window_id": 0, "title": "pwsh.exe",
            "tab_title": "[host-b/lin] pane-nine-9999", "cwd": "", "is_active": True,
            "workspace": "default", "user_vars": {"WT_ID": "pane-nine-9999", "WT_MACHINE": "host-b/lin"},
        },
        {
            "pane_id": 10, "tab_id": 3, "window_id": 0, "title": "pwsh.exe",
            "tab_title": "[host-b/lin] pane-nine-9999", "cwd": "", "is_active": False,
            "workspace": "default", "user_vars": {},
        },
    ]

    def _runner(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["wezterm"], 0, stdout=json.dumps(raw_panes), stderr="")

    fake_exe = tmp_path / "wezterm"
    fake_exe.write_text("", encoding="utf-8")
    wez = terminal_control.WezTermCliBackend(executable=str(fake_exe), runner=_runner)
    wez._select_socket = lambda **_kw: (sock, "wezterm:inc:1", False)  # type: ignore[method-assign]
    panes, inc = wez.list_panes_with_incarnation()
    assert inc == "wezterm:inc:1"
    by_id = {p.pane_id: p for p in panes}
    assert by_id[8].worktree_id == "pane-nine-9999" and by_id[8].worktree_from_tab_title is False
    assert by_id[8].machine == "host-b/lin" and by_id[8].machine_from_tab_title is False
    assert by_id[10].worktree_id == "pane-nine-9999" and by_id[10].worktree_from_tab_title is True
    assert by_id[10].machine == "host-b/lin" and by_id[10].machine_from_tab_title is True


def test_pending_cleanup_suppresses_stale_title_and_survives_in_memory_register() -> None:
    fail_clear = [True]

    class _FlakyBackend(_FakeDriverBackend):
        def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
            if title == "" and fail_clear[0]:
                raise terminal_control.TerminalControlError("transient busy", code="command-failed")
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _FlakyBackend()
    backend.panes = [
        TerminalPane(
            pane_id=8, tab_id=3, window_id=0, title="pwsh.exe",
            tab_title="[host/lin] exited-wt-8888", cwd="", is_active=True, workspace="default",
            worktree_id="exited-wt-8888", machine="host/lin",
            worktree_from_tab_title=True, machine_from_tab_title=True,
        ),
        TerminalPane(
            pane_id=9, tab_id=4, window_id=0, title="pwsh.exe", tab_title="",
            cwd="", is_active=False, workspace="default",
        ),
    ]
    # In-memory store (path=None) must retain pane 8's pending cleanup even when pane 9 registers.
    store = terminal_control.TerminalAttachmentStore(None, pid_alive=lambda _pid: True)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-p8",
        "worktree_id": "exited-wt-8888", "tab_title": "[host/lin] exited-wt-8888",
        "wrapper_pid": 9101, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True

    # Release fails transiently -> non-live pending record retained.
    rel = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-p8"})
    assert rel["ok"] is True and rel["title_cleared"] is False

    # Even with zero live leases, terminal list/focus must NOT match pane 8 via its stale tab title.
    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["panes"][0]["worktree_id"] is None
    focus = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "exited-wt-8888"})
    assert focus["ok"] is False and focus["error"]["code"] == "not-found"

    # Registering on pane 9 in-memory must NOT discard pane 8's pending cleanup record.
    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-p9",
        "worktree_id": "other-wt-9999", "tab_title": "[host/lin] other-wt-9999",
        "wrapper_pid": 9102, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 9, "anchor_tab_id": 4,
    })["ok"] is True
    _, pending = store.list_live(delete_dead=False)
    assert [a.attachment_id for a in pending] == ["att-p8"]

    # Once backend recovers, attach_list retries and clears pane 8's title.
    fail_clear[0] = False
    after = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert after["reaped_count"] == 1
    assert (8, "", backend.incarnation()) in backend.titles


def test_vanished_pane_clears_via_surviving_split_and_untitled_survivor_clears_stale_title(
    tmp_path: Path,
) -> None:
    class _VanishingPaneBackend(_FakeDriverBackend):
        def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
            if not any(p.pane_id == pane_id for p in self.panes):
                raise terminal_control.TerminalControlError(f"pane {pane_id} missing", code="command-failed")
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _VanishingPaneBackend()
    backend.panes = [
        TerminalPane(pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=True, workspace="default"),
        TerminalPane(pane_id=9, tab_id=3, window_id=0, title="pwsh.exe", tab_title="", cwd="", is_active=False, workspace="default"),
    ]
    store = terminal_control.TerminalAttachmentStore(tmp_path / "vanish.sqlite3", pid_alive=lambda _pid: True)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    # Case 1: pane 8 had a titled lease while pane 9 has an untitled lease on tab 3 -> releasing pane 8 clears title via pane 9.
    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-u9",
        "worktree_id": "untitled-wt-9", "tab_title": "", "wrapper_pid": 9201,
        "anchor_driver": "wezterm", "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 9, "anchor_tab_id": 3,
    })["ok"] is True
    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-t8",
        "worktree_id": "titled-wt-8", "tab_title": "[host/lin] titled-wt-8", "wrapper_pid": 9202,
        "anchor_driver": "wezterm", "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True
    rel8 = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-t8"})
    assert rel8["ok"] is True and rel8["title_cleared"] is True
    assert backend.titles[-1] == (9, "", backend.incarnation())

    # Case 2: release untitled pane 9, re-register pane 8, then close pane 8 while unleased split pane 9 survives.
    assert rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-u9"})["ok"] is True
    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-v8",
        "worktree_id": "vanished-wt-8", "tab_title": "[host/lin] vanished-wt-8", "wrapper_pid": 9203,
        "anchor_driver": "wezterm", "anchor_incarnation": backend.incarnation(),
        "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True
    backend.panes = [backend.panes[1]]  # pane 8 vanished; pane 9 survives in tab 3.
    backend.titles.clear()
    rel_v8 = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-v8"})
    assert rel_v8["ok"] is True and rel_v8["title_cleared"] is True
    assert backend.titles == [(9, "", backend.incarnation())]
    _, remaining = store.list_live(delete_dead=False)
    assert remaining == []


def test_concrete_drivers_retire_obsolete_incarnation_cleanup(tmp_path: Path) -> None:
    import subprocess

    fake_exe = tmp_path / "wezterm"
    fake_exe.write_text("", encoding="utf-8")
    sock_new = tmp_path / "gui-sock-new"
    sock_new.write_text("", encoding="utf-8")
    wez = terminal_control.WezTermCliBackend(
        executable=str(fake_exe),
        runner=lambda *_a, **_kw: subprocess.CompletedProcess(["wezterm"], 0, stdout="[]", stderr=""),
    )
    wez._select_socket = lambda **_kw: (sock_new, "wezterm:sock:new:2:2", False)  # type: ignore[method-assign]
    store = terminal_control.TerminalAttachmentStore(tmp_path / "obsolete.sqlite3", pid_alive=lambda _pid: False)
    store.register(terminal_control.TerminalAttachment(
        attachment_id="att-old-mux", origin_env_id="h:lin", worktree_id="old-wt-1",
        machine="h", env="lin", tab_title="[h/lin] old-wt-1", wrapper_pid=9301,
        anchor_driver="wezterm", anchor_incarnation="wezterm:sock:old:1:1",
        anchor_pane_id=8, anchor_tab_id=3,
    ))
    terminal_control_attachments.reap_and_clear_attachments(store, wez)
    _, remaining = store.list_live(delete_dead=False)
    assert remaining == []

    # Concrete KonsoleBackend: confirmed different D-Bus owner retires obsolete lease;
    # transient qdbus discovery failure retains it for retry.
    fake_qdbus = tmp_path / "qdbus"
    fake_qdbus.write_text("", encoding="utf-8")
    qdbus_mode = ["transient"]

    def _konsole_runner(argv: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        if qdbus_mode[0] == "transient":
            return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="dbus timeout")
        if len(argv) == 1:
            return subprocess.CompletedProcess(list(argv), 0, stdout="org.kde.konsole-999\n", stderr="")
        return subprocess.CompletedProcess(list(argv), 0, stdout=":1.999\n", stderr="")

    konsole = terminal_control.KonsoleBackend(
        executable=str(fake_exe), qdbus_executable=str(fake_qdbus), runner=_konsole_runner,
    )
    kstore = terminal_control.TerminalAttachmentStore(tmp_path / "k-obsolete.sqlite3", pid_alive=lambda _pid: False)
    kstore.register(terminal_control.TerminalAttachment(
        attachment_id="att-old-konsole", origin_env_id="b:lin", worktree_id="old-k-1",
        machine="b", env="lin", tab_title="[b/lin] old-k-1", wrapper_pid=9302,
        anchor_driver="konsole", anchor_incarnation="konsole:dbus::1.100",
        anchor_pane_id=5, anchor_tab_id=5,
    ))
    terminal_control_attachments.reap_and_clear_attachments(kstore, konsole)
    assert len(kstore.list_live(delete_dead=False)[1]) == 1  # retained on transient error
    qdbus_mode[0] = "changed"
    terminal_control_attachments.reap_and_clear_attachments(kstore, konsole)
    assert kstore.list_live(delete_dead=False)[1] == []  # retired on confirmed owner change


def test_konsole_pending_cleanup_suppression_pending_id_reuse_and_ambiguous_wezterm_socket(
    tmp_path: Path,
) -> None:
    import subprocess

    # 1. Ambiguous WezTerm socket selection (sock=None, inc=None) is transient, not obsolete.
    fake_exe = tmp_path / "wezterm"
    fake_exe.write_text("", encoding="utf-8")
    wez_ambig = terminal_control.WezTermCliBackend(
        executable=str(fake_exe),
        runner=lambda *_a, **_kw: subprocess.CompletedProcess(["wezterm"], 0, stdout="[]", stderr=""),
    )
    wez_ambig._select_socket = lambda **_kw: (None, None, False)  # type: ignore[method-assign]
    wstore = terminal_control.TerminalAttachmentStore(tmp_path / "ambig.sqlite3", pid_alive=lambda _pid: False)
    wstore.register(terminal_control.TerminalAttachment(
        attachment_id="att-ambig", origin_env_id="h:lin", worktree_id="ambig-wt-1",
        machine="h", env="lin", tab_title="[h/lin] ambig-wt-1", wrapper_pid=9401,
        anchor_driver="wezterm", anchor_incarnation="wezterm:sock:live:1:1",
        anchor_pane_id=8, anchor_tab_id=3,
    ))
    terminal_control_attachments.reap_and_clear_attachments(wstore, wez_ambig)
    assert [a.attachment_id for a in wstore.list_live(delete_dead=False)[1]] == ["att-ambig"]

    # 2. Pending-cleanup row (wrapper_pid=0) still rejects cross-pane attachment_id reuse.
    wstore.mark_released("att-ambig")
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        wstore.register(terminal_control.TerminalAttachment(
            attachment_id="att-ambig", origin_env_id="h:lin", worktree_id="other-wt-2",
            machine="h", env="lin", tab_title="[h/lin] other-wt-2", wrapper_pid=9402,
            anchor_driver="wezterm", anchor_incarnation="wezterm:sock:live:1:1",
            anchor_pane_id=9, anchor_tab_id=4,
        ))
    assert exc_info.value.code == "invalid-request"

    # 3. KonsoleBackend preserves tab_title provenance so pending cleanup suppresses stale title identity.
    fake_qdbus = tmp_path / "qdbus"
    fake_qdbus.write_text("", encoding="utf-8")

    def _konsole_runner(argv: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(str(x) for x in argv)
        if len(argv) == 1:
            return subprocess.CompletedProcess(list(argv), 0, stdout="org.kde.konsole-42\n", stderr="")
        if "GetNameOwner" in joined:
            return subprocess.CompletedProcess(list(argv), 0, stdout=":1.42\n", stderr="")
        if len(argv) == 2:
            return subprocess.CompletedProcess(list(argv), 0, stdout="/Sessions/5\n/Windows/1\n", stderr="")
        if "sessionList" in joined:
            return subprocess.CompletedProcess(list(argv), 0, stdout="5\n", stderr="")
        if "Session.title" in joined:
            return subprocess.CompletedProcess(list(argv), 0, stdout="[borealis/lin] calm-otter-1a2b\n", stderr="")
        if "processId" in joined:
            return subprocess.CompletedProcess(list(argv), 0, stdout="0\n", stderr="")
        if "setTitle" in joined:
            return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="transient dbus error")
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    konsole = terminal_control.KonsoleBackend(
        executable=str(fake_exe), qdbus_executable=str(fake_qdbus), runner=_konsole_runner,
    )
    kstore = terminal_control.TerminalAttachmentStore(tmp_path / "k-suppress.sqlite3", pid_alive=lambda _pid: True)
    rt = terminal_control.TerminalControlRuntime(backend=konsole)
    rt._attachments = kstore
    rt.activate()

    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-k5",
        "worktree_id": "calm-otter-1a2b", "tab_title": "[borealis/lin] calm-otter-1a2b",
        "wrapper_pid": 9405, "anchor_driver": "konsole",
        "anchor_incarnation": "konsole:dbus::1.42", "anchor_pane_id": 5,
    })["ok"] is True
    rel = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-k5"})
    assert rel["ok"] is True and rel["title_cleared"] is False
    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is True
    assert listed["panes"][0]["worktree_id"] is None
    assert listed["panes"][0]["machine"] is None


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_replacing_pane_lease_preserves_superseded_title_cleanup_and_suppression(
    tmp_path: Path,
    use_sqlite: bool,
) -> None:
    fail_title = [False]

    class _FlakyReplaceBackend(_FakeDriverBackend):
        def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
            if fail_title[0]:
                raise terminal_control.TerminalControlError("transient title error", code="command-failed")
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _FlakyReplaceBackend()
    backend.panes = [
        TerminalPane(
            pane_id=8, tab_id=3, window_id=0, title="ssh.exe",
            tab_title="[host/lin] old-wt-1111", cwd="", is_active=True, workspace="default",
            worktree_id="old-wt-1111", machine="host/lin",
            worktree_from_tab_title=True, machine_from_tab_title=True,
        ),
        TerminalPane(
            pane_id=9, tab_id=3, window_id=0, title="pwsh.exe",
            tab_title="[host/lin] old-wt-1111", cwd="", is_active=False, workspace="default",
            worktree_id="old-wt-1111", machine="host/lin",
            worktree_from_tab_title=True, machine_from_tab_title=True,
        ),
    ]
    store = terminal_control.TerminalAttachmentStore(
        (tmp_path / "replace-sup.sqlite3") if use_sqlite else None,
        pid_alive=lambda _pid: True,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-r1",
        "worktree_id": "old-wt-1111", "tab_title": "[host/lin] old-wt-1111",
        "wrapper_pid": 9501, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True

    # Replace pane 8 with an untitled lease while set_tab_title transiently fails:
    # superseded att-r1 must remain pending-cleanup and suppress old-wt-1111 on split pane 9.
    fail_title[0] = True
    reg2 = rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-r2",
        "worktree_id": "new-wt-2222", "tab_title": "",
        "wrapper_pid": 9502, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8, "anchor_tab_id": 3,
    })
    assert reg2["ok"] is True
    _, pending = store.list_live(delete_dead=False)
    assert [a.attachment_id for a in pending] == ["att-r1"]

    listed = rt.handle({"contract_version": 1, "op": "list"})
    by_id = {p["pane_id"]: p for p in listed["panes"]}
    assert by_id[8]["worktree_id"] == "new-wt-2222"
    assert by_id[9]["worktree_id"] is None
    close_old = rt.handle({"contract_version": 1, "op": "close", "worktree_id": "old-wt-1111"})
    assert close_old["ok"] is False and close_old["error"]["code"] == "not-found"

    # Once backend recovers, attach_list clears the stale title and retires att-r1.
    fail_title[0] = False
    alist = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert alist["reaped_count"] == 1
    assert (8, "", backend.incarnation()) in backend.titles
    assert store.list_live(delete_dead=False)[1] == []


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_list_panes_snapshot_refreshes_leases_if_ledger_mutates_during_listing(
    tmp_path: Path,
    use_sqlite: bool,
) -> None:
    alive_pids = {9601, 9602}
    store = terminal_control.TerminalAttachmentStore(
        (tmp_path / "rev-race.sqlite3") if use_sqlite else None,
        pid_alive=lambda pid: pid in alive_pids,
    )
    mutated = [False]

    class _MutatingDuringReapBackend(_FakeDriverBackend):
        def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
            if title == "" and not mutated[0]:
                mutated[0] = True
                store.mark_released("att-before")
            super().set_tab_title(pane_id, title, expected_incarnation=expected_incarnation)

    backend = _MutatingDuringReapBackend()
    backend.panes = [
        TerminalPane(pane_id=8, tab_id=3, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=True, workspace="default"),
        TerminalPane(pane_id=9, tab_id=4, window_id=0, title="ssh.exe", tab_title="", cwd="", is_active=False, workspace="default"),
    ]
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-before",
        "worktree_id": "moved-wt-1234", "tab_title": "[host/lin] moved-wt-1234",
        "wrapper_pid": 9601, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True
    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-dead",
        "worktree_id": "dead-wt-9602", "tab_title": "[host/lin] dead-wt-9602",
        "wrapper_pid": 9602, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 9, "anchor_tab_id": 4,
    })["ok"] is True

    # Release of att-before occurs during dead-lease reaping (before list_panes);
    # rev_before captured before reap detects the mutation and refuses stale targeting.
    alive_pids.discard(9602)
    focus = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "moved-wt-1234"})
    assert focus["ok"] is False and focus["error"]["code"] == "not-found"


def test_refresh_failure_after_mid_list_mutation_propagates_and_decouples_title_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = terminal_control.TerminalAttachmentStore(tmp_path / "refresh-err.sqlite3", pid_alive=lambda _pid: True)
    fail_refresh = [False]
    orig_list_live = store.list_live

    def _flaky_list_live(*args: Any, **kwargs: Any) -> Any:
        if fail_refresh[0]:
            raise terminal_control.TerminalControlError("store unavailable during refresh", code="unavailable")
        return orig_list_live(*args, **kwargs)

    class _MutateAndBreakBackend(_FakeDriverBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
            store.mark_released("att-m1")
            fail_refresh[0] = True
            return super().list_panes(timeout_s=timeout_s)

    backend = _MutateAndBreakBackend()
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()
    assert rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-m1",
        "worktree_id": "mut-wt-1111", "tab_title": "[host/lin] mut-wt-1111",
        "wrapper_pid": 9701, "anchor_driver": "wezterm",
        "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True
    monkeypatch.setattr(store, "list_live", _flaky_list_live)
    res = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "mut-wt-1111"})
    assert res["ok"] is False and res["error"]["code"] == "unavailable"

    # Decoupled provenance: a sibling with explicit WT_ID still drops shared-title machine,
    # and an unleased sibling drops a mismatched title-derived worktree_id.
    att = terminal_control.TerminalAttachment(
        attachment_id="att-t", origin_env_id="h:lin", worktree_id="lease-wt-1111",
        machine="h", env="lin", tab_title="[h/lin] other-wt-2222", wrapper_pid=9702,
        anchor_driver="wezterm", anchor_incarnation="inc-1", anchor_pane_id=9, anchor_tab_id=3,
    )
    panes = [
        TerminalPane(
            pane_id=8, tab_id=3, window_id=0, title="pwsh", tab_title="[h/lin] other-wt-2222",
            cwd="", is_active=True, workspace="default",
            worktree_id="own-wt-8888", machine="h/lin",
            worktree_from_tab_title=False, machine_from_tab_title=True,
        ),
        TerminalPane(
            pane_id=10, tab_id=3, window_id=0, title="pwsh", tab_title="[h/lin] other-wt-2222",
            cwd="", is_active=False, workspace="default",
            worktree_id="other-wt-2222", machine="h/lin",
            worktree_from_tab_title=True, machine_from_tab_title=True,
        ),
        TerminalPane(
            pane_id=9, tab_id=3, window_id=0, title="ssh", tab_title="[h/lin] other-wt-2222",
            cwd="", is_active=False, workspace="default",
        ),
    ]
    enriched = terminal_control_attachments.enrich_panes_with_attachments(
        panes, [att], backend_name="wezterm", serving_incarnation="inc-1",
    )
    by_id = {p.pane_id: p for p in enriched}
    assert by_id[8].worktree_id == "own-wt-8888" and by_id[8].machine is None
    assert by_id[10].worktree_id is None and by_id[10].machine is None
    assert by_id[9].worktree_id == "lease-wt-1111"


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_preserves_tab_id_on_retry_rejects_full_store_and_out_of_range_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_sqlite: bool,
) -> None:
    store = terminal_control.TerminalAttachmentStore(
        (tmp_path / "bounds.sqlite3") if use_sqlite else None,
        pid_alive=lambda _pid: True,
    )
    backend = _FakeDriverBackend()
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    # 1. Out-of-range PID (> 2^31 - 1) is rejected before persisting.
    bad_pid = rt.handle({
        "contract_version": 1, "op": "attach_register", "worktree_id": "bad-pid-1",
        "wrapper_pid": 4294967296,
    })
    assert bad_pid["ok"] is False and bad_pid["error"]["code"] == "invalid-request"
    assert terminal_control_attachments.is_pid_alive(4294967296) is False

    # 2. Same-ID retry with unresolved anchor_tab_id=None preserves the previously recorded tab ID.
    first = store.register(terminal_control.TerminalAttachment(
        attachment_id="att-tab", origin_env_id="h:lin", worktree_id="tab-wt-1",
        machine="h", env="lin", tab_title="[h/lin] tab-wt-1", wrapper_pid=9801,
        anchor_driver="wezterm", anchor_incarnation="inc-1", anchor_pane_id=8, anchor_tab_id=3,
    ))
    assert first.anchor_tab_id == 3
    retried = store.register(terminal_control.TerminalAttachment(
        attachment_id="att-tab", origin_env_id="h:lin", worktree_id="tab-wt-1",
        machine="h", env="lin", tab_title="[h/lin] tab-wt-1 v2", wrapper_pid=9801,
        anchor_driver="wezterm", anchor_incarnation="inc-1", anchor_pane_id=8, anchor_tab_id=None,
    ))
    assert retried.anchor_tab_id == 3

    # 3. Store rejects new registrations atomically when at capacity instead of evicting existing leases.
    monkeypatch.setattr(terminal_control_attachments, "_MAX_ATTACHMENTS", 2)
    store.register(terminal_control.TerminalAttachment(
        attachment_id="att-second", origin_env_id="h:lin", worktree_id="tab-wt-2",
        machine="h", env="lin", tab_title="[h/lin] tab-wt-2", wrapper_pid=9802,
        anchor_driver="wezterm", anchor_incarnation="inc-1", anchor_pane_id=9, anchor_tab_id=4,
    ))
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        store.register(terminal_control.TerminalAttachment(
            attachment_id="att-third", origin_env_id="h:lin", worktree_id="tab-wt-3",
            machine="h", env="lin", tab_title="[h/lin] tab-wt-3", wrapper_pid=9803,
            anchor_driver="wezterm", anchor_incarnation="inc-1", anchor_pane_id=10, anchor_tab_id=5,
        ))
    assert exc_info.value.code == "unavailable"
    live, _ = store.list_live(delete_dead=False)
    assert {a.attachment_id for a in live} == {"att-tab", "att-second"}

    # 4. Capacity rejection on a same-pane replacement must NOT mutate the existing live titled lease.
    with pytest.raises(terminal_control.TerminalControlError) as same_pane_exc:
        store.register(terminal_control.TerminalAttachment(
            attachment_id="att-same-pane-full", origin_env_id="h:lin", worktree_id="tab-wt-4",
            machine="h", env="lin", tab_title="[h/lin] tab-wt-4", wrapper_pid=9804,
            anchor_driver="wezterm", anchor_incarnation="inc-1", anchor_pane_id=8, anchor_tab_id=3,
        ))
    assert same_pane_exc.value.code == "unavailable"
    live_after, pending_after = store.list_live(delete_dead=False)
    assert {a.attachment_id for a in live_after} == {"att-tab", "att-second"}
    assert pending_after == []

    # 5. Completed release (row fully deleted) during list_panes still suppresses its pre-release tab title.
    class _CompleteReleaseDuringListBackend(_FakeDriverBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
            store.release("att-comp")
            return [
                TerminalPane(
                    pane_id=8, tab_id=3, window_id=0, title="pwsh",
                    tab_title="[h/lin] comp-wt-1", cwd="", is_active=True, workspace="default",
                    worktree_id="comp-wt-1", machine="h/lin",
                    worktree_from_tab_title=True, machine_from_tab_title=True,
                ),
            ]

    monkeypatch.setattr(terminal_control_attachments, "_MAX_ATTACHMENTS", 10)
    c_backend = _CompleteReleaseDuringListBackend()
    c_rt = terminal_control.TerminalControlRuntime(backend=c_backend)
    c_rt._attachments = store
    c_rt.activate()
    assert c_rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-comp",
        "worktree_id": "comp-wt-1", "tab_title": "[h/lin] comp-wt-1",
        "wrapper_pid": 9805, "anchor_driver": "wezterm",
        "anchor_incarnation": c_backend.incarnation(), "anchor_pane_id": 8, "anchor_tab_id": 3,
    })["ok"] is True
    c_focus = c_rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "comp-wt-1"})
    assert c_focus["ok"] is False and c_focus["error"]["code"] == "not-found"


def test_untitled_release_preserves_title_inactive_driver_retains_cleanup_and_wezterm_defers_unknown_tab(
    tmp_path: Path,
) -> None:
    backend = _FakeDriverBackend()
    backend.panes = [
        TerminalPane(pane_id=8, tab_id=3, window_id=0, title="pwsh", tab_title="User Custom Title", cwd="", is_active=True, workspace="default"),
    ]
    store = terminal_control.TerminalAttachmentStore(tmp_path / "title-guards.sqlite3", pid_alive=lambda _pid: True)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt._attachments = store
    rt.activate()

    # 1. Untitled lease never mutates or clears the user's pre-existing tab title.
    reg_u = rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-u",
        "worktree_id": "untitled-wt-1", "wrapper_pid": 9901,
        "anchor_driver": "wezterm", "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8,
    })
    assert reg_u["ok"] is True and reg_u["title_applied"] is False
    rel_u = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-u"})
    assert rel_u["ok"] is True and rel_u["title_cleared"] is False
    assert backend.titles == []

    # 2. WezTerm lease without resolved anchor_tab_id defers nonempty title write.
    class _FailingListBackend(_FakeDriverBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
            raise terminal_control.TerminalControlError("list failed", code="command-failed")

    fail_rt = terminal_control.TerminalControlRuntime(backend=_FailingListBackend())
    fail_rt._attachments = store
    fail_rt.activate()
    reg_notab = fail_rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-notab",
        "worktree_id": "notab-wt-1", "tab_title": "[h/lin] notab-wt-1", "wrapper_pid": 9902,
        "anchor_driver": "wezterm", "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8,
    })
    assert reg_notab["ok"] is True and reg_notab["title_applied"] is False
    assert reg_notab["attachment"]["anchor_tab_id"] is None

    # 3. Titled WezTerm lease released while driver is `none` retains cleanup record until WezTerm returns.
    reg_w = rt.handle({
        "contract_version": 1, "op": "attach_register", "attachment_id": "att-w1",
        "worktree_id": "switch-wt-1", "tab_title": "[h/lin] switch-wt-1", "wrapper_pid": 9903,
        "anchor_driver": "wezterm", "anchor_incarnation": backend.incarnation(), "anchor_pane_id": 8,
    })
    assert reg_w["ok"] is True and reg_w["title_applied"] is True
    rt.set_backend(terminal_control.NullTerminalBackend())
    rel_inactive = rt.handle({"contract_version": 1, "op": "attach_release", "attachment_id": "att-w1"})
    assert rel_inactive["ok"] is True and rel_inactive["title_cleared"] is False
    assert [a.attachment_id for a in store.list_live(delete_dead=False)[1]] == ["att-w1"]
    rt.set_backend(backend)
    reaped = rt.handle({"contract_version": 1, "op": "attach_list"})
    assert reaped["reaped_count"] == 1
    assert backend.titles[-1] == (8, "", backend.incarnation())
