"""Unit and contract tests for pluggable terminal drivers (wezterm, konsole, tabby, wt, none)."""

from __future__ import annotations

import json
import subprocess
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


def test_windows_terminal_driver_escapes_semicolons_and_enforces_open_only_capabilities(
    tmp_path: Path,
) -> None:
    wt_bin = _touch_bin(tmp_path, "wt.exe")
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    backend = terminal_control.WindowsTerminalBackend(executable=str(wt_bin), runner=runner)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()

    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["backend"] == "wt"
    assert cap["available"] is True
    assert cap["ops"] == ["capabilities", "open"]

    opened = rt.handle({
        "contract_version": 1,
        "op": "open",
        "cwd": str(tmp_path),
        "tab_title": "[host/win] calm-otter-1a2b",
        "worktree_id": "calm-otter-1a2b",
        "argv": ["pwsh.exe", "-Command", "echo a; echo b"],
    })
    assert opened["ok"] is True
    assert opened["backend"] == "wt"
    assert opened["launched"] is True
    assert opened["title_applied"] is True
    assert calls == [[
        str(wt_bin), "-w", "0", "new-tab",
        "-d", str(tmp_path),
        "--title", "[host/win] calm-otter-1a2b", "--suppressApplicationTitle",
        "--", "pwsh.exe", "-Command", r"echo a\; echo b",
    ]]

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


def test_tabby_driver_supports_run_and_open_without_requiring_wezterm(
    tmp_path: Path,
) -> None:
    tabby_bin = _touch_bin(tmp_path, "tabby")
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    backend = terminal_control.TabbyBackend(executable=str(tabby_bin), runner=runner)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()

    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["backend"] == "tabby"
    assert cap["ops"] == ["capabilities", "open"]

    r1 = rt.handle({"contract_version": 1, "op": "open", "argv": ["tmux", "attach-session", "-t", "wt-demo"]})
    assert r1["ok"] is True and r1["launched"] is True
    r2 = rt.handle({"contract_version": 1, "op": "open", "cwd": str(tmp_path)})
    assert r2["ok"] is True and r2["launched"] is True
    assert calls == [
        [str(tabby_bin), "run", "tmux", "attach-session", "-t", "wt-demo"],
        [str(tabby_bin), "open", str(tmp_path)],
    ]

    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is False
    assert listed["error"]["code"] == "unsupported-op"


def test_konsole_driver_supports_dbus_list_focus_title_close_and_open_only_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    konsole_bin = _touch_bin(tmp_path, "konsole")
    qdbus_bin = _touch_bin(tmp_path, "qdbus")
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv == [str(qdbus_bin)]:
            return subprocess.CompletedProcess(argv, 0, "org.kde.konsole-4242\norg.freedesktop.DBus\n", "")
        if argv == [str(qdbus_bin), "org.kde.konsole-4242"]:
            return subprocess.CompletedProcess(argv, 0, "/Windows/1\n/Sessions/3\n", "")
        if argv[-2:] == ["org.kde.konsole.Session.title", "1"]:
            return subprocess.CompletedProcess(argv, 0, "[node-b/lin] calm-otter-1a2b ✚\n", "")
        if argv[-2:] == ["org.kde.konsole.Session.title", "0"]:
            return subprocess.CompletedProcess(argv, 0, "bash\n", "")
        if argv[-1] == "org.kde.konsole.Session.processId":
            return subprocess.CompletedProcess(argv, 0, "999999\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.delenv("KONSOLE_DBUS_SERVICE", raising=False)
    backend = terminal_control.KonsoleBackend(
        executable=str(konsole_bin), qdbus_executable=str(qdbus_bin), runner=runner,
    )
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()

    cap = rt.handle({"contract_version": 1, "op": "capabilities"})
    assert cap["ok"] is True
    assert cap["backend"] == "konsole"
    assert set(cap["ops"]) == set(terminal_control.SUPPORTED_OPS)

    listed = rt.handle({"contract_version": 1, "op": "list"})
    assert listed["ok"] is True
    assert len(listed["panes"]) == 1
    pane = listed["panes"][0]
    assert pane["pane_id"] == 3
    assert pane["worktree_id"] == "calm-otter-1a2b"
    assert pane["machine"] == "node-b/lin"

    focused = rt.handle({"contract_version": 1, "op": "focus", "worktree_id": "calm-otter-1a2b"})
    assert focused["ok"] is True and focused["pane_id"] == 3

    renamed = rt.handle({"contract_version": 1, "op": "set_title", "pane_id": 3, "title": "[node-b/lin] calm-otter-1a2b ✓"})
    assert renamed["ok"] is True

    closed = rt.handle({"contract_version": 1, "op": "close", "pane_id": 3})
    assert closed["ok"] is True

    # Without qdbus, Konsole degrades honestly to open-only.
    monkeypatch.setattr(terminal_control_drivers, "discover_qdbus_binary", lambda *_a, **_kw: None)
    open_only = terminal_control.KonsoleBackend(executable=str(konsole_bin), runner=runner)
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


def test_direct_cli_supports_driver_selection(capfd: pytest.CaptureFixture[str]) -> None:
    capfd.readouterr()
    rc = terminal_control_cli.run_terminal_control(["--direct", "--driver", "none", "capabilities", "--json"])
    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is True
    assert payload["backend"] == "none"
    assert payload["available"] is False
    assert payload["ops"] == ["capabilities"]
