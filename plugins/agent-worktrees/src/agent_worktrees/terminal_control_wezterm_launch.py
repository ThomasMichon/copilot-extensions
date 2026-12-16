"""WezTerm visible GUI discovery, socket probing, and detached cold-launch helpers."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from agent_procutil import detached_kwargs

if TYPE_CHECKING:
    from .terminal_control_wezterm import WezTermCliBackend

_GUI_SOCK_PID_RE = re.compile(r"^gui-sock-(\d+)$")
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_INVALID_PARAMETER = 87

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


def extract_gui_socket_pid(sock_path: Path) -> int | None:
    """Extract the positive integer PID from a ``gui-sock-<pid>`` filename, or ``None``."""
    match = _GUI_SOCK_PID_RE.fullmatch(sock_path.name)
    if match is None:
        return None
    pid = int(match.group(1))
    return pid if pid > 0 else None


def is_pid_alive(pid: int) -> bool | None:
    """Best-effort OS check: ``True`` running, ``False`` definitely exited, ``None`` indeterminate."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = ctypes.get_last_error()
                if err == _WIN_ERROR_INVALID_PARAMETER:
                    return False
                if err == _WIN_ERROR_ACCESS_DENIED:
                    return None
                return None
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return bool(exit_code.value == _WIN_STILL_ACTIVE)
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return None
    except OSError:
        return None


def query_focused_pane_ids(
    backend: WezTermCliBackend,
    *,
    pinned_env: dict[str, str] | None,
    use_pinned_env: bool,
    timeout_s: float,
) -> set[int] | None:
    """Query ``wezterm cli list-clients --format json`` best-effort for true focused pane IDs."""
    from .terminal_control_wezterm import TerminalControlError

    if timeout_s < 0.15:
        return None
    try:
        raw_out = backend._run_cli(
            ["list-clients", "--format", "json"],
            no_auto_start=True,
            timeout_s=min(timeout_s, 1.0),
            allow_socket_rediscovery=False,
            pinned_env=pinned_env,
            use_pinned_env=use_pinned_env,
        )
    except TerminalControlError:
        return None
    if not raw_out.strip():
        return None
    try:
        parsed = json.loads(raw_out)
    except ValueError:
        return None
    if not isinstance(parsed, list):
        return None
    focused: set[int] = set()
    for client in parsed:
        if not isinstance(client, dict):
            continue
        pid = client.get("focused_pane_id")
        if type(pid) is int and pid >= 0:
            focused.add(pid)
    return focused if focused else None


def discover_live_sockets(backend: WezTermCliBackend) -> tuple[list[Path], bool]:
    """Scan all candidate WezTerm socket directories, pruning dead ``gui-sock-<pid>`` files.

    Continues into fallback directories (e.g. XDG -> home) when an earlier directory
    contains only dead sockets. Returns ``(live_candidates, saw_dead_gui_on_disk)``.
    """
    candidate_dirs: list[Path] = []
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        candidate_dirs.append(Path(xdg) / "wezterm")
    candidate_dirs.append(Path.home() / ".local" / "share" / "wezterm")
    saw_dead_gui = False
    for directory in candidate_dirs:
        try:
            if not directory.is_dir():
                continue
            socks = sorted(
                p for p in directory.iterdir()
                if backend._is_candidate_socket(p)
            )
        except OSError:
            continue
        live: list[Path] = []
        for p in socks:
            key = backend._socket_key(p)
            if key in backend._dead_sockets:
                if is_gui_socket(p):
                    saw_dead_gui = True
                continue
            if backend._pid_alive is not None and is_gui_socket(p):
                pid = extract_gui_socket_pid(p)
                if pid is not None and backend._pid_alive(pid) is False:
                    if key is not None:
                        backend._dead_sockets.add(key)
                    saw_dead_gui = True
                    continue
            live.append(p)
        if live:
            return live, saw_dead_gui
    return [], saw_dead_gui


def probe_native_mux_sockets(
    backend: WezTermCliBackend,
    *,
    deadline: float,
) -> tuple[Path, str, str] | None:
    """Probe native WezTerm mux sockets (``sock`` / ``default-org.wezfurlong.wezterm*``) read-only.

    Returns ``(socket_path, socket_key, raw_list_json)`` for the first responsive
    candidate so callers can reuse the already-fetched pane listing without a second
    CLI invocation. Skips resolved incarnations already excluded in ``_dead_sockets``
    (including macOS ``default-<class>`` symlinks pointing at an exited ``gui-sock-<pid>``)
    and continues past pre-connect refusals so a stale alias never hides a live ``sock``.
    """
    import stat as _stat
    from .terminal_control_wezterm import TerminalControlError

    candidate_dirs: list[Path] = []
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        candidate_dirs.append(Path(xdg) / "wezterm")
    candidate_dirs.append(Path.home() / ".local" / "share" / "wezterm")
    candidates: list[Path] = []
    seen_keys: set[str] = set()
    for directory in candidate_dirs:
        try:
            if not directory.is_dir():
                continue
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for p in entries:
            name = p.name
            if name != "sock" and not name.startswith("default-org.wezfurlong.wezterm"):
                continue
            if name.endswith((".txt", ".log")):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if os.name != "nt":
                if not _stat.S_ISSOCK(st.st_mode):
                    continue
            elif _stat.S_ISDIR(st.st_mode):
                continue
            key = backend._socket_key(p)
            if key is None or key in backend._dead_sockets or key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append(p)
    for cand in candidates:
        rem = deadline - time.monotonic()
        if rem < 0.15:
            raise TerminalControlError(
                "operation budget exhausted while probing native WezTerm mux sockets",
                code="timeout",
            )
        key = backend._socket_key(cand)
        if key is None or key in backend._dead_sockets:
            continue
        probe_env = dict(os.environ)
        probe_env["WEZTERM_UNIX_SOCKET"] = str(cand.resolve())
        try:
            raw_out = backend._run_cli(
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
                continue
            raise
        return cand, key, raw_out
    return None


def resolve_list_socket_env(
    backend: WezTermCliBackend,
    *,
    deadline: float,
    allow_socket_rediscovery: bool,
) -> tuple[dict[str, str] | None, bool, str | None, str | None]:
    """Resolve an unambiguous live GUI or native mux socket env (and any prefetched list JSON)."""
    from .terminal_control_wezterm import TerminalControlError

    pruned_all, saw_dead_gui = discover_live_sockets(backend)
    if not pruned_all and saw_dead_gui:
        native_hit = probe_native_mux_sockets(backend, deadline=deadline)
        if native_hit is None:
            raise TerminalControlError(
                "no live WezTerm GUI socket found (only stale exited gui-sock-* present)",
                code="unavailable",
            )
        native_sock, native_key, native_raw = native_hit
        env = dict(os.environ)
        env["WEZTERM_UNIX_SOCKET"] = str(native_sock.resolve())
        return env, True, native_key, native_raw

    sel_sock, _, _ = backend._select_socket()
    if sel_sock is not None and backend._socket_key(sel_sock) in backend._dead_sockets:
        sel_sock = None
    if sel_sock is not None:
        return None, False, None, None

    gui_cands = [c for c in pruned_all if is_gui_socket(c)]
    if len(gui_cands) >= 2 and allow_socket_rediscovery:
        reused = _probe_existing_gui_sockets_with_output(backend, deadline=deadline)
        if reused is not None:
            env = dict(os.environ)
            env["WEZTERM_UNIX_SOCKET"] = str(reused[0].resolve())
            return env, True, reused[1], reused[2]
        rem_after, _ = discover_live_sockets(backend)
        if not rem_after:
            native_hit = probe_native_mux_sockets(backend, deadline=deadline)
            if native_hit is None:
                raise TerminalControlError(
                    "no live WezTerm GUI socket found (all gui-sock-* refused connection)",
                    code="unavailable",
                )
            native_sock, native_key, native_raw = native_hit
            env = dict(os.environ)
            env["WEZTERM_UNIX_SOCKET"] = str(native_sock.resolve())
            return env, True, native_key, native_raw
    elif len(gui_cands) == 1:
        env = dict(os.environ)
        env["WEZTERM_UNIX_SOCKET"] = str(gui_cands[0].resolve())
        return env, True, backend._socket_key(gui_cands[0]), None
    return None, False, None, None


def resolve_focused_pane_ids(
    backend: WezTermCliBackend,
    *,
    expected_incarnation: str | None = None,
    timeout_s: float | None = None,
) -> set[int] | None:
    """Resolve active socket env and query focused pane IDs via ``list-clients``."""
    focus_env: dict[str, str] | None = None
    use_pinned = False
    cur_sock, cur_inc, _ = backend._select_socket()
    if expected_incarnation is not None:
        if cur_sock is None or cur_inc != expected_incarnation:
            return None
    if cur_sock is not None:
        focus_env = dict(os.environ)
        focus_env["WEZTERM_UNIX_SOCKET"] = str(cur_sock.resolve())
        use_pinned = True
    return query_focused_pane_ids(
        backend,
        pinned_env=focus_env,
        use_pinned_env=use_pinned,
        timeout_s=backend._timeout_s if timeout_s is None else max(0.05, float(timeout_s)),
    )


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


def _probe_existing_gui_sockets_with_output(
    backend: WezTermCliBackend,
    *,
    deadline: float,
) -> tuple[Path, str, str] | None:
    """Probe multiple ``gui-sock-*`` files read-only and return ``(path, key, raw_list_json)``."""
    from .terminal_control_wezterm import TerminalControlError

    live_candidates, _ = discover_live_sockets(backend)
    gui_candidates = [c for c in live_candidates if is_gui_socket(c)]
    if not gui_candidates:
        return None
    live_guis: list[tuple[Path, str, str]] = []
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
            raw_out = backend._run_cli(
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
        live_guis.append((cand, key, raw_out))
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


def probe_existing_gui_sockets(
    backend: WezTermCliBackend,
    *,
    deadline: float,
) -> tuple[Path, str] | None:
    """Probe multiple ``gui-sock-*`` files read-only, pruning dead sockets and reusing a unique live GUI."""
    hit = _probe_existing_gui_sockets_with_output(backend, deadline=deadline)
    return (hit[0], hit[1]) if hit is not None else None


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
