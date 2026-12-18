"""Unit and loopback control-plane tests for ``terminal-control-v1``."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any


def _make_mock_sock(path: Path) -> None:
    if os.path.lexists(path):
        path.unlink()
    if os.name == "nt":
        path.write_text("", encoding="utf-8")
        return
    af_unix = int(getattr(socket, "AF_UNIX"))
    srv = socket.socket(af_unix, socket.SOCK_STREAM)
    prev = os.getcwd()
    try:
        os.chdir(path.parent)
        srv.bind(path.name)
    finally:
        os.chdir(prev)
        srv.close()

import pytest

from agent_worktrees import (
    output,
    status_monitor_cutover,
    terminal_control,
    terminal_control_cli,
    worktrees_runtime,
)


class _FakeTerminalBackend:
    """In-memory TerminalBackend for runtime, control-server, and CLI tests."""

    def __init__(self, panes: list[terminal_control.TerminalPane] | None = None, *, incarnation_id: str | None = "fake-inc-1") -> None:
        self.panes: list[terminal_control.TerminalPane] = list(panes or [])
        self.available = True
        self._incarnation: str | None = incarnation_id
        self.focused: list[int] = []
        self.closed: list[int] = []
        self.titles: list[tuple[int, str]] = []
        self.opened: list[dict[str, Any]] = []
        self._next_pane_id = 100

    @property
    def name(self) -> str:
        return "fake-terminal"

    def is_available(self) -> bool:
        return self.available

    def executable_path(self) -> str | None:
        return "/fake/bin/terminal" if self.available else None

    def incarnation(self) -> str | None:
        return self._incarnation

    def list_panes(self, *, timeout_s: float | None = None) -> list[terminal_control.TerminalPane]:
        if not self.available:
            raise terminal_control.TerminalControlError("backend unavailable", code="backend-unavailable")
        return list(self.panes)

    def open_pane(
        self,
        *,
        argv: Any = None,
        cwd: str | None = None,
        window_id: int | None = None,
        new_window: bool = False,
        workspace: str | None = None,
        tab_title: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if not self.available:
            raise terminal_control.TerminalControlError("backend unavailable", code="backend-unavailable")
        pane_id = self._next_pane_id
        self._next_pane_id += 1
        win_id = 9 if new_window else (window_id if window_id is not None else 0)
        tab_id = pane_id + 1000
        self.opened.append({
            "pane_id": pane_id,
            "argv": list(argv) if argv is not None else None,
            "cwd": cwd,
            "window_id": win_id,
            "new_window": new_window,
            "workspace": workspace,
            "tab_title": tab_title,
            "timeout_s": timeout_s,
        })
        self.panes.append(
            terminal_control.TerminalPane(
                pane_id=pane_id,
                tab_id=tab_id,
                window_id=win_id,
                title=tab_title or "",
                tab_title=tab_title or "",
                cwd=cwd or "",
                is_active=True,
                workspace=workspace or "default",
                worktree_id=terminal_control.infer_worktree_id(tab_title=tab_title or "", cwd=cwd or ""),
                machine=terminal_control.infer_machine_tag(tab_title=tab_title or ""),
            )
        )
        return {
            "pane_id": pane_id,
            "tab_id": tab_id,
            "window_id": win_id,
            "title_applied": bool(tab_title),
            "_incarnation": self._incarnation,
        }

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        self.focused.append(pane_id)

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        self.closed.append(pane_id)
        self.panes = [p for p in self.panes if p.pane_id != pane_id]

    def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
        self.titles.append((pane_id, title))


def test_normalize_pane_cwd_and_inference() -> None:
    assert terminal_control.normalize_pane_cwd("file://HOST/C:/Data/Src/project%20a") == "C:/Data/Src/project a"
    assert terminal_control.normalize_pane_cwd("file://linux-host/home/dev/work") == "/home/dev/work"
    assert terminal_control.normalize_pane_cwd("  /tmp/plain  ") == "/tmp/plain"

    assert terminal_control.infer_worktree_id(
        tab_title="[WIN] calm-otter-1a2b +",
    ) == "calm-otter-1a2b"
    assert terminal_control.infer_worktree_id(
        title="wt-brisk-anvil-99fe",
    ) == "brisk-anvil-99fe"
    assert terminal_control.infer_worktree_id(
        cwd="file://HOST/C:/Data/Src/.worktrees/demo/quiet-fox-0a1b/sub",
    ) == "quiet-fox-0a1b"
    assert terminal_control.infer_worktree_id(
        tab_title="unrelated", user_vars={"WT_ID": "pinned-wt-1234"},
    ) == "pinned-wt-1234"
    assert terminal_control.infer_worktree_id(tab_title="bash", cwd="/home/dev") is None
    assert terminal_control.infer_machine_tag(tab_title="[LNX] calm-otter-1a2b") == "LNX"
    assert terminal_control.infer_machine_tag(tab_title="plain", user_vars={"WT_MACHINE": "node-b"}) == "node-b"


def test_discover_wezterm_binary_respects_override_and_env(tmp_path: Path) -> None:
    fake_bin = tmp_path / "wezterm.exe"
    fake_bin.write_text("stub", encoding="utf-8")

    assert terminal_control.discover_wezterm_binary(str(fake_bin)) == str(fake_bin)
    # Explicit nonexistent override must fail closed (never fall back to PATH).
    assert terminal_control.discover_wezterm_binary(
        str(tmp_path / "missing-wezterm"),
        which=lambda _: str(fake_bin),
    ) is None
    assert terminal_control.discover_wezterm_binary(
        None,
        which=lambda _: None,
        env={terminal_control.ENV_WEZTERM_BIN: str(fake_bin)},
    ) == str(fake_bin)
    assert terminal_control.discover_wezterm_binary(
        None,
        which=lambda name: str(fake_bin) if name == "wezterm" else None,
        env={},
    ) == str(fake_bin)


def test_wezterm_cli_backend_list_open_focus_close_and_headless_kwargs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    sock_file = wez_dir / "gui-sock-test"
    _make_mock_sock(sock_file)
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    list_payload = [
        {
            "pane_id": 7,
            "tab_id": 2,
            "window_id": 1,
            "title": "copilot",
            "tab_title": "[WIN] calm-otter-1a2b +",
            "cwd": "file://HOST/C:/src/.worktrees/demo/calm-otter-1a2b",
            "is_active": True,
            "workspace": "work",
        },
        {
            "pane_id": 12,
            "tab_id": 4,
            "window_id": 1,
            "title": "shell",
            "tab_title": "[LNX] crisp-fern-22cc",
            "cwd": "file://linux/home/dev",
            "is_active": False,
            "workspace": "work",
        },
    ]

    def fake_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), dict(kwargs)))
        assert kwargs.get("stdin") is subprocess.DEVNULL
        assert kwargs.get("capture_output") is True
        if argv[1:4] == ["cli", "--no-auto-start", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(list_payload), "")
        if argv[1:3] == ["cli", "spawn"]:
            return subprocess.CompletedProcess(argv, 0, "12\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=fake_runner)
    panes = backend.list_panes()
    assert calls[0][0] == [str(fake_bin), "cli", "--no-auto-start", "list", "--format", "json"]
    assert [p.pane_id for p in panes] == [7, 12]
    assert panes[0].worktree_id == "calm-otter-1a2b"
    assert panes[0].machine == "WIN"
    assert panes[0].cwd == "C:/src/.worktrees/demo/calm-otter-1a2b"

    opened = backend.open_pane(
        argv=["tmux", "attach-session", "-t", "=wt-crisp-fern-22cc"],
        cwd="/home/dev",
        new_window=True,
        workspace="work",
        tab_title="-leading-dash-title",
    )
    assert opened == {
        "pane_id": 12,
        "tab_id": 4,
        "window_id": 1,
        "title_applied": True,
        "_incarnation": backend.incarnation(),
    }
    # Discovered socket without WEZTERM_UNIX_SOCKET is explicitly exported on list_panes too
    assert calls[0][1]["env"]["WEZTERM_UNIX_SOCKET"] == str(sock_file.resolve())
    spawn_argv = calls[1][0]
    assert spawn_argv == [
        str(fake_bin),
        "cli",
        "spawn",
        "--new-window",
        "--workspace",
        "work",
        "--cwd",
        "/home/dev",
        "--",
        "tmux",
        "attach-session",
        "-t",
        "=wt-crisp-fern-22cc",
    ]
    title_argv = calls[2][0]
    assert title_argv == [
        str(fake_bin),
        "cli",
        "--no-auto-start",
        "set-tab-title",
        "--pane-id",
        "12",
        "--",
        "-leading-dash-title",
    ]

    backend.focus_pane(7)
    backend.close_pane(12)
    assert calls[-2][0] == [str(fake_bin), "cli", "--no-auto-start", "activate-pane", "--pane-id", "7"]
    assert calls[-1][0] == [str(fake_bin), "cli", "--no-auto-start", "kill-pane", "--pane-id", "12"]


def test_wezterm_cli_backend_error_modes(tmp_path: Path) -> None:
    missing = terminal_control.WezTermCliBackend(executable=str(tmp_path / "missing"))
    assert missing.is_available() is False
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        missing.list_panes()
    assert exc_info.value.code == "backend-unavailable"

    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    def timeout_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, timeout=1.0)

    timed_out = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=timeout_runner)
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        timed_out.focus_pane(1)
    assert exc_info.value.code == "timeout"

    def fail_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "mux server not running")

    failed = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=fail_runner)
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        failed.list_panes()
    assert exc_info.value.code == "command-failed"
    assert "mux server not running" in str(exc_info.value)


def test_runtime_ops_validation_and_ambiguous_worktree_rejection() -> None:
    pane_a = terminal_control.TerminalPane(
        pane_id=1, tab_id=10, window_id=0, title="a", tab_title="[WIN] solo-wt-1111",
        cwd="", is_active=True, workspace="main", worktree_id="solo-wt-1111", machine="WIN",
    )
    pane_dup1 = terminal_control.TerminalPane(
        pane_id=2, tab_id=11, window_id=0, title="d1", tab_title="[WIN] dup-wt-2222",
        cwd="", is_active=False, workspace="main", worktree_id="dup-wt-2222", machine="WIN",
    )
    pane_dup2 = terminal_control.TerminalPane(
        pane_id=3, tab_id=12, window_id=0, title="d2", tab_title="[WIN] dup-wt-2222",
        cwd="", is_active=False, workspace="main", worktree_id="dup-wt-2222", machine="WIN",
    )
    backend = _FakeTerminalBackend([pane_a, pane_dup1, pane_dup2])
    runtime = terminal_control.TerminalControlRuntime(backend=backend)

    # Closed before activate -> unavailable
    closed_res = runtime.handle({"contract_version": 1, "op": "list"})
    assert closed_res["ok"] is False
    assert closed_res["error"]["code"] == "unavailable"

    runtime.activate()

    cap = runtime.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["capability"] == "terminal-control-v1"
    assert cap["backend"] == "fake-terminal"
    assert cap["available"] is True

    listed = runtime.handle({"contract_version": 1, "op": "list", "worktree_id": "solo-wt-1111"})
    assert listed["ok"] is True
    assert [p["pane_id"] for p in listed["panes"]] == [1]

    # Unambiguous focus by worktree_id succeeds
    focused = runtime.handle({"contract_version": 1, "op": "focus", "worktree_id": "solo-wt-1111"})
    assert focused["ok"] is True
    assert focused["pane_id"] == 1
    assert backend.focused == [1]

    # Ambiguous worktree_id fails closed
    ambig = runtime.handle({"contract_version": 1, "op": "close", "worktree_id": "dup-wt-2222"})
    assert ambig["ok"] is False
    assert ambig["error"]["code"] == "ambiguous-target"
    assert backend.closed == []

    # Missing worktree_id -> not-found
    missing = runtime.handle({"contract_version": 1, "op": "focus", "worktree_id": "none-wt-9999"})
    assert missing["ok"] is False
    assert missing["error"]["code"] == "not-found"

    # Strict validation rejects booleans as ints, extra keys, both targets, multiline titles
    assert runtime.handle({"contract_version": 1, "op": "focus", "pane_id": True})["error"]["code"] == "invalid-request"
    assert runtime.handle({"contract_version": 1, "op": "focus", "pane_id": 1, "worktree_id": "solo-wt-1111"})["error"]["code"] == "invalid-request"
    assert runtime.handle({"contract_version": 1, "op": "set_title", "pane_id": 1, "title": "bad\nline"})["error"]["code"] == "invalid-request"
    assert runtime.handle({"contract_version": 1, "op": "open", "workspace": "w"})["error"]["code"] == "invalid-request"
    assert runtime.handle({"contract_version": 1, "op": "open", "argv": [""]})["error"]["code"] == "invalid-request"

    # Open + set_title + close happy path
    opened = runtime.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["psmux", "attach-session", "-t", "=wt-new-wt-3333"],
        "tab_title": "[WIN] new-wt-3333 +",
    })
    assert opened["ok"] is True
    new_id = opened["pane_id"]
    titled = runtime.handle({"contract_version": 1, "op": "set_title", "pane_id": new_id, "title": "[WIN] new-wt-3333 ok"})
    assert titled["ok"] is True
    closed = runtime.handle({"contract_version": 1, "op": "close", "pane_id": new_id})
    assert closed["ok"] is True
    assert backend.closed == [new_id]


def test_control_server_loopback_roundtrip_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = worktrees_runtime.WorktreesRuntime(tmp_path / "worktrees.sqlite3")
    fake_backend = _FakeTerminalBackend([
        terminal_control.TerminalPane(
            pane_id=42, tab_id=7, window_id=0, title="shell", tab_title="[WIN] test-wt-4242 +",
            cwd="/tmp", is_active=True, workspace="default", worktree_id="test-wt-4242", machine="WIN",
        )
    ])
    runtime.terminal_control.set_backend(fake_backend)
    runtime.activate()

    assert "terminal-control-v1" in runtime.health()["capabilities"]

    token = "test-control-token-1234"
    (tmp_path / "status-monitor-control.token").write_text(token, encoding="utf-8")

    def dispatch(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "health":
            return runtime.health()
        if action == "terminal-control":
            return runtime.agenda_handle(action, payload)
        return {"ok": False, "error": f"unsupported {action}"}

    server = status_monitor_cutover.ControlServer(dispatch, token=token)
    server.start()
    try:
        from zdd import routing

        routing.publish_active(
            tmp_path / "status-monitor-routing",
            bind="127.0.0.1",
            port=server.port,
            pid=os.getpid(),
            version=None,
            demote_existing=True,
        )

        # Malformed frame returns structured error without crashing server
        with socket.create_connection(("127.0.0.1", server.port), timeout=2.0) as sock:
            bad = json.dumps({"version": 1, "token": token, "action": "terminal-control", "payload": {}, "extra": 1}).encode() + b"\n"
            sock.sendall(bad)
            raw_err = sock.recv(4096)
        parsed_err = json.loads(raw_err.decode("utf-8"))
        assert parsed_err["result"]["ok"] is False
        assert parsed_err["result"]["error"]["code"] == "invalid-request"

        # Valid call_terminal_control roundtrip
        listed = terminal_control.call_terminal_control({"op": "list"}, runtime_home=tmp_path)
        assert listed["ok"] is True
        assert [p["pane_id"] for p in listed["panes"]] == [42]

        # CLI routes through call_terminal_control cleanly
        emitted: list[str] = []
        monkeypatch.setattr(output, "write_real_stdout", emitted.append)
        monkeypatch.setattr(
            terminal_control,
            "call_terminal_control",
            lambda payload, **kw: runtime.agenda_handle("terminal-control", {"contract_version": 1, **payload}),
        )
        rc = terminal_control_cli.run_terminal_control(["--json", "list", "--worktree-id", "test-wt-4242"])
        assert rc == 0
        out = json.loads(emitted.pop())
        assert out["ok"] is True
        assert out["panes"][0]["pane_id"] == 42

        rc_focus = terminal_control_cli.run_terminal_control(["--json", "focus", "--worktree-id", "test-wt-4242"])
        assert rc_focus == 0
        out_focus = json.loads(emitted.pop())
        assert out_focus["ok"] is True
        assert fake_backend.focused == [42]

        rc_open = terminal_control_cli.run_terminal_control([
            "--json", "open", "--tab-title", "[WIN] demo-wt-abcd", "--", "psmux", "attach",
        ])
        assert rc_open == 0
        out_open = json.loads(emitted.pop())
        assert out_open["ok"] is True
        assert fake_backend.opened[-1]["argv"] == ["psmux", "attach"]
    finally:
        server.close()
        runtime.shutdown()


def test_review_regressions_election_empty_args_association_coalescing_and_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    # 1. Election gate refuses terminal mutations after owner is superseded
    elected = {"ok": True}
    backend = _FakeTerminalBackend([
        terminal_control.TerminalPane(
            pane_id=10, tab_id=1, window_id=0, title="shell", tab_title="shell",
            cwd="/tmp", is_active=True, workspace="main", worktree_id=None, machine=None,
        )
    ])
    runtime = terminal_control.TerminalControlRuntime(
        backend=backend,
        admitted=lambda: elected["ok"],
    )
    runtime.activate()

    # 2. Empty arguments after executable are accepted; empty executable still rejected
    #    Custom tab_title without worktree_id is rejected fail-closed; ID-bearing title succeeds
    bad_combo = runtime.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "tab_title": "shell",
        "cwd": "/tmp",
        "worktree_id": "calm-otter-1a2b",
    })
    assert bad_combo["ok"] is False
    assert bad_combo["error"]["code"] == "invalid-request"

    res_empty_arg = runtime.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["git", "commit", "--allow-empty-message", "-m", ""],
        "tab_title": "[WIN] calm-otter-1a2b",
        "cwd": "/tmp",
        "worktree_id": "calm-otter-1a2b",
    })
    assert res_empty_arg["ok"] is True
    assert backend.opened[-1]["argv"] == ["git", "commit", "--allow-empty-message", "-m", ""]
    assert runtime.handle({"contract_version": 1, "op": "open", "argv": ["", "arg"]})["error"]["code"] == "invalid-request"

    # 3. Addressable worktree_id survives through live pane metadata
    listed = runtime.handle({"contract_version": 1, "op": "list", "worktree_id": "calm-otter-1a2b"})
    assert listed["ok"] is True
    assert [p["pane_id"] for p in listed["panes"]] == [res_empty_arg["pane_id"]]
    focused = runtime.handle({"contract_version": 1, "op": "focus", "worktree_id": "calm-otter-1a2b"})
    assert focused["ok"] is True
    assert backend.focused == [res_empty_arg["pane_id"]]

    # 4. Operation-key coalescing (lost reply retry + concurrent same-key + distinct key)
    started = threading.Event()
    release = threading.Event()
    slow_calls = {"count": 0}

    class _CoalescingBackend(_FakeTerminalBackend):
        def open_pane(self, **kwargs: Any) -> dict[str, Any]:
            slow_calls["count"] += 1
            started.set()
            release.wait(timeout=2.0)
            return super().open_pane(**kwargs)

    c_backend = _CoalescingBackend()
    c_runtime = terminal_control.TerminalControlRuntime(backend=c_backend)
    c_runtime.activate()
    results: list[dict[str, Any]] = []

    def _worker() -> None:
        results.append(c_runtime.handle({
            "contract_version": 1,
            "op": "open",
            "argv": ["echo", "hi"],
            "operation_key": "op-key-1",
        }))

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    assert started.wait(timeout=2.0)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert slow_calls["count"] == 1
    assert len(results) == 2
    assert results[0]["pane_id"] == results[1]["pane_id"]
    assert sorted(bool(r.get("replayed")) for r in results) == [False, True]

    # Sequential retry after reply loss reuses cached receipt
    replayed = c_runtime.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "hi"],
        "operation_key": "op-key-1",
    })
    assert replayed["pane_id"] == results[0]["pane_id"]
    assert replayed["replayed"] is True
    assert slow_calls["count"] == 1

    # Distinct key opens a distinct pane
    distinct = c_runtime.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "hi"],
        "operation_key": "op-key-2",
    })
    assert distinct["pane_id"] != results[0]["pane_id"]
    assert slow_calls["count"] == 2

    # Flipping election blocks backend mutations immediately without holding lock
    elected["ok"] = False
    open_count_before = len(backend.opened)
    close_count_before = len(backend.closed)
    assert runtime.handle({"contract_version": 1, "op": "open", "argv": ["echo"]})["error"]["code"] == "unavailable"
    assert runtime.handle({"contract_version": 1, "op": "close", "pane_id": 10})["error"]["code"] == "unavailable"
    assert len(backend.opened) == open_count_before
    assert len(backend.closed) == close_count_before

    # 5. Cumulative stage budget preserves created pane_id when optional work runs out of budget
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")
    stage_calls: list[list[str]] = []

    def slow_spawn_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        stage_calls.append(list(argv))
        if argv[1:4] == ["cli", "--no-auto-start", "spawn"]:
            time.sleep(0.22)
            return subprocess.CompletedProcess(argv, 0, "88\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    budget_sock_dir = tmp_path / "budget-xdg" / "wezterm"
    budget_sock_dir.mkdir(parents=True)
    _make_mock_sock(budget_sock_dir / "gui-sock-budget")
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "budget-xdg"))
    budget_backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=slow_spawn_runner)
    opened_budget = budget_backend.open_pane(argv=["echo"], tab_title="late", timeout_s=0.25)
    assert opened_budget["pane_id"] == 88
    assert opened_budget["title_applied"] is False
    assert "budget" in str(opened_budget.get("title_error") or "")
    assert len(stage_calls) == 1


def test_review_round2_persistence_concurrency_timeout_reconcile_legacy_and_main_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import __main__ as main_mod, invocation_project, project_routing

    # 1. Atomic cross-runtime SQLite claim_open prevents duplicate spawns across overlapping generations
    state_file = tmp_path / "terminal-control-state.sqlite3"
    shared_backend = _FakeTerminalBackend(incarnation_id="mux-inc-1")
    rt1 = terminal_control.TerminalControlRuntime(backend=shared_backend, state_path=state_file)
    rt1.activate()
    rt2 = terminal_control.TerminalControlRuntime(backend=shared_backend, state_path=state_file)
    rt2.activate()

    opened1 = rt1.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "hi"],
        "worktree_id": "persist-wt-77aa",
        "operation_key": "persist-key-1",
    })
    assert opened1["ok"] is True
    created_pane_id = opened1["pane_id"]

    # Second runtime replays the persisted receipt even after the pane title is renamed
    shared_backend.panes = [
        terminal_control.TerminalPane(
            pane_id=p.pane_id, tab_id=p.tab_id, window_id=p.window_id,
            title="renamed", tab_title="renamed", cwd=p.cwd,
            is_active=p.is_active, workspace=p.workspace, worktree_id=None, machine=None,
        )
        for p in shared_backend.panes
    ]
    replayed = rt2.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "hi"],
        "worktree_id": "persist-wt-77aa",
        "operation_key": "persist-key-1",
    })
    assert replayed["ok"] is True
    assert replayed["pane_id"] == created_pane_id
    assert replayed["replayed"] is True
    assert len(shared_backend.opened) == 1

    # After mux restart (incarnation change) OR unobservable mux identity (None), stale receipt is rejected
    for new_inc in ("mux-inc-2", None):
        shared_backend._incarnation = new_inc
        stale_replay = rt2.handle({
            "contract_version": 1,
            "op": "open",
            "argv": ["echo", "hi"],
            "worktree_id": "persist-wt-77aa",
            "operation_key": "persist-key-1",
        })
        assert stale_replay["ok"] is False
        assert stale_replay["error"]["code"] == "stale-receipt"
    shared_backend._incarnation = "mux-inc-1"

    # Relative --cwd on CLI is resolved to an absolute client path before dispatch
    rel_payload = terminal_control_cli._build_payload(
        terminal_control_cli._build_parser().parse_args(["open", "--cwd", ".", "--", "echo"])
    )
    assert Path(rel_payload["cwd"]).is_absolute()

    # Custom title without worktree_id is rejected even when cwd encodes worktree_id
    bad_title_with_cwd = rt1.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "tab_title": "shell",
        "cwd": "/src/.worktrees/demo/persist-wt-77aa",
        "worktree_id": "persist-wt-77aa",
    })
    assert bad_title_with_cwd["ok"] is False
    assert bad_title_with_cwd["error"]["code"] == "invalid-request"

    # 2. Pre-effect admission failure clears pending claim so a later valid owner can retry
    allow_rt = {"ok": False}
    rt_gated = terminal_control.TerminalControlRuntime(
        backend=shared_backend,
        state_path=state_file,
        admitted=lambda: allow_rt["ok"],
    )
    rt_gated.activate()
    refused = rt_gated.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "operation_key": "clear-on-refusal",
    })
    assert refused["ok"] is False
    assert refused["error"]["code"] == "unavailable"
    allow_rt["ok"] = True
    retried = rt_gated.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "operation_key": "clear-on-refusal",
    })
    assert retried["ok"] is True

    # 3. Post-timeout spawn fails closed with outcome-unknown (never guesses or duplicates)
    class _TimeoutAfterCreateBackend(_FakeTerminalBackend):
        def open_pane(self, **kwargs: Any) -> dict[str, Any]:
            super().open_pane(**kwargs)
            raise terminal_control.TerminalControlError("timed out after spawn", code="timeout")

    to_backend = _TimeoutAfterCreateBackend()
    to_rt = terminal_control.TerminalControlRuntime(backend=to_backend, state_path=state_file)
    to_rt.activate()
    first_to = to_rt.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "operation_key": "to-key-1",
    })
    assert first_to["error"]["code"] == "timeout"
    retry_to = to_rt.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "operation_key": "to-key-1",
    })
    assert retry_to["ok"] is False
    assert retry_to["error"]["code"] == "outcome-unknown"
    assert len(to_backend.opened) == 1

    # 3b. Unwritable receipt store fails keyed opens closed with unavailable
    bad_store_path = tmp_path / "dir-as-db"
    bad_store_path.mkdir()
    bad_rt = terminal_control.TerminalControlRuntime(backend=shared_backend, state_path=bad_store_path)
    bad_rt.activate()
    bad_open = bad_rt.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo"],
        "operation_key": "cannot-persist",
    })
    assert bad_open["ok"] is False
    assert bad_open["error"]["code"] == "unavailable"

    # 4. --direct + --operation-key fails closed
    emitted: list[str] = []
    monkeypatch.setattr(output, "write_real_stdout", emitted.append)
    rc_bad = terminal_control_cli.run_terminal_control([
        "--direct", "--json", "open", "--operation-key", "k1", "--", "echo",
    ])
    assert rc_bad == 2
    assert json.loads(emitted.pop())["error"]["code"] == "invalid-request"

    # 5. Legacy monitor without terminal-control-v1 returns capability-unavailable,
    #    and timeout=120.0 caps server timeout_s <= 60.0
    token = "tok-cap-check"
    (tmp_path / "status-monitor-control.token").write_text(token, encoding="utf-8")
    seen_payloads: list[dict[str, Any]] = []
    legacy_caps = {"caps": ["worktrees-read-v1"]}

    def dispatch(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "health":
            return {"capabilities": list(legacy_caps["caps"])}
        seen_payloads.append(dict(payload))
        return {"ok": True, "contract_version": 1, "pane_id": 1}

    server = status_monitor_cutover.ControlServer(dispatch, token=token)
    server.start()
    try:
        from zdd import routing

        routing.publish_active(
            tmp_path / "status-monitor-routing",
            bind="127.0.0.1",
            port=server.port,
            pid=os.getpid(),
            version=None,
            demote_existing=True,
        )
        legacy_res = terminal_control.call_terminal_control({"op": "list"}, runtime_home=tmp_path)
        assert legacy_res["ok"] is False
        assert legacy_res["error"]["code"] == "capability-unavailable"

        legacy_caps["caps"].append("terminal-control-v1")
        ok_res = terminal_control.call_terminal_control(
            {"op": "open", "argv": ["echo"]},
            runtime_home=tmp_path,
            timeout=120.0,
        )
        assert ok_res["ok"] is True
        assert seen_payloads[-1]["timeout_s"] <= 60.0
    finally:
        server.close()

    # 6. Outer main() routes terminal without a project and preserves -p after --
    assert "terminal" in project_routing._NO_PROJECT_COMMANDS
    extracted, proj = invocation_project._extract_project_flag(
        ["terminal", "open", "--", "ssh", "-p", "2222", "host"]
    )
    assert proj is None
    assert extracted == ["terminal", "open", "--", "ssh", "-p", "2222", "host"]

    captured_calls: list[dict[str, Any]] = []

    def _capture_call(payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        captured_calls.append(payload)
        return {"ok": True, "pane_id": 9, "tab_id": 1, "window_id": 0}

    monkeypatch.setattr(terminal_control, "call_terminal_control", _capture_call)
    monkeypatch.setattr(main_mod, "_safe_cwd", lambda: tmp_path)
    monkeypatch.setattr(main_mod, "_resolve_active_project", lambda _override: (None, None))
    rc_main = main_mod.main(["terminal", "--json", "open", "--", "ssh", "-p", "2222", "host"])
    assert rc_main == 0
    assert captured_calls[-1]["argv"] == ["ssh", "-p", "2222", "host"]


def test_review_round3_keyed_close_knowledge_sibling_and_incarnation_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_file = tmp_path / "terminal-control-state.sqlite3"
    backend = _FakeTerminalBackend(incarnation_id="mux-inc-1")
    rt1 = terminal_control.TerminalControlRuntime(backend=backend, state_path=state_file)
    rt1.activate()
    rt2 = terminal_control.TerminalControlRuntime(backend=backend, state_path=state_file)
    rt2.activate()

    # 1. Keyed close survives lost-reply retry after replacement pane opens for same worktree_id
    open1 = rt1.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "first"],
        "worktree_id": "calm-otter-1a2b",
    })
    assert open1["ok"] is True
    first_pane = open1["pane_id"]

    closed1 = rt1.handle({
        "contract_version": 1,
        "op": "close",
        "worktree_id": "calm-otter-1a2b",
        "operation_key": "close-key-1",
    })
    assert closed1["ok"] is True
    assert closed1["pane_id"] == first_pane
    assert closed1["replayed"] is False

    # Replacement pane opens for the same worktree before the caller retries the lost close reply
    open2 = rt1.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "replacement"],
        "worktree_id": "calm-otter-1a2b",
    })
    assert open2["ok"] is True
    replacement_pane = open2["pane_id"]
    assert replacement_pane != first_pane

    replayed_close = rt2.handle({
        "contract_version": 1,
        "op": "close",
        "worktree_id": "calm-otter-1a2b",
        "operation_key": "close-key-1",
    })
    assert replayed_close["ok"] is True
    assert replayed_close["pane_id"] == first_pane
    assert replayed_close["replayed"] is True
    assert [p.pane_id for p in backend.list_panes()] == [replacement_pane]
    assert backend.closed == [first_pane]

    # Reusing the same close operation_key with a different target is rejected
    wrong_target = rt2.handle({
        "contract_version": 1,
        "op": "close",
        "worktree_id": "other-wt-9999",
        "operation_key": "close-key-1",
    })
    assert wrong_target["ok"] is False
    assert wrong_target["error"]["code"] == "invalid-request"

    # Timed-out close persists outcome-unknown so retry never kills a replacement pane
    class _TimeoutCloseBackend(_FakeTerminalBackend):
        def close_pane(
            self,
            pane_id: int,
            *,
            timeout_s: float | None = None,
            expected_incarnation: str | None = None,
        ) -> None:
            super().close_pane(pane_id, timeout_s=timeout_s, expected_incarnation=expected_incarnation)
            raise terminal_control.TerminalControlError("close timed out", code="timeout")

    to_backend = _TimeoutCloseBackend()
    to_rt = terminal_control.TerminalControlRuntime(backend=to_backend, state_path=state_file)
    to_rt.activate()
    p_orig = to_rt.handle({"contract_version": 1, "op": "open", "argv": ["echo"], "worktree_id": "to-wt-1111"})["pane_id"]
    err1 = to_rt.handle({
        "contract_version": 1, "op": "close", "worktree_id": "to-wt-1111", "operation_key": "close-to-1",
    })
    assert err1["ok"] is False
    assert err1["error"]["code"] == "timeout"
    p_new = to_rt.handle({"contract_version": 1, "op": "open", "argv": ["echo"], "worktree_id": "to-wt-1111"})["pane_id"]
    err2 = to_rt.handle({
        "contract_version": 1, "op": "close", "worktree_id": "to-wt-1111", "operation_key": "close-to-1",
    })
    assert err2["ok"] is False
    assert err2["error"]["code"] == "outcome-unknown"
    assert [p.pane_id for p in to_backend.list_panes()] == [p_new]
    assert to_backend.closed == [p_orig]

    # CLI --direct rejects close --operation-key
    emitted: list[str] = []
    monkeypatch.setattr(output, "write_real_stdout", emitted.append)
    rc_direct_close = terminal_control_cli.run_terminal_control([
        "--direct", "--json", "close", "--worktree-id", "calm-otter-1a2b", "--operation-key", "ck",
    ])
    assert rc_direct_close == 2
    assert json.loads(emitted.pop())["error"]["code"] == "invalid-request"

    # 2. Knowledge-sibling -k suffix is preserved and never collides with parent worktree_id
    assert terminal_control.infer_worktree_id(
        tab_title="[WIN] calm-otter-1a2b-k",
        cwd="/src/.worktrees/kb/calm-otter-1a2b-k",
    ) == "calm-otter-1a2b-k"
    assert terminal_control.infer_worktree_id(
        tab_title="[WIN] calm-otter-1a2b",
    ) == "calm-otter-1a2b"

    sib_backend = _FakeTerminalBackend()
    sib_backend.panes = [
        terminal_control.TerminalPane(
            pane_id=20, tab_id=20, window_id=0, title="pwsh",
            tab_title="[WIN] calm-otter-1a2b-k", cwd="/src/.worktrees/kb/calm-otter-1a2b-k",
            is_active=False, workspace="default",
            worktree_id=terminal_control.infer_worktree_id(
                tab_title="[WIN] calm-otter-1a2b-k", cwd="/src/.worktrees/kb/calm-otter-1a2b-k",
            ),
            machine="WIN",
        ),
    ]
    sib_rt = terminal_control.TerminalControlRuntime(backend=sib_backend)
    sib_rt.activate()

    # Closing parent when only -k sibling exists must return not-found and spare sibling
    parent_missing = sib_rt.handle({"contract_version": 1, "op": "close", "worktree_id": "calm-otter-1a2b"})
    assert parent_missing["ok"] is False
    assert parent_missing["error"]["code"] == "not-found"
    assert sib_backend.closed == []

    # When both parent and -k sibling exist, closing parent targets ONLY parent (no ambiguity)
    sib_backend.panes.append(
        terminal_control.TerminalPane(
            pane_id=21, tab_id=21, window_id=0, title="pwsh",
            tab_title="[WIN] calm-otter-1a2b", cwd="/src/.worktrees/demo/calm-otter-1a2b",
            is_active=True, workspace="default",
            worktree_id=terminal_control.infer_worktree_id(
                tab_title="[WIN] calm-otter-1a2b", cwd="/src/.worktrees/demo/calm-otter-1a2b",
            ),
            machine="WIN",
        ),
    )
    close_parent = sib_rt.handle({"contract_version": 1, "op": "close", "worktree_id": "calm-otter-1a2b"})
    assert close_parent["ok"] is True
    assert close_parent["pane_id"] == 21
    assert [p.pane_id for p in sib_backend.list_panes()] == [20]

    # 3. WezTermCliBackend.incarnation() returns the exact same identity with or without WEZTERM_UNIX_SOCKET
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    sock_file = wez_dir / "gui-sock-4242"
    _make_mock_sock(sock_file)
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    def _inc_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:4] == ["cli", "--no-auto-start", "spawn"]:
            return subprocess.CompletedProcess(argv, 0, "55\n", "")
        if "list" in argv:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps([{"pane_id": 55, "tab_id": 5, "window_id": 0, "title": "sh", "tab_title": "sh"}]), "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    wez_backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=_inc_runner)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(sock_file))
    inc_from_env = wez_backend.incarnation()
    assert inc_from_env is not None

    rt_env = terminal_control.TerminalControlRuntime(backend=wez_backend, state_path=state_file)
    rt_env.activate()
    opened_env = rt_env.handle({
        "contract_version": 1, "op": "open", "argv": ["echo", "env"], "operation_key": "inc-parity-1",
    })
    assert opened_env["ok"] is True
    assert opened_env["pane_id"] == 55

    # Replacement monitor starts without WEZTERM_UNIX_SOCKET and discovers socket from XDG_RUNTIME_DIR
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    inc_from_dir = wez_backend.incarnation()
    assert inc_from_dir == inc_from_env

    rt_dir = terminal_control.TerminalControlRuntime(backend=wez_backend, state_path=state_file)
    rt_dir.activate()
    replayed_dir = rt_dir.handle({
        "contract_version": 1, "op": "open", "argv": ["echo", "env"], "operation_key": "inc-parity-1",
    })
    assert replayed_dir["ok"] is True
    assert replayed_dir["pane_id"] == 55
    assert replayed_dir["replayed"] is True


def test_wezterm_socket_discovery_ignores_txt_logs_and_preserves_native_sock_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    wez_dir = fake_home / ".local" / "share" / "wezterm"
    wez_dir.mkdir(parents=True)
    # Realistic Windows ~/.local/share/wezterm/ layout: log files alongside standalone 'sock'.
    (wez_dir / "log").write_text("", encoding="utf-8")
    (wez_dir / "wezterm-mux-server.exe-log-47044.txt").write_text("log line\n", encoding="utf-8")
    (wez_dir / "wezterm.exe-log-44308.txt").write_text("cli log\n", encoding="utf-8")
    (wez_dir / "gui-sock-dir").mkdir()
    _make_mock_sock(wez_dir / "sock")

    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    backend = terminal_control.WezTermCliBackend()
    # Must never select .txt/.log files or override native WezTerm domain/sock selection.
    assert backend._discover_candidate_sockets() == []
    assert backend._build_subprocess_env() == (None, None)

    # Named primary sockets (gui-sock-*, wezterm-mux-dev) are still discovered cleanly.
    gui_sock = wez_dir / "gui-sock-9999"
    _make_mock_sock(gui_sock)
    assert backend._discover_candidate_sockets() == [gui_sock]
    selected_gui, _, _ = backend._select_socket()
    assert selected_gui == gui_sock

    # On POSIX, a regular file named gui-sock-* in XDG_RUNTIME_DIR must not hide a real fallback socket.
    if os.name != "nt":
        xdg_wez = tmp_path / "xdg" / "wezterm"
        xdg_wez.mkdir(parents=True)
        (xdg_wez / "gui-sock-fake").write_text("not-a-socket", encoding="utf-8")
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
        assert backend._discover_candidate_sockets() == [gui_sock]
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    # Configured wezterm-mux-dev socket is accepted while .txt/.log siblings remain excluded.
    gui_sock.unlink()
    mux_dev = wez_dir / "wezterm-mux-dev"
    _make_mock_sock(mux_dev)
    assert backend._discover_candidate_sockets() == [mux_dev]


def test_wezterm_strips_inherited_nested_mux_env_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wezterm cli calls strip inherited TMUX/PSMUX_* vars so spawned attach tabs never refuse nesting."""
    fake_bin = tmp_path / ("wezterm.exe" if os.name == "nt" else "wezterm")
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setenv("TMUX", "/tmp/psmux-1/default,100,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "wt-demo-1111")
    monkeypatch.setenv("PSMUX_TARGET_SESSION", "wt-demo-1111")
    monkeypatch.setenv("PSMUX_CLAUDE_TEAMMATE_MODE", "tmux")
    monkeypatch.setenv("KEEP_CUSTOM_VAR", "preserved")
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)

    seen_envs: list[dict[str, str] | None] = []

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=_runner)
    monkeypatch.setattr(backend, "_discover_candidate_sockets", lambda: [])
    assert backend.list_panes() == []
    assert len(seen_envs) == 1
    env = seen_envs[0]
    assert env is not None
    assert env.get("KEEP_CUSTOM_VAR") == "preserved"
    for key in ("TMUX", "TMUX_PANE", "PSMUX_SESSION", "PSMUX_TARGET_SESSION", "PSMUX_CLAUDE_TEAMMATE_MODE"):
        assert key not in env


def test_wezterm_cold_launch_spawns_visible_gui_and_recovers_past_dead_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """open_pane(new_window=True) launches sibling wezterm-gui detached past dead sockets instead of mux-server."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli_bin = bin_dir / ("wezterm.exe" if os.name == "nt" else "wezterm")
    gui_bin = bin_dir / ("wezterm-gui.exe" if os.name == "nt" else "wezterm-gui")
    cli_bin.write_text("", encoding="utf-8")
    gui_bin.write_text("", encoding="utf-8")

    wez_dir = tmp_path / ".local" / "share" / "wezterm"
    wez_dir.mkdir(parents=True)
    dead_sock = wez_dir / "gui-sock-47632"
    _make_mock_sock(dead_sock)

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    monkeypatch.setenv("PSMUX_SESSION", "wt-parent-9999")
    monkeypatch.setenv("TMUX", "/tmp/psmux-9/default,1,0")

    gui_launches: list[tuple[list[str], dict[str, Any]]] = []
    live_sock = wez_dir / "gui-sock-54321"

    class _FakeGuiProc:
        pid = 54321

        def poll(self) -> int | None:
            return None

    def _fake_gui_spawner(argv: list[str], **kwargs: Any) -> _FakeGuiProc:
        gui_launches.append((list(argv), dict(kwargs)))
        _make_mock_sock(live_sock)
        return _FakeGuiProc()

    cli_calls: list[tuple[list[str], str | None]] = []
    live_connect_attempts = 0
    expect_cold_spawn = [True]

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal live_connect_attempts
        env = kwargs.get("env") or {}
        sock = env.get("WEZTERM_UNIX_SOCKET")
        cli_calls.append((list(argv), sock))
        if sock and Path(sock).name == dead_sock.name:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=f"failed to connect to Socket({dead_sock}): connection refused",
            )
        if "spawn" in argv:
            live_connect_attempts += 1
            if expect_cold_spawn[0] and live_connect_attempts == 1:
                # Simulate brief race between gui-sock creation and listen().
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="failed to connect to Socket: connection refused",
                )
            if expect_cold_spawn[0]:
                assert "--new-window" not in argv
                assert "--no-auto-start" in argv
            assert "PSMUX_SESSION" not in env
            assert "TMUX" not in env
            return subprocess.CompletedProcess(argv, 0, stdout="12\n", stderr="")
        if "list" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout='[{"pane_id": 12, "tab_id": 12, "window_id": 0, "title": "psmux"}]', stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_runner,
        gui_spawner=_fake_gui_spawner,
        timeout_s=5.0,
    )
    res = backend.open_pane(
        argv=["psmux", "attach-session", "-t", "wt-demo-1234"],
        new_window=True,
        tab_title="[dev/win] demo-1234",
        timeout_s=5.0,
    )
    assert res["pane_id"] == 12
    assert res["window_id"] == 0
    assert res["title_applied"] is True
    assert len(gui_launches) == 1
    assert gui_launches[0][0] == [str(gui_bin)]
    gui_env = gui_launches[0][1]["env"]
    assert "PSMUX_SESSION" not in gui_env
    assert "TMUX" not in gui_env
    assert "WEZTERM_UNIX_SOCKET" not in gui_env
    assert live_connect_attempts == 2

    # Headless-only wezterm-mux-* socket must NOT bypass visible GUI cold launch on new_window=True.
    live_sock.unlink()
    dead_sock.unlink()
    headless_sock = wez_dir / "wezterm-mux-headless"
    _make_mock_sock(headless_sock)
    gui_launches.clear()
    live_connect_attempts = 0
    res_headless = backend.open_pane(
        argv=["psmux", "attach-session", "-t", "wt-demo-5678"],
        new_window=True,
        tab_title="[dev/win] demo-5678",
        timeout_s=5.0,
    )
    assert res_headless["pane_id"] == 12
    assert len(gui_launches) == 1
    assert gui_launches[0][0] == [str(gui_bin)]

    # Subsequent incarnation(), receipt replay, and opens retain the launched GUI socket
    # even while wezterm-mux-headless remains on disk (zero redundant GUI launches).
    expect_cold_spawn[0] = False
    expected_gui_inc = backend._socket_key(live_sock)
    assert expected_gui_inc is not None
    assert backend.incarnation() == expected_gui_inc
    runtime = terminal_control.TerminalControlRuntime(backend=backend)
    runtime.activate()
    try:
        first_op = runtime.handle(
            {
                "contract_version": 1,
                "op": "open",
                "argv": ["psmux", "attach-session", "-t", "wt-calm-otter-5678"],
                "new_window": True,
                "tab_title": "[dev/win] calm-otter-5678",
                "worktree_id": "calm-otter-5678",
                "operation_key": "replay-after-headless-cold-launch",
            },
        )
        assert first_op["ok"] is True, first_op
        assert first_op["replayed"] is False
        replay_op = runtime.handle(
            {
                "contract_version": 1,
                "op": "open",
                "argv": ["psmux", "attach-session", "-t", "wt-calm-otter-5678"],
                "new_window": True,
                "tab_title": "[dev/win] calm-otter-5678",
                "worktree_id": "calm-otter-5678",
                "operation_key": "replay-after-headless-cold-launch",
            },
        )
        assert replay_op["ok"] is True, replay_op
        assert replay_op["replayed"] is True
    finally:
        runtime.close()
    assert len(gui_launches) == 1

    # Live GUI + stale leftover gui-sock-* on a fresh backend: probe prunes the stale socket
    # and reuses the live GUI without spawning a redundant GUI or timing out.
    stale_sock = wez_dir / "gui-sock-47632"
    _make_mock_sock(stale_sock)
    delegated_launches: list[list[str]] = []

    class _DelegatedGuiProc:
        pid = 99999

        def poll(self) -> int | None:
            return 0

    def _delegating_spawner(argv: list[str], **_kw: Any) -> _DelegatedGuiProc:
        delegated_launches.append(list(argv))
        return _DelegatedGuiProc()

    fresh_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_runner,
        gui_spawner=_delegating_spawner,
        timeout_s=5.0,
    )
    live_connect_attempts = 2  # live_sock responds immediately
    res_reuse = fresh_backend.open_pane(
        argv=["psmux", "attach-session", "-t", "wt-demo-9999"],
        new_window=True,
        tab_title="[dev/win] demo-9999",
        timeout_s=5.0,
    )
    assert res_reuse["pane_id"] == 12
    assert delegated_launches == []
    assert fresh_backend.incarnation() == expected_gui_inc

    # Direct GUI-delegation fallback: if _cold_launch_gui sees wezterm-gui exit 0 without
    # creating a new socket, it resolves and returns the existing live GUI socket.
    import time

    delegation_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_runner,
        gui_spawner=_delegating_spawner,
        timeout_s=5.0,
    )
    delegated = delegation_backend._cold_launch_gui(deadline=time.monotonic() + 5.0)
    assert delegated is not None
    assert delegated[0] == live_sock
    assert len(delegated_launches) == 1

    # Partial socket probe (slow first probe exhausting budget before the second socket is checked)
    # must fail closed with timeout rather than selecting the first GUI as unambiguous.
    second_live_sock = wez_dir / "gui-sock-65432"
    _make_mock_sock(second_live_sock)
    stale_sock.unlink()

    def _slow_first_probe_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        time.sleep(0.2)
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    slow_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_slow_first_probe_runner,
        timeout_s=5.0,
    )
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        slow_backend._probe_existing_gui_sockets(deadline=time.monotonic() + 0.3)
    assert exc_info.value.code == "timeout"
    assert slow_backend._preferred_gui_socket is None


def test_wezterm_dead_gui_sock_pid_pruning_and_focused_pane_reporting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dead gui-sock-<pid> files never wedge list/open, and runtime list exposes focused_pane_id."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli_bin = bin_dir / ("wezterm.exe" if os.name == "nt" else "wezterm")
    gui_bin = bin_dir / ("wezterm-gui.exe" if os.name == "nt" else "wezterm-gui")
    cli_bin.write_text("", encoding="utf-8")
    gui_bin.write_text("", encoding="utf-8")

    wez_dir = tmp_path / ".local" / "share" / "wezterm"
    wez_dir.mkdir(parents=True)
    dead_sock = wez_dir / "gui-sock-3476"
    _make_mock_sock(dead_sock)

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)

    # 1. Two consecutive listings with only a confirmed-dead gui-sock-<pid> on disk:
    #    both fail fast with 'unavailable' and zero subprocess invocations.
    cli_invocations: list[list[str]] = []

    def _never_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        cli_invocations.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    dead_only = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_never_run,
        pid_alive=lambda pid: pid != 3476,
    )
    for _ in range(2):
        with pytest.raises(terminal_control.TerminalControlError) as exc_info:
            dead_only.list_panes()
        assert exc_info.value.code == "unavailable"
    assert cli_invocations == []

    # 2. open_pane(new_window=True) with two stale sockets and the first initially preferred:
    #    never passes no_auto_start=False on initial or retry attempt, and cold-launches visible GUI.
    dead_sock_2 = wez_dir / "gui-sock-4444"
    _make_mock_sock(dead_sock_2)
    live_sock = wez_dir / "gui-sock-8888"
    spawn_flags: list[list[str]] = []

    class _FakeGui:
        pid = 8888

        def poll(self) -> int | None:
            return None

    def _spawner(argv: list[str], **_kw: Any) -> _FakeGui:
        _make_mock_sock(live_sock)
        return _FakeGui()

    def _runner_open(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sock = (kwargs.get("env") or {}).get("WEZTERM_UNIX_SOCKET", "")
        if "spawn" in argv:
            spawn_flags.append(list(argv))
        if Path(sock).name in {dead_sock.name, dead_sock_2.name}:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=f"failed to connect to Socket({sock}): connection refused",
            )
        if "spawn" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="7\n", stderr="")
        if "list-clients" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout='[{"focused_pane_id": 7}]', stderr="")
        if "list" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=(
                    '[{"pane_id": 5, "tab_id": 5, "window_id": 0, "title": "pwsh", "is_active": true},'
                    ' {"pane_id": 7, "tab_id": 7, "window_id": 0, "title": "psmux", "is_active": true}]'
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    indeterminate_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_runner_open,
        gui_spawner=_spawner,
        pid_alive=lambda _pid: None,
    )
    indeterminate_backend._preferred_gui_socket = dead_sock
    opened = indeterminate_backend.open_pane(argv=["psmux"], new_window=True, tab_title="calm-otter-1a2b [dev/win]")
    assert opened["pane_id"] == 7
    assert spawn_flags and all("--no-auto-start" in call for call in spawn_flags)
    dead_sock_2.unlink()

    # 3. Coexisting dead + live gui-sock-* on a fresh backend with indeterminate PID:
    #    list_panes probes past dead_sock, selects live_sock, and runtime list exposes focused_pane_id.
    fresh_coexist = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_runner_open,
        pid_alive=lambda _pid: None,
    )
    rt = terminal_control.TerminalControlRuntime(backend=fresh_coexist)
    rt.activate()
    try:
        listed = rt.handle({"contract_version": 1, "op": "list"})
        assert listed["ok"] is True, listed
        assert listed["focused_pane_id"] == 7
        by_id = {p["pane_id"]: p for p in listed["panes"]}
        assert by_id[7]["is_focused"] is True
        assert by_id[5]["is_focused"] is False
    finally:
        rt.close()

    # 4. Disappeared socket before focus query returns None without unpinned list-clients call.
    unpinned_focus_calls: list[list[str]] = []

    def _focus_guard_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        unpinned_focus_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout='[{"focused_pane_id": 99}]', stderr="")

    disappeared_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_focus_guard_runner,
        pid_alive=lambda _pid: False,
    )
    assert disappeared_backend.focused_pane_ids(expected_incarnation="wezterm:sock:gone:1:1") is None
    assert unpinned_focus_calls == []

    # 5. Stale XDG socket falls through to live home-directory GUI socket for both list_panes and open_pane.
    xdg_root = tmp_path / "xdg"
    xdg_wez = xdg_root / "wezterm"
    xdg_wez.mkdir(parents=True)
    stale_xdg = xdg_wez / "gui-sock-1111"
    _make_mock_sock(stale_xdg)
    dead_sock.unlink()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_root))
    cold_launches_xdg: list[list[str]] = []

    def _fail_if_cold(argv: list[str], **_kw: Any) -> _FakeGui:
        cold_launches_xdg.append(list(argv))
        return _FakeGui()

    fallback_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_runner_open,
        gui_spawner=_fail_if_cold,
        pid_alive=lambda pid: pid == 8888,
    )
    panes_fb = fallback_backend.list_panes()
    assert [p.pane_id for p in panes_fb] == [5, 7]
    open_fb = fallback_backend.open_pane(argv=["psmux"], new_window=True, tab_title="calm-otter-1a2b [dev/win]")
    assert open_fb["pane_id"] == 7
    assert cold_launches_xdg == []

    # 6. All-refused multi-GUI probe returns unavailable without an unpinned fallback call.
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    live_sock.unlink()
    refused_a = wez_dir / "gui-sock-7001"
    refused_b = wez_dir / "gui-sock-7002"
    _make_mock_sock(refused_a)
    _make_mock_sock(refused_b)
    unpinned_calls: list[str | None] = []

    def _all_refused_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sock = (kwargs.get("env") or {}).get("WEZTERM_UNIX_SOCKET")
        unpinned_calls.append(sock)
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr=f"failed to connect to Socket({sock}): connection refused",
        )

    all_refused = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_all_refused_runner,
        pid_alive=lambda _pid: None,
    )
    with pytest.raises(terminal_control.TerminalControlError) as exc_refused:
        all_refused.list_panes()
    assert exc_refused.value.code == "unavailable"
    assert len(unpinned_calls) == 2 and all(s is not None for s in unpinned_calls)

    # 7. Stale GUI socket + stale default-org.wezfurlong.wezterm alias alongside a live native 'sock'
    #    probes past the stale native alias to the live 'sock' (and skips focus enrichment when serving_inc is None).
    refused_b.unlink()
    stale_native = wez_dir / "default-org.wezfurlong.wezterm"
    _make_mock_sock(stale_native)
    native_sock = wez_dir / "sock"
    _make_mock_sock(native_sock)
    native_focus_calls: list[list[str]] = []
    native_probed: list[str] = []

    def _native_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sock = (kwargs.get("env") or {}).get("WEZTERM_UNIX_SOCKET", "")
        if "list-clients" in argv:
            native_focus_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout='[{"focused_pane_id": 5}]', stderr="")
        sock_name = Path(sock).name
        native_probed.append(sock_name)
        if sock_name == stale_native.name:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=f"failed to connect to Socket({sock}): connection refused",
            )
        assert sock_name == "sock"
        # Simulate a concurrent unrelated GUI socket appearing mid-listing.
        _make_mock_sock(wez_dir / "gui-sock-9991")
        return subprocess.CompletedProcess(
            argv, 0,
            stdout='[{"pane_id": 5, "tab_id": 5, "window_id": 0, "title": "pwsh", "is_active": true}, {"pane_id": 6, "tab_id": 6, "window_id": 0, "title": "psmux", "is_active": true}]',
            stderr="",
        )

    native_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_native_runner,
        pid_alive=lambda pid: pid != 7001,
    )
    rt_nat = terminal_control.TerminalControlRuntime(backend=native_backend)
    rt_nat.activate()
    try:
        nat_res = rt_nat.handle({"contract_version": 1, "op": "list"})
        assert nat_res["ok"] is True, nat_res
        assert [p["pane_id"] for p in nat_res["panes"]] == [5, 6]
        assert "focused_pane_id" not in nat_res
        assert native_focus_calls == []
        assert stale_native.name in native_probed and native_probed.count("sock") == 1
    finally:
        rt_nat.close()

    # Verify list_panes_with_incarnation passes the serving native socket identity and reuses probe JSON.
    (wez_dir / "gui-sock-9991").unlink()
    native_probed.clear()
    nat_panes, nat_inc = native_backend.list_panes_with_incarnation()
    assert [p.pane_id for p in nat_panes] == [5, 6]
    assert nat_inc == native_backend._socket_key(native_sock)
    assert native_probed == ["sock"]

    # 8. A dead alias resolving to an already-excluded dead gui-sock incarnation is skipped without probing.
    (wez_dir / "gui-sock-9991").unlink()
    native_sock.unlink()
    stale_native.unlink()
    alias_probe_calls: list[str] = []

    def _alias_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        alias_probe_calls.append(str((kwargs.get("env") or {}).get("WEZTERM_UNIX_SOCKET")))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    alias_backend = terminal_control.WezTermCliBackend(
        executable=str(cli_bin),
        runner=_alias_runner,
        pid_alive=lambda pid: pid != 7001,
    )
    alias_path = wez_dir / "default-org.wezfurlong.wezterm"
    _make_mock_sock(alias_path)
    dead_key = alias_backend._socket_key(refused_a)
    assert dead_key is not None
    orig_sock_key = alias_backend._socket_key
    monkeypatch.setattr(
        alias_backend,
        "_socket_key",
        lambda p: dead_key if Path(p).name == alias_path.name else orig_sock_key(p),
    )
    with pytest.raises(terminal_control.TerminalControlError) as exc_alias:
        alias_backend.list_panes()
    assert exc_alias.value.code == "unavailable"
    assert alias_probe_calls == []







