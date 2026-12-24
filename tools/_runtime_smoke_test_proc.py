"""Process, footprint-discovery, and passive mux helpers for runtime_smoke_test."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Union

SCHEMA = "copilot-extensions.runtime-smoke-test"
VERSION = 1
_REPARSE_ATTR: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

ProcessRow = Union[tuple[int, str], tuple[int, str, int]]


def list_processes(
    env: Mapping[str, str], *, deadline: float | None = None,
) -> tuple[list[ProcessRow] | None, str | None]:
    budget = 15.0 if deadline is None else remaining_budget(deadline, cap=15.0)
    if budget is None:
        return None, "budget exceeded before process census"
    if os.name == "nt":
        rc, out, err, err_msg = run_cmd(
            [
                "powershell.exe", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress",
            ],
            env=env, timeout=budget,
        )
        if err_msg is not None or rc != 0:
            return None, f"Win32_Process census failed: {err_msg or (err or out).strip()[:180]}"
        if not out.strip():
            return [], None
        parsed = extract_json(out.strip())
        if not isinstance(parsed, (dict, list)):
            return None, "Win32_Process census returned invalid JSON"
        items = [parsed] if isinstance(parsed, dict) else parsed
        rows: list[ProcessRow] = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("ProcessId"), int):
                cmd = item.get("CommandLine")
                if isinstance(cmd, str) and cmd:
                    parent = item.get("ParentProcessId")
                    pid = item["ProcessId"]
                    rows.append((pid, cmd, parent) if isinstance(parent, int) else (pid, cmd))
        return rows, None

    rc, out, err, err_msg = run_cmd(["ps", "-eo", "pid=,ppid=,args="], env=env, timeout=budget)
    if err_msg is not None or rc != 0:
        return None, f"ps process census failed: {err_msg or (err or out).strip()[:180]}"
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), parts[2], int(parts[1])))
    return rows, None


SUITE_COMMANDS: tuple[str, ...] = (
    "worktree-manager",
    "agent-worktrees",
    "agent-bridge",
    "agent-dispatch",
    "agent-vault",
    "agent-mcp",
    "agent-ssh",
)

READINESS_COMMANDS: tuple[str, ...] = (
    "agent-worktrees",
    "agent-bridge",
    "agent-dispatch",
    "agent-vault",
    "agent-mcp",
)

INACTIVE_READINESS_STATES: frozenset[str] = frozenset({
    "not-configured",
    "disabled",
    "optional-absent",
    "configuration-empty",
})

BENIGN_READINESS_STATES: frozenset[str] = frozenset({"ready"}) | INACTIVE_READINESS_STATES

INSTALL_ROOTS: tuple[str, ...] = (
    ".worktree-manager",
    ".agent-worktrees",
    ".agent-bridge",
    ".agent-dispatch",
    ".agent-vault",
    ".agent-mcp",
    ".agent-ssh",
    ".agent-logger",
    ".agent-machines",
    ".agent-codespaces",
    ".agent-containers",
    ".agent-pull-requests",
)

TRACEBACK_MARKERS: tuple[str, ...] = (
    "Traceback (most recent call last):",
    "ModuleNotFoundError:",
    "ImportError:",
    "SyntaxError:",
    "AttributeError:",
    "Unhandled exception",
)

_NO_MUX_SERVER_MARKERS: tuple[str, ...] = (
    "no server running",
    "failed to connect to server",
    "error connecting to",
    "no such file or directory",
    "no sessions",
    "can't find server",
)

_PROJECT_KEY_RE = re.compile(r"^  ([A-Za-z0-9][A-Za-z0-9._-]*):\s*(?:#.*)?$")
_KNOWLEDGE_ONLY_RE = re.compile(r"^\s*knowledge_only\s*:\s*(true|yes)\s*(?:#.*)?$", re.IGNORECASE)
_PSMUX_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_PSMUX_KEY_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
_PSMUX_MAX_FILES = 256
_PSMUX_MAX_BYTES = 4096
_PSMUX_QUERY = b"display-message -p '#{session_name}'\n"


@dataclass
class CheckResult:
    name: str
    status: str  # "pass" | "warn" | "fail" | "skip"
    duration_seconds: float
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "duration_seconds": round(self.duration_seconds, 3),
            "summary": self.summary,
            "details": self.details,
        }


def home_dir(env: Mapping[str, str]) -> Path:
    if _is_windows():
        raw = env.get("USERPROFILE") or env.get("HOME")
    else:
        raw = env.get("HOME") or env.get("USERPROFILE")
    return Path(raw) if raw else Path.home()


def remaining_budget(deadline: float, *, cap: float, reserve: float = 0.0) -> float | None:
    """Return bounded remaining seconds until ``deadline - reserve``, or ``None`` if expired."""
    left = deadline - time.monotonic() - reserve
    if left <= 0.0:
        return None
    return min(cap, left)


_CREATE_SUSPENDED = 0x00000004
_PROCESS_SUSPEND_RESUME = 0x0800


def _resume_suspended_windows_process(pid: int) -> str | None:
    """Resume a Windows process created with ``CREATE_SUSPENDED`` via ``NtResumeProcess``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return "WinDLL unavailable"
    kernel32: Any = win_dll("kernel32", use_last_error=True)
    ntdll: Any = win_dll("ntdll", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    ntdll.NtResumeProcess.restype = ctypes.c_long

    get_err = getattr(ctypes, "get_last_error", None)
    handle = int(kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, False, int(pid)) or 0)
    if not handle:
        code = get_err() if callable(get_err) else None
        return f"OpenProcess(PROCESS_SUSPEND_RESUME) failed (err={code})"
    try:
        status = int(ntdll.NtResumeProcess(handle))
        if status != 0:
            return f"NtResumeProcess failed (NTSTATUS={status:#x})"
        return None
    finally:
        try:
            kernel32.CloseHandle(handle)
        except OSError:
            pass


class _WindowsProbeJob:
    """Kill-on-close Win32 Job Object retaining descendant control past wrapper exit.

    Supports both single-command use and probe-scoped reuse (for example, keeping a
    cold-started disposable PSMux server alive across ``new-session`` -> ``new-window``
    -> ``kill-session`` before closing the Job at probe teardown).
    """

    def __init__(self) -> None:
        self._kernel32: Any = None
        self._handle: int = 0
        self.attached: bool = False
        self.attach_error: str | None = None

    def _ensure_job(self) -> str | None:
        if sys.platform != "win32":
            return None
        if self._handle:
            return None
        import ctypes
        from ctypes import wintypes

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            self.attach_error = "WinDLL unavailable"
            return self.attach_error
        get_err = getattr(ctypes, "get_last_error", None)
        kernel32: Any = win_dll("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = int(kernel32.CreateJobObjectW(None, None) or 0)
        if not job:
            code = get_err() if callable(get_err) else None
            self.attach_error = f"CreateJobObjectW failed (err={code})"
            return self.attach_error
        extended = _ExtendedLimit()
        extended.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(extended), ctypes.sizeof(extended)):
            code = get_err() if callable(get_err) else None
            kernel32.CloseHandle(job)
            self.attach_error = f"SetInformationJobObject failed (err={code})"
            return self.attach_error
        self._kernel32 = kernel32
        self._handle = job
        return None

    def assign_and_resume(self, proc: subprocess.Popen[str]) -> str | None:
        """Assign a ``CREATE_SUSPENDED`` process to this Job, then resume it."""
        if sys.platform != "win32":
            return None
        init_err = self._ensure_job()
        if init_err is not None:
            return init_err
        import ctypes

        get_err = getattr(ctypes, "get_last_error", None)
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            self.attach_error = "process handle unavailable"
            return self.attach_error
        if not self._kernel32.AssignProcessToJobObject(self._handle, int(proc_handle)):
            code = get_err() if callable(get_err) else None
            self.attach_error = f"AssignProcessToJobObject failed (err={code})"
            return self.attach_error
        self.attached = True
        resume_err = _resume_suspended_windows_process(proc.pid)
        if resume_err is not None:
            self.attach_error = resume_err
            return resume_err
        return None

    def terminate(self) -> str | None:
        if not self._handle or self._kernel32 is None:
            return self.attach_error or "Windows Job Object not attached"
        import ctypes

        err_msg: str | None = None
        if not self._kernel32.TerminateJobObject(self._handle, 1):
            get_err = getattr(ctypes, "get_last_error", None)
            code = get_err() if callable(get_err) else None
            err_msg = f"TerminateJobObject failed (err={code})"
        self.close()
        return err_msg

    def close(self) -> None:
        if self._handle and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except OSError:
                pass
            self._handle = 0


def _terminate_probe_tree(
    proc: subprocess.Popen[str],
    *,
    win_job: _WindowsProbeJob | None = None,
    terminate_job: bool = True,
) -> str | None:
    """Terminate only the probe-owned process tree created by ``run_cmd``."""
    errors: list[str] = []
    if sys.platform != "win32":
        killpg = getattr(os, "killpg", None)
        sigterm = getattr(signal, "SIGTERM", None)
        sigkill = getattr(signal, "SIGKILL", None)
        if callable(killpg) and sigterm is not None:
            try:
                killpg(proc.pid, sigterm)
            except ProcessLookupError:
                pass
            except OSError as exc:
                errors.append(f"SIGTERM pgid {proc.pid}: {exc}")
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            group_alive = proc.poll() is None
            if not group_alive:
                try:
                    killpg(proc.pid, 0)
                    group_alive = True
                except ProcessLookupError:
                    group_alive = False
                except OSError:
                    group_alive = False
            if group_alive and sigkill is not None:
                try:
                    killpg(proc.pid, sigkill)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    errors.append(f"SIGKILL pgid {proc.pid}: {exc}")
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError as exc:
                errors.append(f"kill pid {proc.pid}: {exc}")
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                errors.append(f"pid {proc.pid} did not exit after SIGKILL")
    else:
        job_terminated = False
        if terminate_job and win_job is not None and win_job.attached:
            job_err = win_job.terminate()
            if job_err is None:
                job_terminated = True
            else:
                errors.append(job_err)
        elif terminate_job and win_job is not None and win_job.attach_error:
            errors.append(f"job containment unavailable ({win_job.attach_error})")

        if not job_terminated:
            wrapper_exited = proc.poll() is not None
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                tk = subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5.0,
                    stdin=subprocess.DEVNULL,
                    creationflags=no_win,
                    check=False,
                )
                if tk.returncode != 0:
                    detail = (tk.stderr or tk.stdout).strip()[:120]
                    if wrapper_exited:
                        errors.append(
                            f"wrapper pid {proc.pid} already exited; taskkill /T could not confirm child cleanup "
                            f"(rc={tk.returncode}: {detail})"
                        )
                    elif proc.poll() is None:
                        errors.append(f"taskkill rc={tk.returncode}: {detail}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"taskkill failed: {exc}")
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError as exc:
                    errors.append(f"kill pid {proc.pid}: {exc}")
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            errors.append(f"pid {proc.pid} did not exit after tree termination")

    # Only close pipe streams when descendant termination succeeded; closing a pipe still
    # held by a reader thread + surviving child can block past the overall budget.
    if not errors and proc.poll() is not None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    if proc.poll() is None:
        return "; ".join(errors) if errors else f"pid {proc.pid} still running"
    return "; ".join(errors) if errors else None


def run_cmd(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 20.0,
    stdin_text: str | None = None,
    win_job: _WindowsProbeJob | None = None,
) -> tuple[int | None, str, str, str | None]:
    """Run a command fail-closed with process-tree containment and bounded timeout cleanup."""
    effective_timeout = max(0.5, timeout)
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = dict(env)
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | _CREATE_SUSPENDED
        )
    try:
        proc = subprocess.Popen(list(argv), **kwargs)
    except OSError as exc:
        return None, "", "", f"launch failed: {exc}"

    owns_job = win_job is None
    active_job: _WindowsProbeJob | None = None
    if sys.platform == "win32":
        active_job = _WindowsProbeJob() if win_job is None else win_job
        assign_err = active_job.assign_and_resume(proc)
        if assign_err is not None:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if owns_job:
                active_job.close()
            return None, "", "", f"Windows Job containment failed before resume: {assign_err}"
    try:
        out, err = proc.communicate(input=stdin_text, timeout=effective_timeout)
        return proc.returncode, out or "", err or "", None
    except subprocess.TimeoutExpired:
        cleanup_err = _terminate_probe_tree(proc, win_job=active_job, terminate_job=owns_job)
        if cleanup_err:
            return None, "", "", f"timed out after {timeout:.1f}s (cleanup incomplete: {cleanup_err})"
        return None, "", "", f"timed out after {timeout:.1f}s"
    except OSError as exc:
        _terminate_probe_tree(proc, win_job=active_job, terminate_job=owns_job)
        return None, "", "", f"execution failed: {exc}"
    finally:
        if owns_job and active_job is not None:
            active_job.close()


def extract_json(text: str) -> Any:
    """Parse JSON from stdout, tolerating leading non-JSON warning/banner lines."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        pass
    for idx, ch in enumerate(stripped):
        if ch in "{[":
            try:
                return json.loads(stripped[idx:])
            except ValueError:
                continue
    return None


def _has_runtime_metadata(home: Path, cmd: str) -> bool:
    root = home / f".{cmd}"
    if (root / "current-version").is_file() or (root / "versions").is_dir() or (root / "bin").is_dir():
        return True
    if cmd == "agent-worktrees" and (root / "projects.yaml").is_file():
        return True
    plugin_dir = home / ".copilot" / "installed-plugins" / "copilot-extensions" / cmd
    if cmd == "agent-ssh" and _new_application_footprint(home):
        # A promoted plugin can ship the protected carrier without installing its CLI.
        if (home / ".copilot-extensions" / "apps" / cmd / "current-version").is_file():
            return True
    elif plugin_dir.is_dir():
        return True
    if os.name != "nt":
        systemd_user = home / ".config" / "systemd" / "user"
        for wants in ("default.target.wants", "multi-user.target.wants"):
            unit_link = systemd_user / wants / f"{cmd}.service"
            if unit_link.exists() or unit_link.is_symlink():
                return True
    return False


def _new_application_footprint(home: Path) -> bool:
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        for path, is_expected_type in ((selector.parent, stat.S_ISDIR), (selector, stat.S_ISREG)):
            info = path.lstat()
            tag: int = getattr(info, "st_reparse_tag", 0)
            attributes: int = getattr(info, "st_file_attributes", 0)
            if (
                not is_expected_type(info.st_mode)
                or tag
                or attributes & _REPARSE_ATTR
            ):
                return False
        with selector.open("rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            return stream.read(9) in (b"new", b"new\n", b"new\r\n")
    except OSError:
        return False


def discover_expected_suite_commands(home: Path, env: Mapping[str, str]) -> list[str]:
    """Derive installed suite components from footprint metadata and PATH (supports subsets)."""
    expected: list[str] = []
    path_val = env.get("PATH")
    for cmd in SUITE_COMMANDS:
        if _has_runtime_metadata(home, cmd) or shutil.which(cmd, path=path_val) is not None:
            expected.append(cmd)
    return expected


def discover_default_project(home: Path) -> str | None:
    """Read the first registered project key from ``~/.agent-worktrees/projects.yaml``."""
    projects_file = home / ".agent-worktrees" / "projects.yaml"
    if not projects_file.is_file():
        return None
    try:
        lines = projects_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_projects = False
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_projects = stripped.startswith("projects:")
            continue
        if in_projects:
            match = _PROJECT_KEY_RE.match(line)
            if match:
                return match.group(1)
    return None


def is_project_knowledge_only(anchor: Path | None) -> bool:
    """Return True when ``<anchor>/.agent-worktrees/config.yaml`` declares ``knowledge_only: true``."""
    if anchor is None:
        return False
    cfg = anchor / ".agent-worktrees" / "config.yaml"
    if not cfg.is_file():
        return False
    try:
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            if _KNOWLEDGE_ONLY_RE.match(line):
                return True
    except OSError:
        return False
    return False


def resolve_anchor(
    env: Mapping[str, str],
    project: str | None,
    *,
    deadline: float | None = None,
) -> Path | None:
    if not project:
        return None
    aw = shutil.which("agent-worktrees", path=env.get("PATH"))
    if aw:
        budget = 15.0 if deadline is None else remaining_budget(deadline, cap=15.0)
        if budget is not None:
            rc, out, _err, err_msg = run_cmd([aw, "repos", "find", project], env=env, timeout=budget)
            if err_msg is None and rc == 0:
                for line in out.splitlines():
                    candidate = Path(line.strip())
                    if candidate.is_dir():
                        return candidate
    fallback = home_dir(env) / "src" / project
    return fallback if fallback.is_dir() else None


def _read_regular_ascii(path: Path) -> str:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{path.name} is not a regular file")
    with path.open("rb") as stream:
        raw = stream.read(_PSMUX_MAX_BYTES + 1)
    if not raw or len(raw) > _PSMUX_MAX_BYTES:
        raise ValueError(f"{path.name} exceeds size bounds")
    return raw.decode("ascii").strip()


def _passive_windows_psmux_sessions(
    env: Mapping[str, str],
    *,
    deadline: float,
) -> tuple[list[str] | None, str | None]:
    """Passively observe live ``wt-*`` PSMux sessions via native rendezvous IPC (no CLI spawn)."""
    raw_dir = env.get("PSMUX_DATA_DIR")
    if raw_dir is not None:
        if not raw_dir.strip() or not Path(raw_dir.strip()).is_absolute():
            return None, "invalid PSMUX_DATA_DIR for passive Windows mux observation"
        data_dir = Path(raw_dir.strip())
    else:
        data_dir = home_dir(env) / ".psmux"

    namespace = env.get("COPILOT_DRIVER_PSMUX_NAMESPACE", "")
    if namespace and not _PSMUX_NAMESPACE_RE.fullmatch(namespace):
        return None, "invalid COPILOT_DRIVER_PSMUX_NAMESPACE for passive Windows mux observation"
    prefix = f"{namespace}__" if namespace else ""

    if not data_dir.exists():
        return [], None
    if not data_dir.is_dir():
        return None, f"PSMux data path is not a directory: {data_dir}"

    entries: list[str] = []
    try:
        with os.scandir(data_dir) as iterator:
            for entry in iterator:
                if remaining_budget(deadline, cap=1.0) is None:
                    return None, "budget exceeded scanning PSMux registrations"
                if len(entries) >= _PSMUX_MAX_FILES:
                    return None, "PSMux registration directory exceeded bounded entry cap"
                entries.append(entry.name)
    except OSError as exc:
        return None, f"failed to read PSMux registration dir: {exc}"

    bases = sorted({
        name[:-5]
        for name in entries
        if name.endswith(".port") and (not prefix or name.startswith(prefix))
    })
    if not bases:
        return [], None

    scheme = b"AU" + b"TH "
    found: list[str] = []
    unavailable_reasons: list[str] = []
    for base in bases:
        step = remaining_budget(deadline, cap=1.0)
        if step is None:
            return None, "budget exceeded querying PSMux native IPC"
        port_file = data_dir / f"{base}.port"
        key_file = data_dir / f"{base}.key"
        if not key_file.exists():
            continue
        try:
            port_text = _read_regular_ascii(port_file)
            key_text = _read_regular_ascii(key_file)
            if not port_text.isdecimal() or not (0 < int(port_text) < 65536):
                raise ValueError(f"invalid port in {port_file.name}")
            if not _PSMUX_KEY_RE.fullmatch(key_text):
                raise ValueError(f"invalid key in {key_file.name}")
            port = int(port_text)
        except (OSError, ValueError) as exc:
            unavailable_reasons.append(str(exc))
            continue

        try:
            with socket.create_connection(("127.0.0.1", port), timeout=step) as conn:
                conn.settimeout(step)
                conn.sendall(scheme + key_text.encode("ascii") + b"\n" + _PSMUX_QUERY)
                try:
                    conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                buf = bytearray()
                while True:
                    left = remaining_budget(deadline, cap=1.0)
                    if left is None:
                        raise TimeoutError("PSMux IPC read timed out")
                    conn.settimeout(left)
                    chunk = conn.recv(min(1024, _PSMUX_MAX_BYTES + 1 - len(buf)))
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > _PSMUX_MAX_BYTES:
                        raise ValueError("PSMux IPC response exceeded byte limit")
            ack, sep, body = bytes(buf).partition(b"\n")
            if not sep or ack.rstrip(b"\r") != b"OK":
                unavailable_reasons.append(f"{base}: native IPC auth not confirmed")
                continue
            session_name = body.decode("utf-8", errors="replace").strip()
            if session_name.startswith("wt-"):
                found.append(session_name)
        except ConnectionRefusedError:
            continue
        except (OSError, ValueError, TimeoutError) as exc:
            unavailable_reasons.append(f"{base}: {exc}")

    if unavailable_reasons:
        err_msg = (
            f"passive Windows PSMux observation incomplete/unavailable "
            f"({len(unavailable_reasons)} error(s): {unavailable_reasons[0]})"
        )
        return (found if found else None), err_msg
    return found, None


def _is_windows() -> bool:
    return os.name == "nt"


def list_local_wt_mux_sessions(
    env: Mapping[str, str],
    *,
    deadline: float | None = None,
) -> tuple[list[str] | None, str | None]:
    """Return ``(wt_sessions, error)`` passively without invoking cleanup-bearing PSMux CLI."""
    effective_deadline = (time.monotonic() + 8.0) if deadline is None else deadline
    if _is_windows():
        return _passive_windows_psmux_sessions(env, deadline=effective_deadline)

    mux = shutil.which("tmux", path=env.get("PATH"))
    if not mux:
        return [], None
    budget = remaining_budget(effective_deadline, cap=8.0)
    if budget is None:
        return None, "budget exceeded before mux session inspection"
    rc, out, err, err_msg = run_cmd([mux, "list-sessions", "-F", "#{session_name}"], env=env, timeout=budget)
    if err_msg is not None:
        return None, f"mux list-sessions failed: {err_msg}"
    if rc == 0:
        return [line.strip() for line in out.splitlines() if line.strip().startswith("wt-")], None
    combined = f"{err}\n{out}".lower()
    if any(marker in combined for marker in _NO_MUX_SERVER_MARKERS):
        return [], None
    return None, f"mux list-sessions exited rc={rc}: {(err or out).strip()[:160]}"


def analyze_picker_captures(captures: Sequence[str]) -> tuple[str, str, dict[str, Any]]:
    """Analyze scraped Picker TUI screens for crashes/tracebacks and stale ``MUX(?)`` rows."""
    non_empty = [c for c in captures if c.strip()]
    if not non_empty:
        return "fail", "Picker TUI produced empty screen capture", {"mux_unknown_count": 0, "tracebacks": []}
    tracebacks: list[str] = []
    mux_unknown_lines: list[str] = []
    for screen in non_empty:
        for marker in TRACEBACK_MARKERS:
            if marker in screen and marker not in tracebacks:
                tracebacks.append(marker)
        for line in screen.splitlines():
            if "MUX(?)" in line:
                mux_unknown_lines.append(line.strip()[:140])
    details = {
        "screens_captured": len(non_empty),
        "tracebacks": tracebacks,
        "mux_unknown_count": len(mux_unknown_lines),
        "mux_unknown_sample": mux_unknown_lines[:5],
    }
    if tracebacks:
        return "fail", f"Picker TUI crashed: {', '.join(tracebacks)}", details
    if mux_unknown_lines:
        return (
            "warn",
            (
                f"Picker rendered cleanly across {len(non_empty)} screen(s), "
                f"but found {len(mux_unknown_lines)} stale MUX(?) line(s)"
            ),
            details,
        )
    return "pass", f"Picker rendered cleanly across {len(non_empty)} pivot capture(s), 0 MUX(?)", details
