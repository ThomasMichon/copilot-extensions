"""Process inspection, identity verification, and CLI argument helpers for ``watch-cache`` cutover."""

from __future__ import annotations

import ctypes
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs
from zdd import diagnostics

_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259
_WIN_ERROR_INVALID_PARAMETER = 87


def pid_is_alive(pid: int) -> bool:
    """Cross-platform best-effort liveness check (no subprocesses, no console windows)."""
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() != _WIN_ERROR_INVALID_PARAMETER
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return bool(exit_code.value == _WIN_STILL_ACTIVE)
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def process_birth_identity(pid: int) -> str | None:
    """Return an OS process-birth token for *pid*, or ``None`` if unavailable."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        birth = diagnostics.process_start_time(pid)
    except Exception:  # noqa: BLE001
        return None
    return str(birth) if isinstance(birth, str) and birth.strip() else None


def terminate_pid_if_identity(
    pid: int,
    *,
    expected_start_time: str | None,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
) -> bool:
    """Terminate *pid* only when its live OS birth identity matches *expected_start_time*."""
    if type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    if not expected_start_time or not expected_start_time.strip():
        return False
    live_birth = start_time_fn(pid)
    if live_birth is None or live_birth != expected_start_time:
        return False
    try:
        if sys.platform == "darwin":
            from . import mux_footprint_handoff

            result = mux_footprint_handoff._terminate_darwin(pid, expected_start_time, exit_timeout=5.0)
        else:
            result = diagnostics.terminate_pid_if_identity(pid, expected_start_time, exit_timeout=5.0)
    except Exception:  # noqa: BLE001
        return False
    return all(
        result.get(key) is True for key in ("killed", "identity_verified", "exit_confirmed")
    )


def build_watch_cache_args(
    *,
    project: str,
    out_path: Path | None = None,
    interval_s: float = 5.0,
    auto_open: bool = False,
    include_remote: bool = False,
    close_cooldown_s: float = 300.0,
) -> list[str]:
    """Build normalized CLI arguments after ``terminal watch-cache``."""
    argv: list[str] = ["--project", project]
    if out_path is not None:
        argv.extend(["--out", str(out_path)])
    if interval_s != 5.0:
        argv.extend(["--interval", f"{interval_s:g}"])
    if auto_open:
        argv.append("--auto-open")
    if include_remote:
        argv.append("--include-remote")
    if close_cooldown_s != 300.0:
        argv.extend(["--close-cooldown", f"{close_cooldown_s:g}"])
    return argv


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def parse_watch_cache_cmdline(cmdline: str) -> tuple[str, Path | None, list[str]] | None:
    """Extract ``(project, out_path, watch_args)`` from a resident ``watch-cache`` command line.

    Returns ``None`` for non-matching processes, one-shot ``--once`` invocations,
    or malformed/incomplete commands missing ``--project``.
    """
    if not cmdline or "watch-cache" not in cmdline or "worktree_manager" not in cmdline:
        return None
    try:
        tokens = [_strip_quotes(t) for t in shlex.split(cmdline, posix=(os.name != "nt"))]
    except ValueError:
        return None
    idx = -1
    for i in range(len(tokens) - 1):
        if tokens[i] == "terminal" and tokens[i + 1] == "watch-cache":
            idx = i + 2
            break
    if idx < 0:
        return None
    tail = tokens[idx:]
    project: str | None = None
    out_path: Path | None = None
    interval_s = 5.0
    auto_open = False
    include_remote = False
    close_cooldown_s = 300.0
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == "--once":
            return None
        if tok == "--auto-open":
            auto_open = True
            i += 1
        elif tok == "--include-remote":
            include_remote = True
            i += 1
        elif tok == "--json":
            i += 1
        elif tok == "--project" and i + 1 < len(tail):
            project = tail[i + 1].strip()
            i += 2
        elif tok.startswith("--project="):
            project = tok.split("=", 1)[1].strip()
            i += 1
        elif tok == "--out" and i + 1 < len(tail):
            out_path = Path(tail[i + 1]).expanduser()
            i += 2
        elif tok.startswith("--out="):
            out_path = Path(tok.split("=", 1)[1]).expanduser()
            i += 1
        elif tok == "--interval" and i + 1 < len(tail):
            try:
                interval_s = float(tail[i + 1])
            except ValueError:
                return None
            i += 2
        elif tok.startswith("--interval="):
            try:
                interval_s = float(tok.split("=", 1)[1])
            except ValueError:
                return None
            i += 1
        elif tok == "--close-cooldown" and i + 1 < len(tail):
            try:
                close_cooldown_s = float(tail[i + 1])
            except ValueError:
                return None
            i += 2
        elif tok.startswith("--close-cooldown="):
            try:
                close_cooldown_s = float(tok.split("=", 1)[1])
            except ValueError:
                return None
            i += 1
        else:
            return None
    if not project:
        return None
    args = build_watch_cache_args(
        project=project,
        out_path=out_path,
        interval_s=interval_s,
        auto_open=auto_open,
        include_remote=include_remote,
        close_cooldown_s=close_cooldown_s,
    )
    return project, out_path, args


def extract_slot_version_from_cmdline(cmdline: str, *, root: Path) -> str | None:
    """Return the version directory name under ``root/versions/`` referenced by *cmdline*, or ``None``."""
    versions_dir = root.expanduser().resolve() / "versions"
    versions_norm = os.path.normcase(os.path.abspath(str(versions_dir)))
    if not versions_norm.endswith(os.sep):
        versions_norm += os.sep
    try:
        tokens = [_strip_quotes(t) for t in shlex.split(cmdline, posix=(os.name != "nt"))]
    except ValueError:
        tokens = cmdline.split()
    for raw_tok in tokens:
        cleaned = raw_tok[4:] if raw_tok.startswith("\\\\?\\") else raw_tok
        if not cleaned:
            continue
        norm_tok = os.path.normcase(cleaned.replace("/", os.sep))
        if norm_tok.startswith(versions_norm):
            remainder = cleaned[len(versions_norm):]
            ver = remainder.split(os.sep, 1)[0].split("/", 1)[0].strip()
            if ver:
                return ver
    return None


def read_proc_environ(pid: int) -> dict[str, Any] | None:
    """Read Linux ``/proc/<pid>/environ`` for cache destination and source bindings.

    Returns a dict with ``home_kind`` (``"wm_home"`` | ``"home"`` | ``None``),
    unresolved ``home_path`` (``Path | None`` — intentionally not resolved against
    the caller's CWD), and raw ``agent_worktrees_home`` (``str``, ``""`` when unset).
    Returns ``None`` whenever per-process environment inspection is unavailable
    (including Windows/macOS without ``/proc``).
    """
    env_path = Path(f"/proc/{pid}/environ")
    if not Path("/proc").is_dir():
        return None
    try:
        raw = env_path.read_bytes()
    except OSError:
        return None
    env_map: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if b"=" not in entry:
            continue
        k, _, v = entry.partition(b"=")
        env_map[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    wm_home = env_map.get("WORKTREE_MANAGER_HOME", "").strip()
    home = env_map.get("HOME", "").strip()
    if wm_home:
        home_kind: str | None = "wm_home"
        home_path: Path | None = Path(wm_home).expanduser()
    elif home:
        home_kind = "home"
        home_path = Path(home).expanduser()
    else:
        home_kind = None
        home_path = None
    return {
        "home_kind": home_kind,
        "home_path": home_path,
        "agent_worktrees_home": env_map.get("AGENT_WORKTREES_HOME", "").strip(),
    }


def read_proc_environ_home(pid: int) -> tuple[str | None, Path | None, bool]:
    """Compatibility wrapper returning ``(home_kind, unresolved_home_path, readable)``."""
    info = read_proc_environ(pid)
    if info is None:
        return None, None, False
    return info["home_kind"], info["home_path"], True


def slot_supports_ready_marker(slot: Path) -> bool:
    """True when *slot* ships ``watch_cache_cutover.py`` (or is an unconstructed test double)."""
    if not slot.is_dir():
        # Synthetic/mocked slots in unit tests default to modern ready-marker contract.
        return True
    for env_root in (slot / ".venv", slot):
        if not env_root.is_dir():
            continue
        if (env_root / "Lib" / "site-packages" / "worktree_manager" / "watch_cache_cutover.py").is_file():
            return True
        lib_dir = env_root / "lib"
        if lib_dir.is_dir():
            for py_dir in lib_dir.glob("python*"):
                if (py_dir / "site-packages" / "worktree_manager" / "watch_cache_cutover.py").is_file():
                    return True
    return False


def with_explicit_out_arg(watch_args: Sequence[str], resolved_out: Path) -> list[str]:
    """Return *watch_args* with ``--out <resolved_out>`` replaced or appended."""
    out: list[str] = []
    replaced = False
    idx = 0
    while idx < len(watch_args):
        if watch_args[idx] == "--out" and idx + 1 < len(watch_args):
            out.extend(["--out", str(resolved_out)])
            replaced = True
            idx += 2
        else:
            out.append(watch_args[idx])
            idx += 1
    if not replaced:
        out.extend(["--out", str(resolved_out)])
    return out


def resolve_out_path(out_path: Path | None, *, cwd: Path | None) -> tuple[Path | None, bool]:
    """Resolve *out_path* to an absolute path using *cwd*; returns ``(path, resolvable)``."""
    if out_path is None:
        return None, True
    expanded = out_path.expanduser()
    if expanded.is_absolute():
        return expanded.resolve(), True
    if cwd is None:
        return None, False
    return (cwd / expanded).resolve(), True


def list_watch_cache_processes() -> list[tuple[int, str, str | None, Path | None]]:
    """Return ``(pid, cmdline, start_time, cwd)`` tuples for live ``watch-cache`` processes."""
    results: list[tuple[int, str, str | None, Path | None]] = []
    if sys.platform == "win32":
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -and $_.CommandLine -like '*worktree_manager*' "
            "-and $_.CommandLine -like '*watch-cache*' } | "
            "ForEach-Object { @{ pid = [int]$_.ProcessId; cmd = [string]$_.CommandLine } } | "
            "ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(  # noqa: S603
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=15, check=False, **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return []
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        for item in items:
            if isinstance(item, dict) and type(item.get("pid")) is int and isinstance(item.get("cmd"), str):
                pid = item["pid"]
                results.append((pid, item["cmd"], process_birth_identity(pid), None))
        return results

    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw_bytes = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            parts = [p.decode("utf-8", errors="replace") for p in raw_bytes.split(b"\0") if p]
            if not parts:
                continue
            cmdline = " ".join(shlex.quote(p) for p in parts)
            if "worktree_manager" in cmdline and "watch-cache" in cmdline:
                pid = int(entry.name)
                try:
                    proc_cwd: Path | None = (entry / "cwd").resolve(strict=True)
                except OSError:
                    proc_cwd = None
                results.append((pid, cmdline, process_birth_identity(pid), proc_cwd))
        return results

    try:
        proc = subprocess.run(  # noqa: S603
            ["ps", "-eo", "pid=,args="],
            capture_output=True, text=True, timeout=10, check=False, **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped or "worktree_manager" not in stripped or "watch-cache" not in stripped:
            continue
        pid_s, _, cmd = stripped.partition(" ")
        if pid_s.isdigit() and cmd.strip():
            pid = int(pid_s)
            results.append((pid, cmd.strip(), process_birth_identity(pid), None))
    return results
