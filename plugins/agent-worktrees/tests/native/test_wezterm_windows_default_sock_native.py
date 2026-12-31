"""Opt-in native Windows integration check for WezTerm default 'sock' endpoint selection.

Requires a disposable Windows VM / fixture-owned profile with no live or stale host
WezTerm endpoints because WezTerm on Windows binds its default ``sock`` under
``FOLDERID_Profile/.local/share/wezterm`` and unlinks an existing ``sock`` before bind.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job

from agent_worktrees import __main__ as main_mod
from agent_worktrees import terminal_control

pytestmark = [
    pytest.mark.portfolio_tier("T3"),
    pytest.mark.effect("process"),
    pytest.mark.effect("host-state"),
    pytest.mark.timeout(90),
    pytest.mark.skipif(
        sys.platform != "win32"
        or os.environ.get("COPILOT_EXTENSIONS_ALLOW_EXPLICIT_TEST_TIERS") != "1"
        or os.environ.get("WEZTERM_WINDOWS_DISPOSABLE_PROFILE_E2E") != "1"
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or not os.environ.get("RUNNER_TEMP", "").strip(),
        reason=(
            "opt-in Windows WezTerm default-sock check requires a disposable "
            "GitHub-hosted Windows runner profile"
        ),
    ),
]


def _assert_disposable_windows_profile(profile_home: Path) -> None:
    """Confirm the test is executing inside a runner-provisioned disposable Windows profile."""
    if (
        sys.platform != "win32"
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or not os.environ.get("RUNNER_TEMP", "").strip()
    ):
        pytest.skip("requires a runner-provisioned disposable GitHub-hosted Windows VM")
    if not profile_home.is_dir():
        pytest.skip(f"resolved FOLDERID_Profile does not exist: {profile_home}")
    # Ensure FOLDERID_Profile matches the runner's disposable account profile, not an unrelated host user.
    runner_profile = os.environ.get("RUNNER_WORKSPACE") or os.environ.get("RUNNER_TEMP") or ""
    if not runner_profile:
        pytest.skip("runner workspace/temp environment is absent")
    wez_dir = profile_home / ".local" / "share" / "wezterm"
    existing = _existing_host_endpoints(wez_dir)
    if existing:
        pytest.skip(
            f"profile already has host WezTerm endpoints ({', '.join(existing)}); "
            "refusing to touch non-clean profile"
        )


def _windows_known_profile_dir() -> Path:
    """Resolve Windows FOLDERID_Profile, matching WezTerm's native runtime directory."""
    if sys.platform != "win32":
        return Path.home()
    import ctypes
    from ctypes import wintypes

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


def _existing_host_endpoints(wez_dir: Path) -> list[str]:
    if not wez_dir.is_dir():
        return []
    found: list[str] = []
    for entry in wez_dir.iterdir():
        name = entry.name
        if name.endswith((".txt", ".log")):
            continue
        if (
            name == "sock"
            or name.startswith(("gui-sock-", "wezterm-mux-", "default-org.wezfurlong.wezterm"))
        ):
            found.append(name)
    return sorted(found)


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
    # Verify a runner-provisioned disposable Windows profile with no existing endpoints before touching anything.
    profile_home = _windows_known_profile_dir().resolve()
    _assert_disposable_windows_profile(profile_home)
    wez_dir = profile_home / ".local" / "share" / "wezterm"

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
        pytest.skip("a live WezTerm mux is already serving the profile default socket")

    wez_dir.mkdir(parents=True, exist_ok=True)
    fixture_cwd = tmp_path / f"wezterm-fixture-{secrets.token_hex(6)}"
    fixture_cwd.mkdir(parents=True)
    token = secrets.token_hex(4)
    fixture_logs = [
        wez_dir / f"wezterm-mux-server.exe-log-fixture-{token}.txt",
        wez_dir / f"wezterm.exe-log-fixture-{token}.txt",
    ]
    for log_path in fixture_logs:
        log_path.write_text("fixture log\n", encoding="utf-8")

    mux_proc, job = spawn_sync_in_kill_on_close_job(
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
        require_job=True,
        allow_breakaway=False,
        env=probe_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **no_window_kwargs(),
    )
    assert job is not None
    sock_path = wez_dir / "sock"
    created_sock_identity: tuple[int, int, int] | None = None
    try:
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            if sock_path.exists():
                st = sock_path.lstat()
                created_sock_identity = (st.st_dev, st.st_ino, st.st_ctime_ns)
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
        job.terminate_and_wait(10.0)
        mux_proc.wait(timeout=5)
        if created_sock_identity is not None:
            try:
                current = sock_path.lstat()
                if (current.st_dev, current.st_ino, current.st_ctime_ns) == created_sock_identity:
                    sock_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        for log_path in fixture_logs:
            log_path.unlink(missing_ok=True)
