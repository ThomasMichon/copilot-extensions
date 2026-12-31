"""Process census and launcher-reference guards for legacy runtime pruning."""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from .footprint_migration_copy import indirect
from .footprint_migration_processes import ProcessInfo
from .legacy_runtime_prune_io import (
    _SCAN_CHECK_INTERVAL,
    _RunState,
)

_LAUNCHER_SUFFIXES = (".ps1", ".sh", ".cmd", ".bat", ".env", ".service", ".plist")
_MAX_LAUNCHER_BYTES = 256 * 1024
_VENV_ENV_KEYS = frozenset({
    "PATH", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT",
})
_POTENTIAL_VENV_EXE_PREFIXES = (
    "python", "py.", "py3", "uv", "pip", "agent-", "worktree-manager",
    "fleet-manager", "budget-guidance", "pwsh", "powershell", "cmd.",
    "bash", "sh.",
)


def _parse_proc_status_uids(text: str) -> tuple[int, ...] | None:
    """Parse ``Uid:`` fields from Linux ``/proc/<pid>/status``, or ``None`` if invalid."""
    for line in text.splitlines():
        if line.startswith("Uid:"):
            parts = line.split()[1:]
            if not parts:
                return None
            try:
                return tuple(int(part) for part in parts)
            except ValueError:
                return None
    return None


def _parse_proc_environ(raw: bytes) -> dict[str, str]:
    """Extract only venv-relevant variables from NUL-delimited ``/proc/<pid>/environ``."""
    found: dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if b"=" not in item:
            continue
        key_b, val_b = item.split(b"=", 1)
        key = key_b.decode("utf-8", errors="ignore")
        if key in _VENV_ENV_KEYS:
            found[key] = val_b.decode("utf-8", errors="ignore")
    return found


def _enumerate_linux_proc(
    proc_root: Path, my_uid: int, state: _RunState
) -> list[ProcessInfo] | None:
    """Enumerate Linux ``/proc`` processes using ``status`` UIDs, CWD, and venv env vars."""
    from .footprint_migration_processes import linux_command

    linux_result: list[ProcessInfo] = []
    try:
        with os.scandir(proc_root) as listing:
            scanned = 0
            for proc_entry in listing:
                if scanned % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                    return None
                scanned += 1
                if not proc_entry.name.isdigit():
                    continue
                pid = int(proc_entry.name)
                proc_path = Path(proc_entry.path)
                # Read credentials from /proc/<pid>/status rather than /proc/<pid>
                # directory ownership, because non-dumpable processes owned by the
                # current user have root-owned /proc/<pid> directories on Linux.
                try:
                    status_text = (proc_path / "status").read_text(
                        encoding="utf-8", errors="replace"
                    )
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    linux_result.append(ProcessInfo(pid, 0, None, None))
                    continue
                uids = _parse_proc_status_uids(status_text)
                if uids is None:
                    linux_result.append(ProcessInfo(pid, 0, None, None))
                    continue
                if my_uid not in uids:
                    continue
                try:
                    stat_text = (proc_path / "stat").read_text(
                        encoding="utf-8", errors="replace"
                    )
                    fields = stat_text[stat_text.rindex(")") + 2 :].split()
                    if fields[0] == "Z":
                        continue
                    parent, started = int(fields[1]), int(fields[19])
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except (OSError, ValueError, IndexError):
                    linux_result.append(ProcessInfo(pid, 0, None, None))
                    continue
                try:
                    proc_exe: str | None = os.readlink(proc_path / "exe")
                except OSError:
                    proc_exe = None
                try:
                    proc_cmd, proc_argv = linux_command((proc_path / "cmdline").read_bytes())
                except OSError:
                    proc_cmd, proc_argv = None, None
                try:
                    proc_cwd: str | None = os.readlink(proc_path / "cwd")
                except OSError:
                    proc_cwd = None
                try:
                    proc_env: dict[str, str] | None = _parse_proc_environ(
                        (proc_path / "environ").read_bytes()
                    )
                except OSError:
                    proc_env = None
                state._linux_proc_meta[pid] = (proc_cwd, proc_env)
                linux_result.append(
                    ProcessInfo(pid, parent, proc_exe, proc_cmd, started, proc_argv)
                )
    except OSError:
        return None
    return linux_result


def _windows_python_cwd_and_env(pid: int) -> tuple[str | None, dict[str, str] | None]:
    """Read CWD and venv-relevant environment vars from a 64-bit Windows process PEB."""
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        return None, None
    import ctypes as c
    from ctypes import wintypes as w

    class _PBI(c.Structure):
        _fields_ = [("r1", c.c_void_p), ("peb", c.c_void_p), ("r2", c.c_void_p * 4)]

    class _UStr(c.Structure):
        _fields_ = [("length", c.c_uint16), ("maximum", c.c_uint16), ("buffer", c.c_void_p)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    ntdll = c.WinDLL("ntdll")
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    kernel.IsWow64Process.argtypes = [w.HANDLE, c.POINTER(w.BOOL)]
    kernel.IsWow64Process.restype = w.BOOL
    kernel.ReadProcessMemory.argtypes = [
        w.HANDLE, c.c_void_p, c.c_void_p, c.c_size_t, c.POINTER(c.c_size_t),
    ]
    kernel.ReadProcessMemory.restype = w.BOOL
    ntdll.NtQueryInformationProcess.argtypes = [
        w.HANDLE, c.c_uint32, c.c_void_p, c.c_uint32, c.POINTER(c.c_uint32),
    ]
    ntdll.NtQueryInformationProcess.restype = c.c_int32

    handle = kernel.OpenProcess(0x1010, False, pid)  # QUERY_LIMITED_INFO | VM_READ
    if not handle:
        return None, None
    try:
        is_wow64 = w.BOOL(0)
        if not kernel.IsWow64Process(handle, c.byref(is_wow64)) or is_wow64.value:
            return None, None
        pbi = _PBI()
        if ntdll.NtQueryInformationProcess(handle, 0, c.byref(pbi), c.sizeof(pbi), None) != 0:
            return None, None
        if not pbi.peb:
            return None, None
        params = c.c_void_p()
        if not kernel.ReadProcessMemory(
            handle, c.c_void_p(pbi.peb + 0x20), c.byref(params), c.sizeof(params), None
        ) or not params.value:
            return None, None
        cwd: str | None = None
        dos = _UStr()
        if (
            kernel.ReadProcessMemory(
                handle, c.c_void_p(params.value + 0x38), c.byref(dos), c.sizeof(dos), None
            )
            and 0 < dos.length <= 65536
            and dos.length % 2 == 0
            and dos.buffer
        ):
            buf = c.create_string_buffer(dos.length)
            if kernel.ReadProcessMemory(handle, c.c_void_p(dos.buffer), buf, dos.length, None):
                cwd = buf.raw.decode("utf-16-le", errors="ignore").rstrip("\\") or None
        env_vars: dict[str, str] | None = None
        env_ptr = c.c_void_p()
        env_size = c.c_size_t()
        if (
            kernel.ReadProcessMemory(
                handle, c.c_void_p(params.value + 0x80), c.byref(env_ptr), c.sizeof(env_ptr), None
            )
            and kernel.ReadProcessMemory(
                handle, c.c_void_p(params.value + 0x3F0), c.byref(env_size), c.sizeof(env_size), None
            )
            and env_ptr.value
            and 0 < env_size.value <= 1048576
        ):
            read_sz = min(env_size.value, 262144)
            ebuf = c.create_string_buffer(read_sz)
            if kernel.ReadProcessMemory(handle, env_ptr, ebuf, read_sz, None):
                found: dict[str, str] = {}
                for entry_str in ebuf.raw.decode("utf-16-le", errors="ignore").split("\x00"):
                    if "=" not in entry_str:
                        continue
                    k_str, v_str = entry_str.split("=", 1)
                    k_up = k_str.upper()
                    if k_up in _VENV_ENV_KEYS:
                        found[k_up] = v_str
                env_vars = found
        return cwd, env_vars
    except OSError:
        return None, None
    finally:
        kernel.CloseHandle(handle)


_WIN_INTERACTIVE_SYSTEM_DAEMONS = frozenset({
    "csrss.exe", "winlogon.exe", "fontdrvhost.exe", "dwm.exe", "logonui.exe",
    "system", "registry", "secure system", "memory compression", "smss.exe",
    "wininit.exe", "services.exe", "lsass.exe", "lsaiso.exe",
    "msmpeng.exe", "mpdefendercoreservice.exe", "nissrv.exe",
    "securityhealthservice.exe", "mssense.exe",
})


def _windows_wts_process_ownership() -> tuple[int | None, str | None, dict[int, tuple[int, str | None]]]:
    """Return ``(my_session, my_sid, {pid: (session_id, sid_or_none)})`` via WTS APIs."""
    if sys.platform != "win32":
        return None, None, {}
    import ctypes as c
    from ctypes import wintypes as w

    class _WtsProc(c.Structure):
        _fields_ = [
            ("session_id", w.DWORD),
            ("pid", w.DWORD),
            ("name", w.LPWSTR),
            ("user_sid", c.c_void_p),
        ]

    wts = c.WinDLL("wtsapi32", use_last_error=True)
    adv = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    wts.WTSEnumerateProcessesW.argtypes = [
        w.HANDLE, w.DWORD, w.DWORD, c.POINTER(c.POINTER(_WtsProc)), c.POINTER(w.DWORD),
    ]
    wts.WTSEnumerateProcessesW.restype = w.BOOL
    wts.WTSFreeMemory.argtypes = [c.c_void_p]
    adv.ConvertSidToStringSidW.argtypes = [c.c_void_p, c.POINTER(w.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = w.BOOL
    kernel.LocalFree.argtypes = [c.c_void_p]

    ptr = c.POINTER(_WtsProc)()
    count = w.DWORD(0)
    if not wts.WTSEnumerateProcessesW(0, 0, 1, c.byref(ptr), c.byref(count)):
        return None, None, {}
    ownership: dict[int, tuple[int, str | None]] = {}
    try:
        for i in range(count.value):
            proc = ptr[i]
            sid_str: str | None = None
            if proc.user_sid:
                raw_sid = w.LPWSTR()
                if adv.ConvertSidToStringSidW(proc.user_sid, c.byref(raw_sid)):
                    sid_str = raw_sid.value
                    kernel.LocalFree(raw_sid)
            ownership[int(proc.pid)] = (int(proc.session_id), sid_str)
    finally:
        wts.WTSFreeMemory(ptr)
    my_info = ownership.get(os.getpid())
    if my_info is None:
        return None, None, ownership
    return my_info[0], my_info[1], ownership


def _bounded_enumerate_processes(state: _RunState) -> list[ProcessInfo] | None:
    """Deadline-aware cross-platform process census; returns ``None`` on expiry or failure."""
    if state.expired():
        return None
    if sys.platform == "win32":
        import ctypes as c
        from ctypes import wintypes as w

        from .windows_daemon_observation import (
            _close,
            _native,
            _ProcessEntry,
            process_command_line,
        )

        native = _native()
        kernel = native.k
        kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
        kernel.Process32FirstW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
        kernel.Process32FirstW.restype = w.BOOL
        kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
        kernel.Process32NextW.restype = w.BOOL
        kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenProcess.restype = w.HANDLE
        kernel.QueryFullProcessImageNameW.argtypes = [
            w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD),
        ]
        kernel.QueryFullProcessImageNameW.restype = w.BOOL

        snapshot_handle = kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot_handle == c.c_void_p(-1).value:
            return None
        entries: list[tuple[int, int, str]] = []
        try:
            entry = _ProcessEntry()
            entry.size = c.sizeof(entry)
            if not kernel.Process32FirstW(snapshot_handle, c.byref(entry)):
                return None
            while True:
                if len(entries) % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                    return None
                entries.append(
                    (int(entry.pid), int(entry.parent), str(entry.name).casefold())
                )
                if not kernel.Process32NextW(snapshot_handle, c.byref(entry)):
                    if c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                        return None
                    break
        finally:
            _close(native, snapshot_handle)

        my_session, my_sid, wts_ownership = _windows_wts_process_ownership()
        result: list[ProcessInfo] = []
        for idx, (pid, parent, exe_name) in enumerate(entries):
            if idx % 16 == 0 and state.expired():
                return None
            if pid in (0, 4):
                continue
            handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                last_error = c.get_last_error()
                if last_error == 87:  # ERROR_INVALID_PARAMETER -> exited
                    continue
                # Skip access-denied processes only with positive OS-level evidence that
                # they belong to another Windows user, a Session-0 system service while we
                # run in an interactive session, or a core Windows kernel/logon daemon.
                # Every other unreadable process (including elevated/other-integrity apps
                # like pytest.exe) remains unattributed so the guard fails closed.
                wts_info = wts_ownership.get(pid)
                if last_error == 5 and wts_info is not None:
                    proc_session, proc_sid = wts_info
                    if (
                        (proc_sid is not None and my_sid is not None and proc_sid != my_sid)
                        or (
                            proc_sid is None
                            and my_session is not None
                            and my_session != 0
                            and proc_session == 0
                        )
                        or (
                            proc_sid is None
                            and exe_name in _WIN_INTERACTIVE_SYSTEM_DAEMONS
                        )
                    ):
                        continue
                result.append(ProcessInfo(pid, parent, None, None))
                continue
            exe: str | None = None
            try:
                size = w.DWORD(32768)
                buf = c.create_unicode_buffer(size.value)
                if kernel.QueryFullProcessImageNameW(handle, 0, buf, c.byref(size)):
                    exe = buf.value or None
            finally:
                _close(native, handle)
            try:
                command: str | None = process_command_line(pid)
            except OSError:
                command = None
            if _is_python_token(exe) or _is_shell_token(exe):
                win_cwd, win_env = _windows_python_cwd_and_env(pid)
                state._linux_proc_meta[pid] = (win_cwd, win_env)
            result.append(ProcessInfo(pid, parent, exe, command))
        return result

    if sys.platform.startswith("linux") and Path("/proc/self/stat").exists():
        return _enumerate_linux_proc(Path("/proc"), os.getuid(), state)

    remaining = state.deadline - state.monotonic()
    if remaining <= 0:
        state.budget_exhausted = True
        return None
    try:
        completed = subprocess.run(
            ["ps", "-u", str(os.getuid()), "-ww", "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            check=True,
            timeout=remaining,
        )
    except (OSError, subprocess.SubprocessError):
        if state.monotonic() >= state.deadline:
            state.budget_exhausted = True
        return None
    ps_result: list[ProcessInfo] = []
    for line in completed.stdout.splitlines():
        if state.expired():
            return None
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        command_str = fields[2] if len(fields) > 2 else None
        ps_result.append(ProcessInfo(int(fields[0]), int(fields[1]), None, command_str))
    return ps_result


def _strip_win_extended_prefix(raw: str) -> str:
    if raw.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[8:]
    if raw.startswith("\\\\?\\"):
        return raw[4:]
    return raw


def _extract_argv0(proc: ProcessInfo) -> str | None:
    if proc.argv:
        return proc.argv[0] or None
    if not proc.cmdline:
        return None
    stripped = proc.cmdline.strip()
    if not stripped:
        return None
    if stripped[0] in ("'", '"'):
        end = stripped.find(stripped[0], 1)
        if end > 1:
            return stripped[1:end]
    return stripped.split(None, 1)[0]


def _is_python_token(value: str | None) -> bool:
    if not value:
        return False
    base = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return base == "py" or base.startswith(("python", "pypy", "py3"))


def _text_matches_target(
    text: str, target_norm: str, target_slash: str, prefixes: tuple[str, str]
) -> bool:
    folded = os.path.normcase(text)
    folded_slash = folded.replace("\\", "/")
    return (
        folded == target_norm
        or folded_slash == target_slash
        or any(p in folded or p in folded_slash for p in prefixes)
        or target_norm in folded
        or target_slash in folded_slash
    )


def _is_shell_token(value: str | None) -> bool:
    if not value:
        return False
    base = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if base.endswith(".exe"):
        base = base[:-4]
    return base in ("sh", "bash", "dash", "zsh", "ksh", "pwsh", "powershell", "cmd")


def _split_windows_cmdline(cmdline: str) -> tuple[list[str], bool]:
    """Split a Windows command line using Microsoft C-runtime double-quote rules."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    in_token = False
    i = 0
    n = len(cmdline)
    while i < n:
        ch = cmdline[i]
        if ch in (" ", "\t") and not in_quotes:
            if in_token:
                tokens.append("".join(buf))
                buf.clear()
                in_token = False
            i += 1
            continue
        in_token = True
        if ch == "\\":
            bs = 0
            while i < n and cmdline[i] == "\\":
                bs += 1
                i += 1
            if i < n and cmdline[i] == '"':
                buf.append("\\" * (bs // 2))
                if bs % 2 == 1:
                    buf.append('"')
                else:
                    in_quotes = not in_quotes
                i += 1
            else:
                buf.append("\\" * bs)
            continue
        if ch == '"':
            if in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                buf.append('"')
                i += 2
            else:
                in_quotes = not in_quotes
                i += 1
            continue
        buf.append(ch)
        i += 1
    if in_token:
        tokens.append("".join(buf))
    return tokens, in_quotes


def _split_command_args(proc: ProcessInfo) -> tuple[tuple[str, ...], bool]:
    """Return ``(args_after_argv0, parse_failed)`` preserving Windows path backslashes."""
    if proc.argv:
        return proc.argv[1:], False
    if not proc.cmdline:
        return (), False
    use_win_rules = (
        sys.platform == "win32"
        or (proc.exe is not None and ("\\" in proc.exe or (len(proc.exe) >= 2 and proc.exe[1] == ":")))
        or "\\" in proc.cmdline
    )
    if use_win_rules:
        parts, unclosed = _split_windows_cmdline(proc.cmdline)
        return tuple(parts[1:]), unclosed
    try:
        parts = shlex.split(proc.cmdline, posix=True)
    except ValueError:
        return (), True
    return tuple(parts[1:]), False


def _extract_inline_relative_paths(command_text: str) -> tuple[str, ...]:
    """Extract relative path-like operands from an inline shell command string."""
    found: list[str] = []
    for raw in command_text.replace(";", " ").replace("&", " ").replace("|", " ").split():
        tok = raw.strip("\"'()[]{}")
        if not tok or tok.startswith(("-", "/", "\\", "http://", "https://")):
            continue
        if len(tok) >= 2 and tok[1] == ":":
            continue
        if "/" in tok or "\\" in tok:
            found.append(tok)
    return tuple(found)


def _shell_relative_script_args(proc: ProcessInfo) -> tuple[tuple[str, ...], bool]:
    """Return ``(relative_script_args, unparseable)`` for a shell interpreter."""
    args, failed = _split_command_args(proc)
    if failed:
        return (), True
    take_next_file = False
    for idx, token in enumerate(args):
        folded = token.casefold()
        if take_next_file:
            take_next_file = False
            if (
                token.startswith("/")
                or token.startswith("\\")
                or (len(token) >= 2 and token[1] == ":")
            ):
                return (), False
            return (token,), False
        if folded in ("-encodedcommand", "-enc"):
            return (), True
        if folded in ("-c", "-command", "/c", "/k"):
            inline_text = " ".join(args[idx + 1 :])
            return _extract_inline_relative_paths(inline_text), False
        if folded in ("-f", "-file"):
            take_next_file = True
            continue
        if token.startswith("-") or token.startswith("/"):
            continue
        if (
            token.startswith("\\")
            or (len(token) >= 2 and token[1] == ":")
        ):
            return (), False
        return (token,), False
    return (), False


def _python_invocation_needs_cwd(proc: ProcessInfo) -> tuple[tuple[str, ...], bool]:
    """Return ``(relative_script_args, is_module_inline_or_unparseable)`` for Python."""
    args, failed = _split_command_args(proc)
    if failed:
        return (), True
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in ("-c", "-m", "-") or (len(token) > 2 and token.startswith(("-c", "-m"))):
            return (), True
        if token in ("-W", "-X", "--check-hash-based-pycs"):
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        if (
            token.startswith("/")
            or token.startswith("\\")
            or (len(token) >= 2 and token[1] == ":")
        ):
            return (), False
        return (token,), False
    return (), False


def _is_native_binary_header(path: Path) -> bool:
    """Return True iff ``path`` starts with an ELF, Mach-O, or PE executable header."""
    with open(path, "rb") as handle:
        magic = handle.read(4)
    if magic.startswith(b"MZ") or magic == b"\x7fELF":
        return True
    return magic in (
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
    )


def _resolve_posix_path_lookup(
    name: str, path_env: str, cwd: str | None
) -> tuple[str | None, bool]:
    """Resolve a bare POSIX executable name along ``PATH`` without following symlinks."""
    for segment in path_env.split(":"):
        if not segment or not segment.startswith("/"):
            if cwd is None:
                return None, False
            base_dir = cwd if not segment else os.path.normpath(os.path.join(cwd, segment))
        else:
            base_dir = segment
        candidate = os.path.normpath(os.path.join(base_dir, name))
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if sys.platform != "win32" and not os.access(candidate, os.X_OK):
            continue
        return candidate, True
    return None, False


def _link_target_references_path(
    link_path: Path, target: Path, needles: tuple[str, ...]
) -> bool:
    """Inspect symlink/reparse destinations without reading contents; fail closed on errors."""
    target_norm = os.path.normcase(os.path.abspath(str(target)))
    target_slash = target_norm.replace("\\", "/")
    prefixes = (target_norm + os.sep, target_slash + "/")
    current = link_path
    seen: set[str] = set()
    for _ in range(8):
        key = os.path.normcase(str(current))
        if key in seen:
            return False
        seen.add(key)
        try:
            raw = os.readlink(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        cleaned = _strip_win_extended_prefix(raw)
        resolved = (
            os.path.normpath(cleaned)
            if os.path.isabs(cleaned)
            else os.path.normpath(os.path.join(str(current.parent), cleaned))
        )
        for text in (cleaned, resolved):
            if _text_matches_target(text, target_norm, target_slash, prefixes):
                return True
            folded = text.casefold()
            folded_slash = folded.replace("\\", "/")
            if any(needle in folded or needle in folded_slash for needle in needles):
                return True
        next_path = Path(resolved)
        if not os.path.lexists(next_path) or not indirect(next_path):
            return False
        current = next_path
    return True


def _has_live_process_referencing_path(target: Path, state: _RunState) -> bool:
    """Fail-closed check whether any live process executes from or references ``target``."""
    processes = state.processes()
    if processes is None:
        return True
    target_norm = os.path.normcase(os.path.abspath(str(target)))
    target_slash = target_norm.replace("\\", "/")
    prefixes = (
        target_norm + os.sep,
        target_slash + "/",
    )
    my_pid = os.getpid()
    for idx, proc in enumerate(processes):
        if idx % _SCAN_CHECK_INTERVAL == 0 and state.expired():
            return True
        if proc.pid == my_pid:
            own_paths = [
                proc.exe or "",
                proc.cmdline or "",
                *(proc.argv or ()),
                sys.executable,
                sys.prefix,
                sys.base_prefix,
                *sys.argv,
                *sys.path,
                *(os.environ.get(k, "") for k in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH")),
            ]
            try:
                own_paths.append(os.getcwd())
            except OSError:
                pass
            if any(
                text and _text_matches_target(text, target_norm, target_slash, prefixes)
                for text in own_paths
            ):
                return True
            continue
        candidates: list[str] = []
        if proc.exe:
            candidates.append(proc.exe)
        if proc.cmdline:
            candidates.append(proc.cmdline)
        if proc.argv:
            candidates.extend(proc.argv)
        cwd, env_vars = state._linux_proc_meta.get(proc.pid, (None, None))
        if cwd:
            candidates.append(cwd)
        if env_vars:
            for key in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT"):
                val = env_vars.get(key)
                if val:
                    candidates.append(val)
        argv0 = _extract_argv0(proc)
        is_posix_proc = (
            sys.platform != "win32"
            or (proc.exe is not None and proc.exe.startswith("/"))
            or (
                proc.exe is None
                and argv0 is not None
                and not (len(argv0) >= 2 and argv0[1] == ":")
                and "\\" not in argv0
            )
        )
        resolved_argv0: str | None = None
        argv0_attributed = False
        script_unattributed = False
        is_python_proc = _is_python_token(argv0) or _is_python_token(proc.exe)
        is_shell_proc = not is_python_proc and (
            _is_shell_token(argv0) or _is_shell_token(proc.exe)
        )
        if argv0 and is_posix_proc:
            if argv0.startswith("/"):
                resolved_argv0 = os.path.normpath(argv0)
                argv0_attributed = True
            elif "/" in argv0:
                if cwd is not None:
                    resolved_argv0 = os.path.normpath(os.path.join(cwd, argv0))
                    argv0_attributed = True
            elif env_vars is not None and "PATH" in env_vars:
                resolved_argv0, argv0_attributed = _resolve_posix_path_lookup(
                    argv0, env_vars["PATH"], cwd
                )
            if resolved_argv0:
                candidates.append(resolved_argv0)
                resolved_path = Path(resolved_argv0)
                if os.path.lexists(resolved_path) and indirect(resolved_path):
                    if _link_target_references_path(resolved_path, target, ()):
                        return True
        if is_python_proc:
            rel_scripts, is_module_or_inline = _python_invocation_needs_cwd(proc)
            for rel_script in rel_scripts:
                if cwd is not None:
                    resolved_script = os.path.normpath(os.path.join(cwd, rel_script))
                    candidates.append(resolved_script)
                    script_path = Path(resolved_script)
                    if os.path.lexists(script_path) and indirect(script_path):
                        if _link_target_references_path(script_path, target, ()):
                            return True
                else:
                    script_unattributed = True
            if is_module_or_inline and (cwd is None or env_vars is None):
                script_unattributed = True
        elif is_shell_proc:
            shell_rel_scripts, shell_unparseable = _shell_relative_script_args(proc)
            if shell_unparseable:
                script_unattributed = True
            for rel_script in shell_rel_scripts:
                if cwd is not None:
                    resolved_script = os.path.normpath(os.path.join(cwd, rel_script))
                    candidates.append(resolved_script)
                    script_path = Path(resolved_script)
                    if os.path.lexists(script_path) and indirect(script_path):
                        if _link_target_references_path(script_path, target, ()):
                            return True
                else:
                    script_unattributed = True
        if not candidates:
            # Unreadable process attribution: harmless only if the PID already exited.
            if proc.pid in (0, 4) and sys.platform == "win32":
                continue
            try:
                if state.process_alive(proc.pid):
                    return True
            except OSError:
                return True
            continue
        if any(
            _text_matches_target(text, target_norm, target_slash, prefixes)
            for text in candidates
        ):
            return True
        # A live Python/shell/agent process with an unreadable command line (e.g. Windows
        # readable python.exe/pwsh.exe whose process_command_line() failed) could be
        # executing a retired snapshot script or venv; fail closed if still alive.
        exe_base = (
            proc.exe.replace("\\", "/").rsplit("/", 1)[-1].casefold()
            if proc.exe
            else ""
        )
        if (
            proc.cmdline is None
            and not proc.argv
            and exe_base
            and (
                exe_base.startswith(_POTENTIAL_VENV_EXE_PREFIXES)
                or _is_python_token(exe_base)
            )
        ):
            try:
                if state.process_alive(proc.pid):
                    return True
            except OSError:
                return True
        # Retain candidates whenever a live Python process cannot be attributed to a
        # concrete non-matching invocation/script path (relative script or module/inline
        # invocation without CWD/env on any platform, or POSIX relative argv0 / PATH
        # launch without resolvable CWD/PATH / unreadable /proc/<pid>/exe).
        if (is_python_proc or is_shell_proc) and (
            script_unattributed
            or (
                is_python_proc
                and is_posix_proc
                and (
                    not argv0_attributed
                    or (sys.platform.startswith("linux") and proc.exe is None)
                )
            )
        ):
            try:
                if state.process_alive(proc.pid):
                    return True
            except OSError:
                return True
    return False
