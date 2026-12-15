"""Process census and launcher-reference guards for legacy runtime pruning."""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .footprint_migration_copy import classify, indirect
from .footprint_migration_processes import ProcessInfo
from .footprint_migration_state import suite_root
from .legacy_runtime_prune_io import (
    _SCAN_CHECK_INTERVAL,
    VENDORED_TOOL_FILES,
    _has_external_uv,
    _is_contained_ordinary,
    _iter_scandir_bounded,
    _latest_mtime,
    _RunState,
    _safe_remove_tree,
    _try_hold_file_lock,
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
                # On Windows, SYSTEM/PPL services (e.g. Defender, csrss) deny OpenProcess
                # while CreateToolhelp32Snapshot still supplies their executable basename.
                # Retain unreadable attribution for any unknown or Python/shell/agent binary;
                # treat unrelated OS binaries as known non-consumers by recording their basename.
                if last_error == 5 and exe_name and not exe_name.startswith(
                    _POTENTIAL_VENV_EXE_PREFIXES
                ):
                    result.append(ProcessInfo(pid, parent, exe_name, None))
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
            if _is_python_token(exe):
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


def _python_invocation_needs_cwd(proc: ProcessInfo) -> tuple[tuple[str, ...], bool]:
    """Return ``(relative_script_args, is_module_or_inline)`` for a Python process."""
    if proc.argv:
        args = proc.argv[1:]
    elif proc.cmdline:
        try:
            parts = shlex.split(proc.cmdline)
        except ValueError:
            parts = proc.cmdline.split()
        args = tuple(parts[1:])
    else:
        return (), False
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in ("-c", "-m", "-"):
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
                sys.executable,
                sys.prefix,
                sys.base_prefix,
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
        if is_python_proc and (
            script_unattributed
            or (
                is_posix_proc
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


def _launcher_scan_dirs(app_root: Path, home: Path) -> tuple[Path, ...]:
    return (
        app_root,
        app_root / "bin",
        app_root / "scripts",
        app_root / "engine",
        app_root / "engine" / "bin",
        app_root / "engine" / "scripts",
        suite_root(home) / "footprint-migration" / "legacy-shims-backups",
        home / ".local" / "bin",
    )


_LauncherStat = tuple[int, int, int, int]


@dataclass(frozen=True)
class _LauncherFingerprint:
    """Pre-collected launcher directory and file metadata for O(1) locked revalidation."""

    top_dirs: tuple[tuple[Path, _LauncherStat | None, tuple[str, ...]], ...]
    sub_dirs: tuple[tuple[Path, _LauncherStat | None], ...]
    files: tuple[tuple[Path, _LauncherStat], ...]


def _lstat_sig(path: Path) -> _LauncherStat | None:
    st = path.lstat()
    return (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns)


def _launcher_fingerprint(
    app_root: Path, home: Path, state: _RunState
) -> _LauncherFingerprint | None:
    """Deadline-aware capture of launcher directory and file metadata (run outside locks)."""
    top_level = {app_root, app_root / "engine"}
    top_dirs: list[tuple[Path, _LauncherStat | None, tuple[str, ...]]] = []
    sub_dirs: list[tuple[Path, _LauncherStat | None]] = []
    files: list[tuple[Path, _LauncherStat]] = []
    for directory in _launcher_scan_dirs(app_root, home):
        if state.expired():
            return None
        is_top = directory in top_level
        if not os.path.lexists(directory):
            if is_top:
                top_dirs.append((directory, None, ()))
            else:
                sub_dirs.append((directory, None))
            continue
        try:
            dir_sig = _lstat_sig(directory)
            names: list[str] = []
            with os.scandir(directory) as listing:
                for count, entry in enumerate(listing):
                    if count % 16 == 0 and state.expired():
                        return None
                    if count >= 512:
                        return None
                    if is_top and entry.name.startswith("."):
                        continue
                    path = Path(entry.path)
                    is_link = indirect(path)
                    if not is_link and not entry.is_file(follow_symlinks=False):
                        continue
                    if is_top and not is_link and not entry.name.casefold().endswith(_LAUNCHER_SUFFIXES):
                        continue
                    sig = _lstat_sig(path)
                    if sig is not None:
                        files.append((path, sig))
                    if is_top:
                        names.append(entry.name)
            if is_top:
                top_dirs.append((directory, dir_sig, tuple(sorted(names))))
            else:
                sub_dirs.append((directory, dir_sig))
        except OSError:
            return None
    return _LauncherFingerprint(
        top_dirs=tuple(top_dirs),
        sub_dirs=tuple(sub_dirs),
        files=tuple(files),
    )


def _revalidate_launcher_fingerprint(
    before: _LauncherFingerprint, state: _RunState
) -> bool:
    """Deadline-aware locked revalidation of pre-collected launcher metadata (no subdir walks)."""
    for idx, (directory, expected) in enumerate(before.sub_dirs):
        if idx % 16 == 0 and state.expired():
            return False
        try:
            actual = _lstat_sig(directory)
        except FileNotFoundError:
            actual = None
        except OSError:
            return False
        if actual != expected:
            return False
    for directory, expected_dir_sig, expected_names in before.top_dirs:
        if state.expired():
            return False
        try:
            actual_dir_sig = _lstat_sig(directory)
        except FileNotFoundError:
            actual_dir_sig = None
        except OSError:
            return False
        if actual_dir_sig == expected_dir_sig:
            continue
        # Only rescan a top-level root when its own directory mtime changed (e.g.
        # first-run creation of dot-prefixed lease dirs), honoring the deadline.
        if actual_dir_sig is None:
            return False
        try:
            current_names: list[str] = []
            with os.scandir(directory) as listing:
                for count, entry in enumerate(listing):
                    if count % 16 == 0 and state.expired():
                        return False
                    if count >= 512:
                        return False
                    if entry.name.startswith("."):
                        continue
                    path = Path(entry.path)
                    is_link = indirect(path)
                    if not is_link and not entry.is_file(follow_symlinks=False):
                        continue
                    if not is_link and not entry.name.casefold().endswith(_LAUNCHER_SUFFIXES):
                        continue
                    current_names.append(entry.name)
            if tuple(sorted(current_names)) != expected_names:
                return False
        except OSError:
            return False
    for idx, (path, expected_sig) in enumerate(before.files):
        if idx % 16 == 0 and state.expired():
            return False
        try:
            if _lstat_sig(path) != expected_sig:
                return False
        except OSError:
            return False
    return not state.expired()


def _script_references_preversioned_venv(text: str, venv_name: str) -> bool:
    """Detect variable-relative, relative, or PowerShell Join-Path references to ``venv_name``."""
    escaped = re.escape(venv_name.casefold())
    # Match non-versioned "<var-or-rel>/.venv/bin/python" or "...\.venv\Scripts\python.exe"
    # and PowerShell "Join-Path ... '.venv'" / 'Join-Path ... ".venv"' on non-comment lines.
    rel_exec_re = re.compile(
        rf"(?:^|[\s\"'(=])(?:[^\s\"'(=]*?[/\\])?{escaped}[/\\](?:bin|scripts)[/\\]python"
    )
    join_path_re = re.compile(
        rf"\bjoin-path\b[^\r\n]*['\"]{escaped}(?:[/\\][^\r\n'\"]*)?['\"]"
    )
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("::") or line.startswith("rem "):
            continue
        if "versions/" in line or "versions\\" in line:
            # Skip canonical versioned-slot resolver loops like "$_rt_root/versions/$1/.venv".
            if re.search(rf"versions[/\\][^\s\"']+[/\\]{escaped}\b", line):
                continue
        if rel_exec_re.search(line) or join_path_re.search(line):
            return True
    return False


def _path_referenced_by_launchers(
    app_root: Path,
    target: Path,
    extra_needles: tuple[str, ...],
    state: _RunState,
    *,
    preversioned_venv_name: str | None = None,
) -> bool:
    """Fail-closed check for launchers/scripts referencing ``target`` (including symlinked ones)."""
    needles = (
        str(target).casefold(),
        str(target).replace("\\", "/").casefold(),
        *(needle.casefold() for needle in extra_needles),
    )
    scan_dirs = _launcher_scan_dirs(app_root, state.home)
    top_level_filtered = {app_root, app_root / "engine"}
    for directory in scan_dirs:
        if state.expired():
            return True
        if not os.path.lexists(directory):
            continue
        if not _is_contained_ordinary(state.home, directory) or classify(directory) != "directory":
            return True
        try:
            for entry in _iter_scandir_bounded(directory, state):
                path = Path(entry.path)
                if indirect(path):
                    if _link_target_references_path(path, target, needles):
                        return True
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                folded = entry.name.casefold()
                if directory in top_level_filtered and not folded.endswith(_LAUNCHER_SUFFIXES):
                    continue
                try:
                    info = path.lstat()
                    if info.st_size > _MAX_LAUNCHER_BYTES:
                        # Skip large compiled binaries (e.g. uv/gh/rg in ~/.local/bin),
                        # but fail closed on oversized text scripts/wrappers that cannot
                        # be fully inspected.
                        if not folded.endswith(_LAUNCHER_SUFFIXES) and _is_native_binary_header(path):
                            continue
                        return True
                    text = path.read_text(encoding="utf-8", errors="ignore").casefold()
                except OSError:
                    return True
                if any(needle in text for needle in needles):
                    return True
                if preversioned_venv_name and _script_references_preversioned_venv(
                    text, preversioned_venv_name
                ):
                    return True
            if state.budget_exhausted:
                return True
        except OSError:
            return True
    return False


def _is_candidate_in_use(
    app_root: Path,
    candidate: Path,
    extra_needles: tuple[str, ...],
    state: _RunState,
    *,
    preversioned_venv_name: str | None = None,
) -> str | None:
    """Return a skip reason if ``candidate`` is referenced by a live process or launcher."""
    if _has_live_process_referencing_path(candidate, state):
        return "active-process-consumer"
    if _path_referenced_by_launchers(
        app_root,
        candidate,
        extra_needles,
        state,
        preversioned_venv_name=preversioned_venv_name,
    ):
        return "referenced-by-launcher"
    return None


def _tool_dir_referenced_by_launchers(
    app_root: Path, tool_dir: Path, state: _RunState
) -> bool:
    """Fail-closed check for launchers/scripts embedding ``<app_root>/tool/uv`` paths."""
    return _path_referenced_by_launchers(
        app_root, tool_dir, ("tool/uv", "tool\\uv"), state
    )


def _prune_unused_tool_dir(app_root: Path, state: _RunState) -> None:
    if state.exhausted():
        return
    tool_dir = app_root / "tool"
    if not os.path.lexists(tool_dir):
        return
    if not _is_contained_ordinary(state.home, tool_dir):
        state.skip(tool_dir, "indirect-path")
        return
    if classify(tool_dir) != "directory":
        return
    if not _has_external_uv(tool_dir, state):
        state.skip(tool_dir, "no-external-uv")
        return
    if _tool_dir_referenced_by_launchers(app_root, tool_dir, state):
        if not state.budget_exhausted:
            state.skip(tool_dir, "referenced-by-launcher")
        return
    with _try_hold_file_lock(app_root / ".install.lock", create=False) as install_ok:
        if not install_ok:
            state.skip(tool_dir, "active-install-lock")
            return
        latest = _latest_mtime(tool_dir, state)
        if latest is None or state.now - latest < state.min_age_seconds:
            return
        try:
            for entry in _iter_scandir_bounded(tool_dir, state):
                child = Path(entry.path)
                if indirect(child):
                    state.skip(tool_dir, "indirect-path")
                    return
                if not entry.is_file(follow_symlinks=False):
                    state.skip(tool_dir, "unexpected-tool-content")
                    return
                if entry.name.casefold() not in VENDORED_TOOL_FILES:
                    state.skip(tool_dir, "unexpected-tool-content")
                    return
            if state.budget_exhausted:
                return
        except OSError as exc:
            state.error(tool_dir, exc)
            return
        _safe_remove_tree(app_root, tool_dir, state)
