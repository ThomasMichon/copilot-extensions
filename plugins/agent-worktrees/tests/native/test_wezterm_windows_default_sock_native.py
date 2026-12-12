"""Opt-in native Windows integration check for WezTerm default 'sock' endpoint selection."""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import shutil
import subprocess
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from agent_worktrees import __main__ as main_mod
from agent_worktrees import terminal_control

pytestmark = [
    pytest.mark.portfolio_tier("T3"),
    pytest.mark.effect("process"),
    pytest.mark.effect("host-state"),
    pytest.mark.timeout(90),
    pytest.mark.skipif(
        os.name != "nt"
        or os.environ.get("COPILOT_EXTENSIONS_ALLOW_EXPLICIT_TEST_TIERS") != "1"
        or os.environ.get("WEZTERM_WINDOWS_DEFAULT_SOCK_E2E") != "1",
        reason="opt-in real Windows WezTerm default-sock integration check",
    ),
]


def _windows_known_profile_dir() -> Path:
    """Resolve Windows FOLDERID_Profile, matching WezTerm's native runtime directory."""
    guid_bytes = uuid.UUID("5E6C858F-0E22-4760-9AFE-EA3317B67173").bytes_le
    guid = ctypes.create_string_buffer(guid_bytes, 16)
    out = ctypes.c_void_p()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    hr = shell32.SHGetKnownFolderPath(guid, 0, None, ctypes.byref(out))
    if hr != 0 or not out.value:
        return Path.home()
    try:
        return Path(ctypes.wstring_at(out.value))
    finally:
        ole32.CoTaskMemFree(out)


def _discover_mux_server_binary(wezterm_cli: str) -> str | None:
    sibling = Path(wezterm_cli).with_name("wezterm-mux-server.exe")
    if sibling.is_file():
        return str(sibling)
    return shutil.which("wezterm-mux-server.exe") or shutil.which("wezterm-mux-server")


def test_agent_worktrees_terminal_list_finds_windows_default_sock_pane_beside_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    wezterm_bin = terminal_control.discover_wezterm_binary()
    if not wezterm_bin:
        pytest.skip("wezterm.exe is not installed on this Windows host")
    mux_bin = _discover_mux_server_binary(wezterm_bin)
    if not mux_bin:
        pytest.skip("wezterm-mux-server.exe is not installed on this Windows host")

    # WezTerm on Windows always places its default 'sock' under FOLDERID_Profile/.local/share/wezterm.
    profile_home = _windows_known_profile_dir()
    wez_dir = profile_home / ".local" / "share" / "wezterm"
    wez_dir.mkdir(parents=True, exist_ok=True)

    probe_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("WEZTERM_UNIX_SOCKET", "WEZTERM_PANE", "XDG_RUNTIME_DIR")
    }
    preexisting = subprocess.run(
        [wezterm_bin, "cli", "--no-auto-start", "list", "--format", "json"],
        env=probe_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5,
        **no_window_kwargs(),
    )
    if preexisting.returncode == 0:
        pytest.skip("a live WezTerm mux is already serving the host default socket")

    fixture_cwd = tmp_path / f"wezterm-fixture-{secrets.token_hex(6)}"
    fixture_cwd.mkdir(parents=True)
    token = secrets.token_hex(4)
    fixture_logs = [
        wez_dir / f"wezterm-mux-server.exe-log-fixture-{token}.txt",
        wez_dir / f"wezterm.exe-log-fixture-{token}.txt",
    ]
    for log_path in fixture_logs:
        log_path.write_text("fixture log\n", encoding="utf-8")

    mux_proc = subprocess.Popen(
        [
            mux_bin,
            "-n",
            "--cwd",
            str(fixture_cwd),
            "--",
            "cmd.exe",
            "/c",
            "ping",
            "-n",
            "30",
            "127.0.0.1",
        ],
        env=probe_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **no_window_kwargs(),
    )
    try:
        sock_path = wez_dir / "sock"
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            if sock_path.exists():
                check = subprocess.run(
                    [wezterm_bin, "cli", "--no-auto-start", "list", "--format", "json"],
                    env=probe_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    **no_window_kwargs(),
                )
                if check.returncode == 0 and check.stdout.strip():
                    ready = True
                    break
            time.sleep(0.15)
        assert ready, f"fixture wezterm-mux-server did not become ready on {sock_path}"

        monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
        monkeypatch.delenv("WEZTERM_PANE", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile_home))

        backend = terminal_control.WezTermCliBackend(executable=wezterm_bin)
        runtime = terminal_control.TerminalControlRuntime(backend=backend)
        runtime.activate()

        monkeypatch.setattr(main_mod, "_ensure_cluster_loaded", lambda: None)
        monkeypatch.setattr(main_mod, "_safe_cwd", lambda: fixture_cwd)
        monkeypatch.setattr(main_mod, "_resolve_active_project", lambda _override: (None, None))
        monkeypatch.setattr(
            terminal_control,
            "call_terminal_control",
            lambda payload, **_kw: runtime.handle(payload),
        )

        capfd.readouterr()
        rc = main_mod.main(["terminal", "--json", "list"])
        assert rc == 0
        result: dict[str, Any] = json.loads(capfd.readouterr().out)
        assert result["ok"] is True
        panes = result["panes"]
        assert isinstance(panes, list) and len(panes) >= 1
        expected_cwd = str(fixture_cwd.resolve()).casefold()
        assert any(
            str(Path(str(pane.get("cwd") or "")).resolve()).casefold() == expected_cwd
            for pane in panes
            if pane.get("cwd")
        ), f"fixture pane with cwd {fixture_cwd} not found in {panes!r}"
    finally:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(mux_proc.pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            **no_window_kwargs(),
        )
        try:
            mux_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mux_proc.kill()
        for log_path in fixture_logs:
            log_path.unlink(missing_ok=True)
