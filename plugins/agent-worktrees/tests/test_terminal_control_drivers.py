"""Unit and contract tests for pluggable terminal drivers (wezterm, konsole, tabby, wt, none)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import terminal_control, terminal_control_cli, terminal_control_drivers


def _touch_bin(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return path


def test_infer_machine_tag_supports_slash_environment_badges() -> None:
    assert terminal_control.infer_machine_tag(tab_title="[host-a/wsl] gentle-fox-1234 ✚") == "host-a/wsl"
    assert terminal_control.infer_machine_tag(tab_title="[node-b/lin] calm-otter-ab12") == "node-b/lin"
    assert terminal_control.infer_worktree_id(tab_title="[host-a/wsl] gentle-fox-1234 ✚") == "gentle-fox-1234"
    # ID-first tab titles (codename-hex4 and timestamped 4-hex prefix + hex-like codename)
    assert terminal_control.infer_machine_tag(tab_title="gentle-fox-1234 [host-a/wsl] ✚") == "host-a/wsl"
    assert terminal_control.infer_worktree_id(tab_title="gentle-fox-1234 [host-a/wsl] ✚") == "gentle-fox-1234"
    assert terminal_control.infer_machine_tag(tab_title="calm-otter-ab12 [verylon~1a2b/WSL] ✓") == "verylon~1a2b/WSL"
    ts_title = "6408 quiet-cafe [node-a/win] ✚ ⟳ node-a-win-20261106-173819-6408"
    assert terminal_control.infer_machine_tag(tab_title=ts_title) == "node-a/win"
    assert terminal_control.infer_worktree_id(tab_title=ts_title) == "node-a-win-20261106-173819-6408"


def test_windows_terminal_driver_escapes_semicolons_and_replays_keyed_opens(
    tmp_path: Path,
) -> None:
    wt_bin = _touch_bin(tmp_path, "wt.exe")
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    state_file = tmp_path / "wt-state.sqlite3"
    backend = terminal_control.WindowsTerminalBackend(executable=str(wt_bin), runner=runner)
    rt = terminal_control.TerminalControlRuntime(backend=backend, state_path=state_file)
    rt.activate()

    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["backend"] == "wt"
    assert cap["available"] is True
    assert cap["ops"] == ["capabilities", "open"]

    req = {
        "contract_version": 1,
        "op": "open",
        "cwd": str(tmp_path),
        "tab_title": "[host/win] calm-otter-1a2b",
        "worktree_id": "calm-otter-1a2b",
        "operation_key": "wt-key-1",
        "argv": ["pwsh.exe", "-Command", "echo a; echo b"],
    }
    opened = rt.handle(req)
    assert opened["ok"] is True
    assert opened["backend"] == "wt"
    assert opened["launched"] is True
    assert opened["title_applied"] is True
    assert opened["replayed"] is False
    assert calls == [[
        str(wt_bin), "-w", "0", "new-tab",
        "-d", str(tmp_path),
        "--title", "[host/win] calm-otter-1a2b", "--suppressApplicationTitle",
        "--", "pwsh.exe", "-Command", r"echo a\; echo b",
    ]]

    # Sequential replay and replay across runtime restart both return replayed=True without re-launching.
    replayed_same = rt.handle(req)
    assert replayed_same["ok"] is True and replayed_same["replayed"] is True
    assert len(calls) == 1

    rt_restarted = terminal_control.TerminalControlRuntime(backend=backend, state_path=state_file)
    rt_restarted.activate()
    replayed_restart = rt_restarted.handle(req)
    assert replayed_restart["ok"] is True and replayed_restart["replayed"] is True
    assert len(calls) == 1

    # Unsupported workspace on new_window is refused before spawning.
    ws_resp = rt.handle({
        "contract_version": 1, "op": "open", "new_window": True, "workspace": "dev", "argv": ["pwsh.exe"],
    })
    assert ws_resp["ok"] is False and ws_resp["error"]["code"] == "unsupported-op"
    assert len(calls) == 1

    # Unsupported ops fail cleanly with unsupported-op rather than crashing.
    for op_payload in (
        {"contract_version": 1, "op": "list"},
        {"contract_version": 1, "op": "focus", "pane_id": 1},
        {"contract_version": 1, "op": "close", "pane_id": 1},
        {"contract_version": 1, "op": "set_title", "pane_id": 1, "title": "x"},
    ):
        resp = rt.handle(op_payload)
        assert resp["ok"] is False
        assert resp["error"]["code"] == "unsupported-op"


class _FakePersistentProc:
    def __init__(self, *, exit_code: int | None) -> None:
        self._exit_code = exit_code
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        if self._exit_code is None:
            raise subprocess.TimeoutExpired(["gui"], timeout or 0.1)
        return self._exit_code

    def kill(self) -> None:
        self.killed = True


def test_tabby_driver_handles_cold_launch_existing_handoff_and_rejects_run_with_cwd(
    tmp_path: Path,
) -> None:
    tabby_bin = _touch_bin(tmp_path, "tabby")
    spawned: list[tuple[list[str], _FakePersistentProc]] = []
    next_exit: list[int | None] = [None, 0]

    def spawner(argv: list[str], **_kwargs: Any) -> _FakePersistentProc:
        code = next_exit.pop(0)
        proc = _FakePersistentProc(exit_code=code)
        spawned.append((list(argv), proc))
        return proc

    backend = terminal_control.TabbyBackend(executable=str(tabby_bin), spawner=spawner)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()

    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["backend"] == "tabby"
    assert cap["ops"] == ["capabilities", "open"]

    # 1. Cold GUI launch remains running (TimeoutExpired on short probe) and is NOT killed.
    r1 = rt.handle({"contract_version": 1, "op": "open", "argv": ["tmux", "attach-session", "-t", "wt-demo"]})
    assert r1["ok"] is True and r1["launched"] is True
    assert spawned[0][0] == [str(tabby_bin), "run", "--", "tmux", "attach-session", "-t", "wt-demo"]
    assert spawned[0][1].killed is False

    # 2. Existing-instance forwarding exits 0 cleanly.
    r2 = rt.handle({"contract_version": 1, "op": "open", "cwd": str(tmp_path)})
    assert r2["ok"] is True and r2["launched"] is True
    assert spawned[1][0] == [str(tabby_bin), "open", str(tmp_path)]

    # 3. Combined argv + cwd, unsupported selectors, and Tabby-intercepted flags are refused BEFORE spawning,
    # and keyed pre-launch refusals release their operation_key rather than sticking as outcome-unknown.
    for idx, bad_req in enumerate((
        {"contract_version": 1, "op": "open", "cwd": str(tmp_path), "argv": ["echo", "hi"], "operation_key": "tabby-rej-0"},
        {"contract_version": 1, "op": "open", "new_window": True, "cwd": str(tmp_path), "operation_key": "tabby-rej-1"},
        {"contract_version": 1, "op": "open", "window_id": 2, "cwd": str(tmp_path), "operation_key": "tabby-rej-2"},
        {"contract_version": 1, "op": "open", "argv": ["python", "--version"], "operation_key": "tabby-rej-3"},
    )):
        r_bad = rt.handle(bad_req)
        assert r_bad["ok"] is False
        assert r_bad["error"]["code"] == "unsupported-op"
        # Retrying with the same key still reports unsupported-op (not outcome-unknown).
        r_bad_retry = rt.handle(bad_req)
        assert r_bad_retry["ok"] is False
        assert r_bad_retry["error"]["code"] == "unsupported-op", f"keyed retry {idx} stuck"
    assert len(spawned) == 2

    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is False
    assert listed["error"]["code"] == "unsupported-op"


def test_konsole_driver_multi_window_atomic_incarnation_deadline_and_detached_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    konsole_bin = _touch_bin(tmp_path, "konsole")
    qdbus_bin = _touch_bin(tmp_path, "qdbus")
    calls: list[list[str]] = []
    # Single-instance Konsole keeps well-known name 'org.kde.konsole' across restarts,
    # while its unique D-Bus owner changes (:1.42 -> :1.99).
    active_owner = {"name": ":1.42"}

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        owner = active_owner["name"]
        if argv == [str(qdbus_bin)]:
            return subprocess.CompletedProcess(argv, 0, "org.kde.konsole\norg.freedesktop.DBus\n", "")
        if argv == [str(qdbus_bin), "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus.GetNameOwner", "org.kde.konsole"]:
            return subprocess.CompletedProcess(argv, 0, f"{owner}\n", "")
        if argv == [str(qdbus_bin), owner]:
            return subprocess.CompletedProcess(argv, 0, "/Windows/2\n/Windows/5\n/Sessions/3\n/Sessions/7\n", "")
        if argv == [str(qdbus_bin), owner, "/Windows/2", "org.kde.konsole.Window.sessionList"]:
            return subprocess.CompletedProcess(argv, 0, "3\n", "")
        if argv == [str(qdbus_bin), owner, "/Windows/5", "org.kde.konsole.Window.sessionList"]:
            return subprocess.CompletedProcess(argv, 0, "7\n", "")
        if argv[-3:] == ["/Sessions/3", "org.kde.konsole.Session.title", "1"]:
            return subprocess.CompletedProcess(argv, 0, "[node-b/lin] calm-otter-1a2b ✚\n", "")
        if argv[-3:] == ["/Sessions/7", "org.kde.konsole.Session.title", "1"]:
            return subprocess.CompletedProcess(argv, 0, "[node-b/lin] brisk-fern-22cc ✓\n", "")
        if argv[-1] == "org.kde.konsole.Session.processId":
            return subprocess.CompletedProcess(argv, 0, "999999\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    spawned: list[tuple[list[str], _FakePersistentProc]] = []

    def spawner(argv: list[str], **_kwargs: Any) -> _FakePersistentProc:
        proc = _FakePersistentProc(exit_code=None)
        spawned.append((list(argv), proc))
        return proc

    monkeypatch.delenv("KONSOLE_DBUS_SERVICE", raising=False)
    backend = terminal_control.KonsoleBackend(
        executable=str(konsole_bin), qdbus_executable=str(qdbus_bin), runner=runner, spawner=spawner,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()

    # close is excluded because Konsole Session::close() is non-scriptable on D-Bus.
    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["backend"] == "konsole"
    assert cap["ops"] == ["capabilities", "focus", "list", "open", "set_title"]
    closed = rt.handle({"contract_version": 1, "op": "close", "pane_id": 3})
    assert closed["ok"] is False and closed["error"]["code"] == "unsupported-op"

    # Multi-window discovery reports true owning window_id and supports window_id filtering.
    listed = rt.handle({"contract_version": 1, "op": "list", "window_id": 5})
    assert listed["ok"] is True
    assert len(listed["panes"]) == 1
    pane = listed["panes"][0]
    assert pane["pane_id"] == 7
    assert pane["window_id"] == 5
    assert pane["worktree_id"] == "brisk-fern-22cc"
    assert pane["machine"] == "node-b/lin"

    # Focus resolves and targets owning /Windows/5 via unique owner :1.42 (never hardcoded /Windows/1).
    calls.clear()
    focused = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "brisk-fern-22cc"})
    assert focused["ok"] is True and focused["pane_id"] == 7
    assert [str(qdbus_bin), ":1.42", "/Windows/5", "org.kde.konsole.Window.setCurrentSession", "7"] in calls

    # Same-name / new-owner regression: Konsole restarts keeping 'org.kde.konsole',
    # unique D-Bus owner switches :1.42 -> :1.99, and stale mutation is rejected.
    panes_snap, snap_inc = backend.list_panes_with_incarnation()
    assert snap_inc == "konsole:dbus::1.42"
    assert len(panes_snap) == 2
    active_owner["name"] = ":1.99"
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        backend.set_tab_title(7, "renamed", expected_incarnation=snap_inc)
    assert exc_info.value.code == "unavailable"

    # Cold Konsole launch uses detached spawner, rejects unsupported window_id/workspace,
    # and replays launch-only acks without invoking backend.incarnation().
    bad_win = rt.handle({"contract_version": 1, "op": "open", "window_id": 5, "argv": ["bash"]})
    assert bad_win["ok"] is False and bad_win["error"]["code"] == "unsupported-op"
    open_req = {
        "contract_version": 1, "op": "open", "cwd": str(tmp_path),
        "argv": ["bash"], "operation_key": "konsole-open-1",
    }
    opened = rt.handle(open_req)
    assert opened["ok"] is True and opened["launched"] is True
    assert spawned[0][1].killed is False
    calls.clear()
    replayed = rt.handle(open_req)
    assert replayed["ok"] is True and replayed["replayed"] is True
    assert calls == []

    # Single monotonic deadline caps multi-session listing and stops immediately on expiry.
    now = {"t": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: now["t"])
    qdbus_count = {"n": 0}

    def slow_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        qdbus_count["n"] += 1
        assert kwargs["timeout"] <= 1.0
        now["t"] += 0.4
        return runner(argv, **kwargs)

    bounded_backend = terminal_control.KonsoleBackend(
        executable=str(konsole_bin), qdbus_executable=str(qdbus_bin), runner=slow_runner,
    )
    with pytest.raises(terminal_control.TerminalControlError) as timeout_exc:
        bounded_backend.list_panes_with_incarnation(timeout_s=1.0)
    assert timeout_exc.value.code == "timeout"
    assert qdbus_count["n"] <= 3

    # Without qdbus, Konsole degrades honestly to open-only.
    monkeypatch.setattr(terminal_control_drivers, "discover_qdbus_binary", lambda *_a, **_kw: None)
    open_only = terminal_control.KonsoleBackend(executable=str(konsole_bin), runner=runner, spawner=spawner)
    rt2 = terminal_control.TerminalControlRuntime(backend=open_only)
    rt2.activate()
    cap2 = rt2.handle({"contract_version": 1, "op": "capabilities"})
    assert cap2["ops"] == ["capabilities", "open"]
    assert rt2.handle({"contract_version": 1, "op": "list"})["error"]["code"] == "unsupported-op"


def test_null_driver_and_auto_resolution_without_wezterm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    availability: dict[str, bool] = {"wezterm": False, "konsole": False, "tabby": False, "wt": False}

    def fake_instantiate(name: str, **_kw: Any) -> Any:
        if name == "none":
            return terminal_control.NullTerminalBackend()

        class _Stub:
            @property
            def name(self) -> str:
                return name

            def is_available(self) -> bool:
                return availability[name]

            def executable_path(self) -> str | None:
                return f"/bin/{name}" if availability[name] else None

            def incarnation(self) -> str | None:
                return None

            def supported_ops(self) -> frozenset[str]:
                return terminal_control_drivers.OPEN_ONLY_OPS

            def list_panes(self, *, timeout_s: float | None = None) -> list[Any]:
                return []

            def open_pane(self, **_k: Any) -> dict[str, Any]:
                return {}

            def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
                pass

            def close_pane(self, pane_id: int, *, timeout_s: float | None = None, expected_incarnation: str | None = None) -> None:
                pass

            def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
                pass

        return _Stub()

    monkeypatch.setattr(terminal_control_drivers, "_instantiate_driver", fake_instantiate)

    # Headless host with no GUI terminal -> NullTerminalBackend ('none').
    none_backend = terminal_control.resolve_terminal_backend(env={})
    assert none_backend.name == "none"
    assert none_backend.is_available() is False
    rt = terminal_control.TerminalControlRuntime(backend=none_backend)
    rt.activate()
    assert rt.handle({"contract_version": 1, "op": "capabilities"})["ops"] == ["capabilities"]
    assert rt.handle({"contract_version": 1, "op": "open"})["error"]["code"] == "unsupported-op"

    # Host with only Tabby -> auto-selects 'tabby' without WezTerm.
    availability["tabby"] = True
    assert terminal_control.resolve_terminal_backend(env={}).name == "tabby"

    # Host with both WezTerm and Windows Terminal -> active WT_SESSION prefers 'wt'.
    availability["wezterm"] = True
    availability["wt"] = True
    assert terminal_control.resolve_terminal_backend(env={"WT_SESSION": "abc"}).name == "wt"
    # Without session hint, auto prefers richest driver ('wezterm').
    assert terminal_control.resolve_terminal_backend(env={}).name == "wezterm"
    # Explicit AGENT_WORKTREES_TERMINAL_DRIVER overrides auto detection.
    assert terminal_control.resolve_terminal_backend(env={"AGENT_WORKTREES_TERMINAL_DRIVER": "tabby"}).name == "tabby"


def test_invalid_terminal_driver_env_does_not_abort_runtime_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_TERMINAL_DRIVER", "bogus-driver-typo")
    rt_bad = terminal_control.TerminalControlRuntime()
    rt_bad.activate()
    cap_bad = rt_bad.handle({"contract_version": 1, "op": "capabilities"})
    assert cap_bad["ok"] is True
    assert cap_bad["backend"] == "none"
    assert cap_bad["available"] is False
    assert "bogus-driver-typo" in str(cap_bad.get("config_error") or "")
    open_bad = rt_bad.handle({"contract_version": 1, "op": "open", "argv": ["echo"]})
    assert open_bad["ok"] is False
    assert open_bad["error"]["code"] == "invalid-request"
    assert "bogus-driver-typo" in open_bad["error"]["message"]


def test_persistent_gui_launch_uses_breakaway_and_refuses_restricted_windows_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tabby_bin = _touch_bin(tmp_path, "tabby")
    seen_kwargs: list[dict[str, Any]] = []

    def capture_spawner(argv: list[str], **kwargs: Any) -> _FakePersistentProc:
        seen_kwargs.append(dict(kwargs))
        return _FakePersistentProc(exit_code=None)

    # Verify detached_kwargs(breakaway=True) is forwarded (including CREATE_BREAKAWAY_FROM_JOB on Windows).
    monkeypatch.setattr(
        terminal_control_drivers,
        "detached_kwargs",
        lambda *, breakaway=False: {"creationflags": 0x01000208 if breakaway else 0x00000208},
    )
    backend = terminal_control.TabbyBackend(executable=str(tabby_bin), spawner=capture_spawner)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()
    res = rt.handle({"contract_version": 1, "op": "open", "cwd": str(tmp_path)})
    assert res["ok"] is True and res["launched"] is True
    assert seen_kwargs[0]["creationflags"] == 0x01000208

    # Inside a restricted no-breakaway Windows Job (winerror=5), refuse rather than silently inheriting the Job.
    # Stub discover_tabby_binary before patching os.name so binary discovery does not depend on POSIX vs NT paths.
    def restricted_job_spawner(_argv: list[str], **_kwargs: Any) -> Any:
        err = PermissionError("Access is denied")
        setattr(err, "winerror", 5)
        raise err

    monkeypatch.setattr(terminal_control_drivers, "discover_tabby_binary", lambda *_a, **_kw: str(tabby_bin))
    monkeypatch.setattr(os, "name", "nt")
    restricted_backend = terminal_control.TabbyBackend(executable=str(tabby_bin), spawner=restricted_job_spawner)
    rt_restricted = terminal_control.TerminalControlRuntime(backend=restricted_backend)
    rt_restricted.activate()
    refused = rt_restricted.handle({"contract_version": 1, "op": "open", "cwd": str(tmp_path), "operation_key": "job-refuse-1"})
    assert refused["ok"] is False
    assert refused["error"]["code"] == "backend-unavailable"
    assert "restricted Windows Job" in refused["error"]["message"]


def test_direct_cli_supports_driver_selection(capfd: pytest.CaptureFixture[str]) -> None:
    capfd.readouterr()
    rc = terminal_control_cli.run_terminal_control(["--direct", "--driver", "none", "capabilities", "--json"])
    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is True
    assert payload["backend"] == "none"
    assert payload["available"] is False
    assert payload["ops"] == ["capabilities"]
