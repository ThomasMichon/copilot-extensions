"""Whether a Copilot session's process is running: live, dead, or unknown.

Decisions that act on a session being gone (taking over a worktree's head,
resuming its conversation in a new process) need proof, not a failed probe:
an unreadable lock directory, an access-denied process query, or a platform
without a process-identity probe is ``unknown``, never ``dead``.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import platform
import stat
import sys
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from . import locks, sessions

Liveness = Literal["live", "dead", "unknown"]
NATIVE_BINDING_PROOF = "inuse-hold-v1"
NON_INTERACTIVE_PROMPT_MARKER = "agent-worktrees-non-interactive.json"
_MAX_PROMPT_MARKER_BYTES = 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_MAX_BINDING_DESCRIPTORS = 1024

_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87  # OpenProcess on a PID that doesn't exist
_WINDOWS_EPOCH_DIFF_100NS = 116444736000000000
_LOCK_BIRTH_TOLERANCE_SECONDS = 5.0
_WINDOWS_CLI_EXES = frozenset({"copilot.exe", "copilot"})
_WINDOWS_NODE_EXES = frozenset({"node.exe", "node", "nodejs.exe", "nodejs"})
_ELECTRON_SUBPROCESS_FLAGS = frozenset({
    "--type=renderer",
    "--type=gpu-process",
    "--type=utility",
})
_COPILOT_VALUE_OPTIONS = frozenset({
    "-c", "-i", "-n", "-p", "-r",
    "--add-dir", "--add-github-mcp-tool", "--add-github-mcp-toolset",
    "--additional-mcp-config", "--agent", "--allow-tool", "--allow-url",
    "--attachment", "--auto-tier", "--available-tools", "--bash-env",
    "--choice", "--config-dir", "--connect", "--context", "--decision",
    "--deny-tool", "--deny-url", "--disable-mcp-server", "--dynamic-retrieval",
    "--enable-mcp-server", "--excluded-tools", "--extension-preload",
    "--extension-sdk-path", "--interactive", "--log-dir", "--log-level",
    "--max-ai-credits", "--max-autopilot-continues", "--mcp-github-auth",
    "--mode", "--model", "--mouse", "--name", "--output-format",
    "--plugin-dir", "--prompt", "--reasoning-effort", "--resume",
    "--secret-env-vars", "--session-id", "--share", "--stream",
    "--usage-output-file",
})
_COPILOT_SHORT_VALUE_FLAGS = frozenset({"C", "i", "n", "p", "r"})
_NODE_VALUE_OPTIONS = frozenset({
    "-C", "-r", "--conditions", "--env-file", "--env-file-if-exists",
    "--experimental-config-file", "--experimental-loader", "--icu-data-dir",
    "--import", "--loader", "--openssl-config", "--redirect-warnings",
    "--require", "--title",
})


def _darwin_procargs2(pid: int) -> tuple[bytes, list[bytes]] | None:
    """Read one PID's bounded KERN_PROCARGS2 payload, excluding environment data."""
    import ctypes

    try:
        query = ctypes.CDLL(None, use_errno=True).sysctl
        query.argtypes = [
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
        ]
        query.restype = ctypes.c_int
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, exact PID
        size = ctypes.c_size_t()
        if query(mib, 3, None, ctypes.byref(size), None, 0) != 0 or not 4 < size.value <= 1 << 20:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if (
            query(mib, 3, buffer, ctypes.byref(size), None, 0) != 0
            or not 4 < size.value <= len(buffer)
        ):
            return None
        payload = buffer.raw[:size.value]
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    argc = int.from_bytes(payload[:4], sys.byteorder, signed=True)
    if not 0 < argc <= 4096:
        return None
    executable, separator, remaining = payload[4:].partition(b"\0")
    if not executable or not separator:
        return None
    remaining = remaining.lstrip(b"\0")
    arguments: list[bytes] = []
    for _ in range(argc):
        argument, separator, remaining = remaining.partition(b"\0")
        if not separator:
            return None
        arguments.append(argument)
    return executable, arguments


def _darwin_copilot_pid_state(pid: int) -> bool | None:
    import posixpath

    procargs = _darwin_procargs2(pid)
    if procargs is None:
        return None
    executable, arguments = procargs
    executable_name = executable.rsplit(b"/", 1)[-1].lower()
    if executable_name == b"copilot":
        return True
    if executable_name not in {b"node", b"nodejs"}:
        return False
    if len(arguments) < 2 or not arguments[1] or arguments[1].startswith(b"-"):
        return None
    entrypoint = os.fsdecode(arguments[1])
    if not posixpath.isabs(entrypoint):
        return None
    try:
        resolved = posixpath.normpath(os.path.realpath(entrypoint, strict=True))
    except (OSError, ValueError):
        return None
    return resolved.split("/")[-3:] == ["@github", "copilot", "npm-loader.js"]


def _windows_process_cmdline(pid: int) -> str | None:
    """Read a Windows process command line lazily without importing WinDLL on POSIX."""
    if sys.platform != "win32":
        return None
    from . import windows_process_census

    return windows_process_census.command_line(pid)


def _split_windows_cmdline(cmdline: str) -> list[str]:
    """Decode a Windows process command line using CommandLineToArgvW quoting rules."""
    tokens: list[str] = []
    n = len(cmdline)
    i = 0
    while i < n:
        while i < n and cmdline[i] in " \t":
            i += 1
        if i >= n:
            break
        if not tokens:
            # CommandLineToArgvW parses argv[0] without backslash escaping.
            buf: list[str] = []
            in_quotes = False
            while i < n and (in_quotes or cmdline[i] not in " \t"):
                ch = cmdline[i]
                if ch == '"':
                    in_quotes = not in_quotes
                else:
                    buf.append(ch)
                i += 1
            tokens.append("".join(buf))
            continue
        buf = []
        in_quotes = False
        while i < n:
            ch = cmdline[i]
            if ch in " \t" and not in_quotes:
                break
            if ch == "\\":
                slashes = 0
                while i < n and cmdline[i] == "\\":
                    slashes += 1
                    i += 1
                if i < n and cmdline[i] == '"':
                    buf.append("\\" * (slashes // 2))
                    if slashes % 2 == 1:
                        buf.append('"')
                    else:
                        in_quotes = not in_quotes
                    i += 1
                else:
                    buf.append("\\" * slashes)
            elif ch == '"':
                if in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            else:
                buf.append(ch)
                i += 1
        tokens.append("".join(buf))
    return tokens


def _is_windows_copilot_cli_exe(exe_name: str) -> bool:
    """Match ``copilot.exe``, ``copilot``, or retained ``copilot.exe.old-*`` update images."""
    return (
        exe_name in _WINDOWS_CLI_EXES
        or exe_name == "copilot.exe.old"
        or exe_name.startswith("copilot.exe.old-")
    )


def _process_argv(pid: int) -> list[str] | None:
    """Read argv without guessing when the process or platform cannot supply it."""
    try:
        if sys.platform == "win32":
            cmdline = _windows_process_cmdline(pid)
            return (_split_windows_cmdline(cmdline) or None) if cmdline else None
        if sys.platform.startswith("linux"):
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if raw:
                return [arg.decode("utf-8", "surrogateescape") for arg in raw.removesuffix(b"\0").split(b"\0")]
        if sys.platform == "darwin":
            procargs = _darwin_procargs2(pid)
            if procargs is not None:
                executable, arguments = procargs
                return [os.fsdecode(executable), *(os.fsdecode(arg) for arg in arguments[1:])]
    except Exception:
        # Native probes can fail during process exit or when access is denied.
        pass
    return None


def _is_npm_loader(script: str) -> bool:
    def loader_suffix(path: str) -> bool:
        return path.replace("\\", "/").casefold().split("/")[-3:] == [
            "@github", "copilot", "npm-loader.js",
        ]

    if loader_suffix(script):
        return True
    try:
        return loader_suffix(os.path.realpath(script, strict=True))
    except (OSError, ValueError):
        return False


def _copilot_cli_args_from_argv(argv: Sequence[str]) -> list[str] | None:
    if not argv:
        return None
    exe = argv[0].replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if _is_windows_copilot_cli_exe(exe):
        return list(argv[1:])
    if exe not in _WINDOWS_NODE_EXES:
        return None
    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            idx += 1
            break
        if not tok.startswith("-"):
            break
        # Eval, print and stdin modes do not execute the following argument as a script.
        if tok.partition("=")[0] in {"-", "-e", "-p", "--eval", "--print"}:
            return None
        idx += 2 if tok in _NODE_VALUE_OPTIONS else 1
    if idx < len(argv) and not argv[idx].startswith("-") and _is_npm_loader(argv[idx]):
        return list(argv[idx + 1:])
    return None


def argv_is_non_interactive_prompt(argv: Sequence[str]) -> bool:
    """Recognize prompt-only options; interactive/ACP modes take precedence."""
    cli_args = _copilot_cli_args_from_argv(argv)
    if cli_args is None:
        return False
    saw_prompt = False
    saw_interactive_or_acp = False
    idx = 0
    while idx < len(cli_args):
        tok = cli_args[idx]
        if tok == "--":
            break
        flag_name, has_eq, _ = tok.partition("=")
        if flag_name in {"-p", "--prompt"}:
            saw_prompt = True
            if not has_eq:
                idx += 1
        elif flag_name in {"-i", "--interactive"}:
            saw_interactive_or_acp = True
            if not has_eq:
                idx += 1
        elif flag_name == "--acp":
            saw_interactive_or_acp = True
        elif tok.startswith("-") and not tok.startswith("--"):
            for offset, flag in enumerate(tok[1:], start=1):
                if flag == "=":
                    break
                if flag == "p":
                    saw_prompt = True
                elif flag == "i":
                    saw_interactive_or_acp = True
                if flag in _COPILOT_SHORT_VALUE_FLAGS:
                    if offset == len(tok) - 1 and (
                        flag != "r"
                        or (idx + 1 < len(cli_args) and not cli_args[idx + 1].startswith("-"))
                    ):
                        idx += 1
                    break
        elif tok == "--resume":
            if idx + 1 < len(cli_args) and not cli_args[idx + 1].startswith("-"):
                idx += 1
        elif tok in _COPILOT_VALUE_OPTIONS:
            idx += 1
        idx += 1
    return saw_prompt and not saw_interactive_or_acp


def _current_process_ancestors() -> list[int]:
    """Bounded nearest-first ancestry for hooks running in their own process."""
    if sys.platform != "win32" and not sys.platform.startswith("linux"):
        return []
    chain: list[int] = []
    try:
        from . import procs

        pid = os.getpid()
        seen = {pid}
        for _ in range(16):
            parent = procs.parent_pid(pid)
            if parent is None or parent <= 0 or parent in seen:
                break
            chain.append(parent)
            seen.add(parent)
            pid = parent
    except Exception:
        pass
    return chain


def _hook_ancestors(payload: dict[str, Any] | None) -> list[int]:
    meta = payload.get("_agentWorktrees") if isinstance(payload, dict) else None
    chain: list[int] = []
    if isinstance(meta, dict):
        for key in ("terminal", "nativeSource"):
            section = meta.get(key)
            entries = section.get("ancestors") if isinstance(section, dict) else None
            if not isinstance(entries, list):
                continue
            for item in entries:
                pid = item.get("pid") if isinstance(item, dict) else item
                if type(pid) is int and pid > 0 and pid not in chain:
                    chain.append(pid)
                    if len(chain) == 32:
                        return chain
    return chain


def pid_is_non_interactive_prompt(pid: int) -> bool:
    """Check one already-verified Copilot PID without rescanning session locks."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    argv = _process_argv(pid)
    return argv is not None and argv_is_non_interactive_prompt(argv)


def session_is_non_interactive_prompt(
    session_id: str | None, *,
    pid: int | None = None,
    payload: dict[str, Any] | None = None,
    resident: bool = False,
) -> bool:
    """Inspect the starting session's Copilot process, not an outer launcher."""
    from . import terminal_identity

    ancestors = _hook_ancestors(payload)
    if not ancestors and not resident and payload is not None:
        ancestors = _current_process_ancestors()

    live_locks: dict[int, str] = {}
    try:
        session_dir = terminal_identity._safe_session_dir(session_id)
        if session_dir is not None and session_dir.is_dir() and not sessions._is_detached_session(session_dir):
            live_locks = terminal_identity._live_lock_pids(session_dir)
    except OSError:
        pass
    exact_pid = next((ancestor for ancestor in ancestors if ancestor in live_locks), None)
    if exact_pid is None and len(live_locks) == 1:
        exact_pid = next(iter(live_locks))
    if exact_pid is None and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        exact_pid = pid
    if exact_pid is not None:
        return pid_is_non_interactive_prompt(exact_pid)

    for ancestor in ancestors:
        argv = _process_argv(ancestor)
        if argv is None:
            # This could be an unreadable inner Copilot. Do not infer its mode from its parent.
            return False
        if _copilot_cli_args_from_argv(argv) is not None:
            return argv_is_non_interactive_prompt(argv)
    return False


def _is_reparse_or_link(info: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    )


def _write_prompt_marker(session_id: str | None, mode: Literal["non-interactive-prompt", "authorized"]) -> bool:
    """Atomically persist one prompt-classification state in the session's own directory."""
    from . import terminal_identity

    try:
        session_dir = terminal_identity._safe_session_dir(session_id)
        if session_dir is None:
            return False
        dir_info = session_dir.lstat()
        if _is_reparse_or_link(dir_info) or not stat.S_ISDIR(dir_info.st_mode):
            return False
        target = session_dir / NON_INTERACTIVE_PROMPT_MARKER
        try:
            target_info = target.lstat()
        except FileNotFoundError:
            target_info = None
        if target_info is not None and (
            _is_reparse_or_link(target_info) or not stat.S_ISREG(target_info.st_mode)
        ):
            return False
        temporary = session_dir / f".{NON_INTERACTIVE_PROMPT_MARKER}.{os.getpid()}.tmp"
        temporary.write_text(
            json.dumps({"version": 1, "mode": mode}, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, target)
        return True
    except Exception:
        return False


def _read_prompt_marker_mode(session_dir: Path) -> str | None:
    try:
        target = session_dir / NON_INTERACTIVE_PROMPT_MARKER
        info = target.lstat()
        if (
            _is_reparse_or_link(info)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > _MAX_PROMPT_MARKER_BYTES
        ):
            return None
        loaded = json.loads(target.read_text(encoding="utf-8"))
        if (
            isinstance(loaded, dict)
            and type(loaded.get("version")) is int
            and loaded["version"] == 1
        ):
            mode = loaded.get("mode")
            if isinstance(mode, str):
                return mode
    except Exception:
        return None
    return None


def mark_session_non_interactive_prompt(session_id: str | None) -> bool:
    """Persist the skipped prompt classification in the session's own directory."""
    return _write_prompt_marker(session_id, "non-interactive-prompt")


def clear_session_non_interactive_prompt(session_id: str | None) -> None:
    """Mark a session as explicitly authorized so live -p sweeps/backfill preserve it."""
    _write_prompt_marker(session_id, "authorized")


def is_marked_non_interactive_prompt(session_dir: Path) -> bool:
    """True when the session directory carries our skipped prompt marker."""
    return _read_prompt_marker_mode(session_dir) == "non-interactive-prompt"


def is_authorized_prompt_session(session_dir: Path) -> bool:
    """True when an explicit registration/bind authorized this session."""
    return _read_prompt_marker_mode(session_dir) == "authorized"


def session_dir_is_excluded_prompt(session_dir: Path) -> bool:
    """True for a marked or live unmarked non-interactive prompt session."""
    from . import terminal_identity

    mode = _read_prompt_marker_mode(session_dir)
    if mode == "non-interactive-prompt":
        return True
    if mode == "authorized":
        return False
    try:
        live_locks = terminal_identity._live_lock_pids(session_dir)
    except OSError:
        return False
    if not live_locks:
        return False
    return all(pid_is_non_interactive_prompt(pid) for pid in live_locks)


def _has_electron_subprocess_flag(cmdline: str) -> bool:
    """Detect Electron subprocess switches in actual CLI options, ignoring values and ``--``."""
    tokens = _split_windows_cmdline(cmdline)
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        lower = tok.casefold()
        if lower in _ELECTRON_SUBPROCESS_FLAGS:
            return True
        if lower in _COPILOT_VALUE_OPTIONS or (
            tok.startswith("-")
            and not tok.startswith("--")
            and "=" not in tok
            and len(tok) > 1
            and tok[-1] in _COPILOT_SHORT_VALUE_FLAGS
        ):
            idx += 2
            continue
        idx += 1
    return False


def _windows_image_is_copilot_cli(image_path: str, pid: int) -> bool | None:
    """Verify a Windows executable is Copilot CLI, never Copilot Desktop or a foreign app."""
    normalized = image_path.replace("\\", "/")
    exe_name = normalized.rsplit("/", 1)[-1].casefold()
    lower_path = normalized.casefold()
    if _is_windows_copilot_cli_exe(exe_name):
        if "/microsoft/copilot/" in lower_path or "/windowsapps/microsoft.copilot" in lower_path:
            return False
        cmdline = _windows_process_cmdline(pid)
        if cmdline and _has_electron_subprocess_flag(cmdline):
            return False
        return True
    if exe_name in _WINDOWS_NODE_EXES:
        cmdline = _windows_process_cmdline(pid)
        if not cmdline:
            return None
        tokens = _split_windows_cmdline(cmdline)
        if len(tokens) < 2 or not tokens[1] or tokens[1].startswith("-"):
            return None
        script = tokens[1]
        is_abs = (
            (len(script) >= 3 and script[1] == ":" and script[2] in {"\\", "/"})
            or script.startswith(("\\\\", "//"))
        )
        if not is_abs:
            return None
        entry_parts = [p for p in script.replace("\\", "/").casefold().split("/") if p]
        if entry_parts[-3:] == ["@github", "copilot", "npm-loader.js"]:
            return True
        try:
            resolved = os.path.realpath(script)
        except (OSError, ValueError):
            return False
        res_parts = [p for p in resolved.replace("\\", "/").casefold().split("/") if p]
        return res_parts[-3:] == ["@github", "copilot", "npm-loader.js"]
    return False


def _windows_handle_creation_filetime(
    kernel32: Any, handle: Any, pid: int,
) -> tuple[bool, int | None]:
    """Return ``(probe_supported, filetime_100ns)`` for an already-open Windows handle."""
    import ctypes
    from ctypes import wintypes

    get_times = getattr(kernel32, "GetProcessTimes", None)
    if get_times is not None:
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        try:
            get_times.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ]
            get_times.restype = wintypes.BOOL
        except AttributeError:
            pass
        if not get_times(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return True, None
        filetime = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        return (True, filetime if filetime > 0 else None)
    raw_start = locks.process_start_time(pid)
    if isinstance(raw_start, str) and raw_start.isdigit():
        return True, int(raw_start)
    return False, None


def _windows_birth_matches(
    kernel32: Any,
    handle: Any,
    pid: int,
    *,
    lock_path: Path | None = None,
    expected_birth: str | int | None = None,
) -> bool | None:
    """Confirm the live Windows process birth matches original lock/session identity."""
    if expected_birth is None and lock_path is None:
        return True
    supported, filetime = _windows_handle_creation_filetime(kernel32, handle, pid)
    if expected_birth is not None:
        expected_str = str(expected_birth)
        if filetime is None:
            if supported:
                return None
            current = locks.process_start_time(pid)
            if current is None:
                return None
            if str(current) != expected_str:
                return False
        elif str(filetime) != expected_str:
            return False
    if lock_path is not None:
        try:
            lock_stat = lock_path.stat()
        except FileNotFoundError:
            return False
        except OSError:
            return None
        if filetime is None:
            return None if supported else True
        if filetime < _WINDOWS_EPOCH_DIFF_100NS:
            return None
        proc_created_s = (filetime - _WINDOWS_EPOCH_DIFF_100NS) / 10_000_000.0
        if proc_created_s > lock_stat.st_mtime + _LOCK_BIRTH_TOLERANCE_SECONDS:
            return False
    return True


def _windows_snapshot_exe_name(pid: int) -> str | None:
    """Look up a Windows PID's executable basename via Toolhelp32 without OpenProcess.

    Returns the lowercased ``szExeFile`` when found, ``""`` when the snapshot
    succeeded and the PID is absent, or ``None`` if enumeration itself failed.
    """
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
    except (AttributeError, OSError):
        return None
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return None
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return None
        while True:
            if int(entry.th32ProcessID) == pid:
                return Path(entry.szExeFile).name.casefold()
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                return ""
    finally:
        kernel32.CloseHandle(snap)


def _windows_access_denied_state(pid: int) -> bool | None:
    """Disprove a Copilot holder when OpenProcess returns ERROR_ACCESS_DENIED.

    A stale ``inuse.<pid>.lock`` whose PID was recycled by a protected/elevated
    non-Copilot process (e.g., ``svchost.exe``, ``MsMpEng.exe``) can be proved
    non-Copilot via Toolhelp32 without opening the process. An inaccessible
    ``copilot*.exe`` or ``node*.exe`` still fails closed (returns ``None``).
    """
    exe_name = _windows_snapshot_exe_name(pid)
    if exe_name is None:
        return None
    if exe_name == "":
        return False
    if _is_windows_copilot_cli_exe(exe_name) or exe_name in _WINDOWS_NODE_EXES:
        return None
    return False


def copilot_pid_state(
    pid: int,
    *,
    lock_path: Path | None = None,
    expected_birth: str | int | None = None,
) -> bool | None:
    """True: a matching Copilot CLI process holds ``pid``; False: provably not
    (no such process, another program/Desktop app reused the PID, or process
    birth postdates/contradicts original identity); None: can't tell here."""
    if platform.system() == "Windows":
        import ctypes
        from ctypes import wintypes

        kernel32 = sessions._get_kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            get_last_error = getattr(ctypes, "get_last_error", None)
            err = get_last_error() if callable(get_last_error) else None
            if err == _ERROR_INVALID_PARAMETER:
                return False
            if err == _ERROR_ACCESS_DENIED:
                return _windows_access_denied_state(pid)
            return None
        try:
            query_exit = kernel32.GetExitCodeProcess
            query_exit.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            query_exit.restype = wintypes.BOOL
            code = wintypes.DWORD()
            if not query_exit(handle, ctypes.byref(code)):
                return None
            if code.value != 259:  # STILL_ACTIVE
                return False
            # Verify birth before image/cmdline inspection so a recycled PID
            # (e.g., an unrelated node.exe with unreadable cmdline) born after
            # a stale lock is proved dead immediately.
            birth_ok = _windows_birth_matches(
                kernel32, handle, pid, lock_path=lock_path, expected_birth=expected_birth,
            )
            if birth_ok is False:
                return False
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return _windows_access_denied_state(pid)
            image_ok = _windows_image_is_copilot_cli(buf.value, pid)
            if image_ok is not True:
                return image_ok
            return birth_ok
        finally:
            kernel32.CloseHandle(handle)
    if platform.system() == "Darwin":
        observed = _darwin_copilot_pid_state(pid)
        if observed is not None:
            return observed
    elif Path("/proc/self/cmdline").exists():
        try:
            return b"copilot" in Path(f"/proc/{pid}/cmdline").read_bytes()
        except FileNotFoundError:
            return False
        except OSError:
            return None
    # Unavailable process identity: only "no such process" is proof.
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return False if exc.errno == errno.ESRCH else None
    return None


_DEFAULT_COPILOT_PID_STATE = copilot_pid_state


def lock_pid_state(
    pid: int,
    *,
    lock_path: Path | None = None,
    expected_birth: str | int | None = None,
) -> bool | None:
    """Invoke ``copilot_pid_state`` with lock/birth context while preserving 1-arg test patches."""
    if copilot_pid_state is _DEFAULT_COPILOT_PID_STATE:
        return copilot_pid_state(pid, lock_path=lock_path, expected_birth=expected_birth)
    return copilot_pid_state(pid)


def _session_lock_files(session_id: str | None) -> list[Path] | None:
    if not session_id:
        return None
    try:
        sdir = sessions._session_state_dir() / session_id
        if not sdir.is_dir() or sessions._is_detached_session(sdir):
            return None
        # scandir, not glob: glob can swallow an unreadable directory and
        # return nothing, which would read as "no live lock".
        with os.scandir(sdir) as entries:
            return [
                Path(e.path) for e in entries
                if e.name.startswith("inuse.") and e.name.endswith(".lock")
            ]
    except OSError:
        return None


def _positive_pid(pid: object) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def session_liveness(
    session_id: str | None,
    *,
    expected_births: dict[int, str | int] | None = None,
    exclude_pids: Collection[int] = (),
) -> Liveness:
    """Check for live Copilot locks outside the excluded processes.

    ``dead`` requires a local conversation whose remaining locks are all
    provably stale (or absent); a failed probe is ``unknown``.
    """
    lock_files = _session_lock_files(session_id)
    if lock_files is None:
        return "unknown"
    excluded = {pid for pid in exclude_pids if _positive_pid(pid)}
    unknown = False
    for lock in lock_files:
        try:
            pid = int(lock.stem.split(".")[1])
        except (IndexError, ValueError):
            unknown = True
            continue
        if pid in excluded:
            continue
        birth = expected_births.get(pid) if expected_births else None
        state = lock_pid_state(pid, lock_path=lock, expected_birth=birth)
        if state is True:
            return "live"
        if state is None:
            unknown = True
    return "unknown" if unknown else "dead"


def _safe_identifier(value: object) -> bool:
    return (
        isinstance(value, str) and bool(value)
        and not any(c in value for c in "/\\:") and value not in (".", "..")
    )


@dataclass(frozen=True, slots=True)
class SessionLockProbe:
    """Bounded single-scan lock evidence for one session directory."""

    present: bool
    live_pids: frozenset[int]
    unknown: bool

    def liveness(self, *, exclude_pids: Collection[int] = ()) -> Liveness:
        if not self.present:
            return "unknown"
        excluded = {pid for pid in exclude_pids if _positive_pid(pid)}
        if self.live_pids - excluded:
            return "live"
        return "unknown" if self.unknown else "dead"


def probe_session_locks(
    session_id: str | None,
    *,
    expected_births: dict[int, str | int] | None = None,
) -> SessionLockProbe:
    """Scan ``session_id``'s lock directory once and classify every lock holder."""
    if not _safe_identifier(session_id):
        return SessionLockProbe(False, frozenset(), True)
    lock_files = _session_lock_files(session_id)
    if lock_files is None:
        return SessionLockProbe(False, frozenset(), True)
    live: set[int] = set()
    unknown = False
    for lock in lock_files:
        try:
            pid = int(lock.name.removeprefix("inuse.").removesuffix(".lock"))
        except ValueError:
            unknown = True
            continue
        if pid <= 0:
            unknown = True
            continue
        birth = expected_births.get(pid) if expected_births else None
        state = lock_pid_state(pid, lock_path=lock, expected_birth=birth)
        if state is True:
            live.add(pid)
        elif state is None:
            unknown = True
    return SessionLockProbe(True, frozenset(live), unknown)


def live_session_pids(session_id: str | None) -> set[int]:
    """Return verified live Copilot PIDs for the exact session's lock files."""
    return set(probe_session_locks(session_id).live_pids)


def verified_switcher_pid(
    session_id: str | None, *,
    pid: int | None = None,
    probe: SessionLockProbe | None = None,
) -> int | None:
    """Return the single corroborated live PID registering ``session_id``, or None."""
    evidence = probe if probe is not None else probe_session_locks(session_id)
    if not evidence.live_pids:
        return None
    if pid is not None:
        return pid if _positive_pid(pid) and pid in evidence.live_pids else None
    return next(iter(evidence.live_pids)) if not evidence.unknown and len(evidence.live_pids) == 1 else None


def session_copilot_pid(
    session_id: str | None, *,
    pid: int | None = None,
    payload: dict[str, Any] | None = None,
    resident: bool = False,
    probe: SessionLockProbe | None = None,
) -> int | None:
    """Resolve the registering caller's Copilot PID without falling back to historical holders."""
    evidence = probe if probe is not None else probe_session_locks(session_id)
    explicit = pid if _positive_pid(pid) else None
    ancestors = _hook_ancestors(payload)
    if not ancestors and not resident and payload is not None:
        ancestors = _current_process_ancestors()
    for ancestor in ancestors:
        if ancestor in evidence.live_pids:
            return explicit if explicit is not None and explicit != ancestor else ancestor
        state = copilot_pid_state(ancestor)
        if state is True or state is None:
            return explicit if explicit is not None else ancestor
    if explicit is not None:
        return explicit
    return next(iter(evidence.live_pids)) if not evidence.unknown and len(evidence.live_pids) == 1 else None


def session_shares_verified_pid(
    bound_session: str | None,
    session_id: str | None,
    *,
    pid: int | None = None,
    incoming_probe: SessionLockProbe | None = None,
) -> bool:
    """True when the corroborated registering PID also holds ``bound_session``."""
    if not bound_session or not session_id or bound_session == session_id:
        return False
    switcher = verified_switcher_pid(session_id, pid=pid, probe=incoming_probe)
    return switcher is not None and switcher in probe_session_locks(bound_session).live_pids


def head_replaced_by_same_process(
    head_session: str | None,
    session_id: str | None,
    *,
    pid: int | None = None,
    head_probe: SessionLockProbe | None = None,
    incoming_probe: SessionLockProbe | None = None,
) -> bool:
    """Only the single corroborated switcher PID may displace a live head."""
    if not head_session or not session_id or head_session == session_id:
        return False
    switcher = verified_switcher_pid(session_id, pid=pid, probe=incoming_probe)
    if switcher is None:
        return False
    head_evidence = head_probe if head_probe is not None else probe_session_locks(head_session)
    return switcher in head_evidence.live_pids and head_evidence.liveness(exclude_pids=(switcher,)) == "dead"


def activate_switched_session_binding(
    project: str, worktree_id: str, bound_session: str, session_id: str, *,
    pid: int | None = None, payload: dict[str, Any] | None = None, resident: bool = False,
) -> str | None:
    """Keep a stale launch binding when the record or shared verified PID confirms association."""
    from . import config as cfg
    from . import tracking

    if not _safe_identifier(worktree_id):
        return None
    previous = cfg.active_project()
    matches = False
    cfg.set_active_project(project)
    try:
        record = tracking.load_record(cfg.tracking_dir() / f"{worktree_id}.yaml")
        if record.session_entry(session_id) is not None:
            matches = True
        elif record.session_entry(bound_session) is not None:
            incoming_probe = probe_session_locks(session_id)
            corroborated = session_copilot_pid(
                session_id, pid=pid, payload=payload, resident=resident, probe=incoming_probe,
            )
            matches = session_shares_verified_pid(
                bound_session, session_id, pid=corroborated, incoming_probe=incoming_probe,
            )
        return worktree_id if matches else None
    finally:
        if not matches:
            cfg.set_active_project(previous)


def session_process_owns_hold(session_id: str, pid: int, start_time: str) -> bool:
    """Strict positive UUID/process proof, not a replacement death detector.

    Linux/WSL native Copilot holds ``inuse.<pid>.hold`` open for its session.
    Match the actual open-file inode and process birth, not a stale pathname.
    Unsupported, inaccessible or over-budget observations remain unconfirmed.
    """
    return session_process_hold_state(session_id, pid, start_time) == "held"


def session_process_hold_state(
    session_id: str, pid: int, start_time: str,
) -> Literal["held", "absent", "unknown"]:
    """Keep inconclusive native file inspection distinct from proven absence."""
    if (
        not isinstance(session_id, str) or str(UUID(session_id)) != session_id
        or type(pid) is not int or pid <= 0
        or not isinstance(start_time, str) or not start_time
    ):
        raise ValueError("Invalid native session process identity")
    if platform.system() != "Linux":
        return "unknown"
    try:
        directory = sessions._session_state_dir() / session_id
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return "unknown"
        hold = directory / f"inuse.{pid}.hold"
        expected = hold.lstat()
        if not stat.S_ISREG(expected.st_mode) or locks.process_start_time(pid) != start_time:
            return "unknown"
        identity = (expected.st_dev, expected.st_ino)
        with os.scandir(f"/proc/{pid}/fd") as descriptors:
            for index, descriptor in enumerate(descriptors):
                if index >= _MAX_BINDING_DESCRIPTORS:
                    logging.getLogger(__name__).warning(
                        "Native session ownership probe exceeded its descriptor budget."
                    )
                    return "unknown"
                try:
                    opened = descriptor.stat()
                except FileNotFoundError:
                    continue
                if (opened.st_dev, opened.st_ino) != identity:
                    continue
                # DirEntry.stat caches: re-query the descriptor itself to fence
                # closure/reuse while checking the native ownership pathname.
                try:
                    fresh_descriptor = os.stat(descriptor.path)
                    fresh_hold = hold.lstat()
                except FileNotFoundError:
                    return "unknown"
                return "held" if (
                    stat.S_ISREG(fresh_hold.st_mode)
                    and (fresh_descriptor.st_dev, fresh_descriptor.st_ino) == identity
                    and (fresh_hold.st_dev, fresh_hold.st_ino) == identity
                    and locks.process_start_time(pid) == start_time
                ) else "unknown"
        return "absent"
    except FileNotFoundError:
        return "absent"
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Native session ownership could not be corroborated: %s", exc,
        )
    return "unknown"
