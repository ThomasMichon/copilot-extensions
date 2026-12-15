"""WezTerm visible GUI discovery, socket probing, and detached cold-launch helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

from agent_procutil import detached_kwargs

if TYPE_CHECKING:
    from .terminal_control_wezterm import WezTermCliBackend

NESTED_MUX_ENV_VARS: tuple[str, ...] = (
    "TMUX",
    "TMUX_PANE",
    "PSMUX_SESSION",
    "PSMUX_TARGET_SESSION",
    "PSMUX_CLAUDE_TEAMMATE_MODE",
)


def is_gui_socket(sock_path: Path | None) -> bool:
    """Return True when *sock_path* names a visible WezTerm GUI socket (``gui-sock-*``)."""
    return sock_path is not None and sock_path.name.startswith("gui-sock-")


def discover_gui_binary(backend: WezTermCliBackend) -> str | None:
    """Locate sibling ``wezterm-gui`` binary for *backend* (or on PATH when unpinned)."""
    gui_name = "wezterm-gui.exe" if os.name == "nt" else "wezterm-gui"
    binary = backend.executable_path()
    if binary:
        bin_path = Path(binary)
        sibling = bin_path.parent / gui_name
        if sibling.is_file():
            return str(sibling)
        if backend._executable is not None:
            return None
    return shutil.which("wezterm-gui")


def probe_existing_gui_sockets(
    backend: WezTermCliBackend,
    *,
    deadline: float,
) -> tuple[Path, str] | None:
    """Probe multiple ``gui-sock-*`` files read-only, pruning dead sockets and reusing a unique live GUI."""
    from .terminal_control_wezterm import TerminalControlError

    gui_candidates = [c for c in backend._discover_candidate_sockets() if is_gui_socket(c)]
    if not gui_candidates:
        return None
    live_guis: list[tuple[Path, str]] = []
    unconfirmed_guis = 0
    saw_timeout = False
    for cand in gui_candidates:
        key = backend._socket_key(cand)
        if key is None:
            continue
        rem = deadline - time.monotonic()
        if rem < 0.15:
            raise TerminalControlError(
                "operation budget exhausted while probing multiple WezTerm GUI sockets",
                code="timeout",
            )
        probe_env = dict(os.environ)
        probe_env["WEZTERM_UNIX_SOCKET"] = str(cand.resolve())
        try:
            backend._run_cli(
                ["list", "--format", "json"],
                no_auto_start=True,
                timeout_s=min(rem, 1.5),
                allow_socket_rediscovery=False,
                pinned_env=probe_env,
                use_pinned_env=True,
            )
        except TerminalControlError as exc:
            if exc.code == "command-failed" and backend._is_pre_connect_refusal(str(exc)):
                backend._dead_sockets.add(key)
            else:
                unconfirmed_guis += 1
                if exc.code == "timeout":
                    saw_timeout = True
            continue
        live_guis.append((cand, key))
    if len(live_guis) > 1:
        raise TerminalControlError(
            "multiple live WezTerm GUI sockets are active; set WEZTERM_UNIX_SOCKET explicitly",
            code="unavailable",
        )
    if unconfirmed_guis > 0:
        raise TerminalControlError(
            "could not verify all WezTerm GUI sockets unambiguously; set WEZTERM_UNIX_SOCKET explicitly",
            code="timeout" if saw_timeout else "unavailable",
        )
    if len(live_guis) == 1:
        backend._preferred_gui_socket = live_guis[0][0]
        return live_guis[0]
    return None


def cold_launch_gui(
    backend: WezTermCliBackend,
    *,
    deadline: float,
) -> tuple[Path, str] | None:
    """Start visible ``wezterm-gui`` detached and wait for its ``gui-sock-*`` (or delegated reuse)."""
    from .terminal_control_wezterm import TerminalControlError

    if backend._gui_spawner is None and backend._runner is not subprocess.run:
        return None
    gui_bin = discover_gui_binary(backend)
    if not gui_bin:
        return None
    existing_keys = {
        key for p in backend._discover_candidate_sockets()
        if (key := backend._socket_key(p)) is not None
    }
    clean_env = dict(os.environ)
    for key in ("WEZTERM_UNIX_SOCKET", "WEZTERM_PANE", *NESTED_MUX_ENV_VARS):
        clean_env.pop(key, None)
    spawner = backend._gui_spawner if backend._gui_spawner is not None else subprocess.Popen
    try:
        proc = spawner(
            [gui_bin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=clean_env,
            **detached_kwargs(breakaway=True),
        )
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 5:
            raise TerminalControlError(
                f"wezterm-gui cannot launch with independent lifetime inside a restricted Windows Job "
                f"({exc}); route through resident status-monitor instead of --direct",
                code="backend-unavailable",
            ) from exc
        raise TerminalControlError(
            f"wezterm-gui could not be launched: {exc}",
            code="backend-unavailable",
        ) from exc
    pid = getattr(proc, "pid", None)
    preferred_name = f"gui-sock-{pid}" if isinstance(pid, int) and pid > 0 else None
    wait_until = min(deadline - 0.5, time.monotonic() + 8.0)
    while True:
        candidates = backend._discover_candidate_sockets()
        if preferred_name:
            for cand in candidates:
                if cand.name == preferred_name:
                    key = backend._socket_key(cand)
                    if key is not None:
                        backend._preferred_gui_socket = cand
                        return cand, key
        for cand in candidates:
            if cand.name.startswith("gui-sock-"):
                key = backend._socket_key(cand)
                if key is not None and key not in existing_keys:
                    backend._preferred_gui_socket = cand
                    return cand, key
        rc = proc.poll() if hasattr(proc, "poll") else None
        if rc is not None:
            if rc != 0:
                raise TerminalControlError(
                    f"wezterm-gui failed during cold launch: exit code {rc}",
                    code="command-failed",
                )
            # wezterm-gui exited 0 without creating a new socket (delegated to an existing GUI).
            reused = probe_existing_gui_sockets(backend, deadline=deadline)
            if reused is not None:
                return reused
        if time.monotonic() >= wait_until:
            raise TerminalControlError(
                "wezterm-gui started but no gui-sock-* became ready before timeout",
                code="timeout",
            )
        time.sleep(min(0.15, max(0.02, wait_until - time.monotonic())))


def spawn_into_cold_gui(
    backend: WezTermCliBackend,
    *,
    subargs: list[str],
    deadline: float,
) -> tuple[str, str, dict[str, str]] | None:
    """Cold-launch visible ``wezterm-gui`` and spawn *subargs* into its socket with race retry."""
    from .terminal_control_wezterm import TerminalControlError

    launched = cold_launch_gui(backend, deadline=deadline)
    if launched is None:
        return None
    gui_sock, gui_inc = launched
    gui_env = dict(os.environ)
    gui_env["WEZTERM_UNIX_SOCKET"] = str(gui_sock.resolve())
    connect_until = min(deadline, time.monotonic() + 3.0)
    while True:
        rem = deadline - time.monotonic()
        if rem < 0.05:
            raise TerminalControlError(
                "operation budget exhausted waiting for newly launched wezterm-gui socket",
                code="timeout",
            )
        try:
            raw_out = backend._run_cli(
                subargs,
                no_auto_start=True,
                timeout_s=rem,
                allow_socket_rediscovery=False,
                pinned_env=gui_env,
                use_pinned_env=True,
            ).strip()
            return raw_out, gui_inc, gui_env
        except TerminalControlError as exc:
            if (
                exc.code == "command-failed"
                and backend._is_pre_connect_refusal(str(exc))
                and time.monotonic() < connect_until
            ):
                time.sleep(min(0.15, max(0.02, connect_until - time.monotonic())))
                continue
            raise
