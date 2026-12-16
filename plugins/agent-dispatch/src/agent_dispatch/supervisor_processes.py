"""Retire Windows supervisor service process generations.

The Windows interactive-service launcher uses ``conhost --headless`` and
PowerShell, so neither Scheduled Tasks nor the HKCU Run registration owns the
whole live process tree.  A runtime update must therefore reconcile the process
inventory explicitly before starting the current launcher.
"""

from __future__ import annotations

import json
import logging
import ntpath
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

from .procutil import no_window_kwargs, powershell_host

log = logging.getLogger(__name__)

_ENUM_TIMEOUT_S = 15.0
_AGENT_DISPATCH_NAMES = ("agent_dispatch", "agent-dispatch")


@dataclass(frozen=True)
class WindowsProcess:
    """The process metadata needed to identify a supervisor generation."""

    pid: int
    parent_pid: int
    executable: str = ""
    command_line: str = ""
    start_time: str = ""


@dataclass
class SupervisorRetireResult:
    """Outcome of one best-effort supervisor-generation retirement."""

    selected: list[int] = field(default_factory=list)
    retired: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _tokens(command_line: str) -> list[str]:
    if not command_line:
        return []
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        split = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
        split.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        split.restype = ctypes.POINTER(wintypes.LPWSTR)
        free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        count = ctypes.c_int()
        values = split(command_line, ctypes.byref(count))
        if not values:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return [values[index] for index in range(count.value)]
        finally:
            if free(values):
                raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [value.strip('"') for value in shlex.split(command_line, posix=False)]
    except ValueError:
        return []


def _basename(token: str) -> str:
    return token.strip('"').rsplit("/", 1)[-1].rsplit("\\", 1)[-1]


def _agent_dispatch_argv(command_line: str) -> list[str]:
    tokens = _tokens(command_line)
    if not tokens:
        return []
    index = 1
    if _basename(tokens[0]).removesuffix(".exe") not in _AGENT_DISPATCH_NAMES:
        while index < len(tokens):
            value = tokens[index]
            if value == "-m":
                if index + 1 >= len(tokens) or tokens[index + 1] not in _AGENT_DISPATCH_NAMES:
                    return []
                index += 2
                break
            if not value.startswith("-") or value.startswith("-c"):
                return []
            index += 2 if value in {"-X", "-W", "--check-hash-based-pycs"} else 1
        else:
            return []
    argv = tokens[index:]
    while argv and argv[0].startswith("-"):
        option, equals, _value = argv[0].partition("=")
        if option in {"--local", "--shared"} and not equals:
            argv = argv[1:]
        elif option in {"--url", "--token", "--control-token"}:
            if equals:
                argv = argv[1:]
            elif len(argv) >= 2 and not argv[1].startswith("--"):
                argv = argv[2:]
            else:
                return []
        else:
            return []
    return argv


def _under_install_root(path: str, install_dir: str | Path) -> bool:
    if not path:
        return False
    try:
        candidate = ntpath.normcase(ntpath.abspath(path.strip('"')))
        root = ntpath.normcase(ntpath.abspath(str(install_dir)))
        return ntpath.commonpath([candidate, root]) == root
    except (OSError, ValueError):
        return False


def _has_install_marker(process: WindowsProcess, install_dir: str | Path) -> bool:
    if _basename(process.executable).lower() not in {"python.exe", "pythonw.exe"}:
        return False
    tokens = _tokens(process.command_line)
    if len(tokens) < 5 or tokens[1] != "-X":
        return False
    marker = "agent_dispatch_install_dir="
    if not tokens[2].startswith(marker):
        return False
    declared = tokens[2][len(marker):]
    return (
        ntpath.isabs(declared)
        and ntpath.normcase(ntpath.abspath(tokens[0])) == ntpath.normcase(process.executable)
        and ntpath.normcase(ntpath.abspath(declared)) == ntpath.normcase(ntpath.abspath(str(install_dir)))
    )


def _is_supervisor_runtime(process: WindowsProcess, install_dir: str | Path) -> bool:
    if not (_under_install_root(process.executable, install_dir) or _has_install_marker(process, install_dir)):
        return False
    argv = _agent_dispatch_argv(process.command_line)
    if not argv:
        return False
    if argv[0] != "supervise":
        return False
    return len(argv) == 1 or argv[1] == "serve" or argv[1].startswith("-")


def _is_materialized_supervisor_child(
    process: WindowsProcess,
    install_dir: str | Path,
    run_dir: str | Path,
) -> bool:
    """True for a registrar child identified by its supervisor-owned spec path."""

    if not (_under_install_root(process.executable, install_dir) or _has_install_marker(process, install_dir)):
        return False
    argv = _agent_dispatch_argv(process.command_line)
    if not argv:
        return False
    spec = None
    if argv[:2] in (["emitter", "serve"], ["schedule", "serve"]) and len(argv) >= 3:
        spec = argv[2]
    elif argv[0] == "webhook":
        for index, value in enumerate(argv[1:], start=1):
            if value == "--config" and index + 1 < len(argv):
                spec = argv[index + 1]
            elif value.startswith("--config="):
                spec = value.partition("=")[2]
    if not spec:
        return False
    spec_root = ntpath.normcase(
        ntpath.abspath(ntpath.join(str(run_dir), "supervisor"))
    ).rstrip("\\") + "\\"
    try:
        return ntpath.normcase(ntpath.abspath(spec)).startswith(spec_root)
    except (OSError, ValueError):
        return False


def _is_supervisor_wrapper(process: WindowsProcess, install_dir: str | Path) -> bool:
    launcher = ntpath.normcase(
        ntpath.abspath(ntpath.join(str(install_dir), "supervise-service.ps1"))
    )
    command_line = ntpath.normcase(process.command_line.replace('"', ""))
    return launcher in command_line


_OPAQUE_SUPERVISOR_SERVICES = frozenset(
    {"agent-dispatch-supervisor", "agent-dispatch-lane", "agent-dispatch-registration"}
)


def _discover_registered_supervisors(
    processes: Iterable[WindowsProcess], install_dir: str | Path,
) -> tuple[set[int], dict[int, str], dict[int, str]]:
    """Return ``(verified_roots, verified_births, cooperative_only_births)``.

    Opaque Session-0 candidates (empty ``executable`` and ``command_line``) must
    name a supervisor-specific service (never the shared ``agent-dispatch``
    service used by coordinators) and carry a non-empty registered ``birth``.
    Only ``identity_state == "matching"`` authorizes forceful tree termination;
    opaque candidates whose live birth cannot be queried cross-session are
    placed in ``cooperative_only_births`` so only a birth-bound cooperative
    retirement sentinel is sent to them.
    """
    candidates: dict[str, WindowsProcess] = {}
    opaque_candidates: dict[str, WindowsProcess] = {}
    for process in processes:
        if _is_supervisor_runtime(process, install_dir):
            continue
        if not process.executable and not process.command_line:
            opaque_candidates[str(process.pid)] = process
            continue
        if (
            _basename(process.executable).lower() not in {"python.exe", "pythonw.exe"}
            or not process.start_time.isascii() or not process.start_time.isdigit()
        ):
            continue
        argv = _agent_dispatch_argv(process.command_line)
        if argv and argv[0] == "supervise" and (
            len(argv) == 1 or argv[1] == "serve" or argv[1].startswith("-")
        ):
            candidates[str(process.pid)] = process
    if not candidates and not opaque_candidates:
        return set(), {}, {}
    from agent_procutil._daemon_instance_identity import identity_state, path_identity
    from agent_procutil._daemon_instance_io import expanded_path as _expanded_path
    from agent_procutil.daemon_instances import inspect_instances

    root = ntpath.normcase(str(_expanded_path(Path(install_dir))))
    device, inode = path_identity(Path(install_dir))
    verified: set[int] = set()
    verified_births: dict[int, str] = {}
    cooperative_only: dict[int, str] = {}
    for record in inspect_instances():
        pid_text = record.get("pid", "")
        candidate = candidates.get(pid_text)
        opaque = False
        if candidate is None:
            candidate = opaque_candidates.get(pid_text)
            opaque = candidate is not None
        service = record.get("service")
        display = str(record.get("display") or "").strip()
        is_legacy_supervisor_receipt = (
            service == "agent-dispatch"
            and (display == "agent_dispatch supervise" or display.startswith("agent_dispatch supervise "))
        )
        allowed_opaque = service in _OPAQUE_SUPERVISOR_SERVICES or is_legacy_supervisor_receipt
        allowed_visible = service in (_OPAQUE_SUPERVISOR_SERVICES | {"agent-dispatch"})
        if (
            candidate is None
            or not (allowed_opaque if opaque else allowed_visible)
            or any(
                record.get(key) != value
                for key, value in {
                    "purpose": "production",
                    "lifecycle": "resident",
                    "state": "running",
                    "protected": "0",
                }.items()
            )
        ):
            continue
        recorded_root = record.get("runtime_root", "")
        if service in {"agent-dispatch", "agent-dispatch-supervisor", "agent-dispatch-lane"}:
            if (
                record.get("runtime_device") != device
                or record.get("runtime_inode") != inode
                or ntpath.normcase(ntpath.abspath(recorded_root)) != root
            ):
                continue
        elif not _under_install_root(recorded_root, root):
            continue
        birth = record.get("birth", "")
        if not isinstance(birth, str) or not birth:
            continue
        if not opaque:
            if birth != "windows:" + candidate.start_time:
                continue
            state = identity_state(candidate.pid, birth)
            if state in {"dead", "reused"}:
                continue
            if state != "matching":
                raise RuntimeError("registered supervisor native identity is unavailable")
            verified.add(candidate.pid)
            verified_births[candidate.pid] = birth
        else:
            state = identity_state(candidate.pid, birth)
            if state in {"dead", "reused"}:
                continue
            if state == "matching":
                verified.add(candidate.pid)
                verified_births[candidate.pid] = birth
            else:
                cooperative_only[candidate.pid] = birth
    return verified, verified_births, cooperative_only


def _registered_supervisor_roots(
    processes: Iterable[WindowsProcess], install_dir: str | Path,
) -> set[int]:
    verified, _, _ = _discover_registered_supervisors(processes, install_dir)
    return verified


_DEFAULT_REGISTERED_ROOTS = _registered_supervisor_roots


def select_supervisor_generation_pids(
    processes: Iterable[WindowsProcess],
    install_dir: str | Path,
    *,
    run_dir: str | Path | None = None,
    registered_roots: Iterable[int] = (),
) -> list[int]:
    """Select every wrapper/supervisor root and descendant, roots first.

    Producer commands are supported standalone surfaces and are selected only
    when ancestry or their supervisor-owned materialized spec proves ownership.
    """

    records = {process.pid: process for process in processes if process.pid > 0}
    effective_run_dir = run_dir or os.environ.get("AGENT_DISPATCH_RUN_DIR")
    if not effective_run_dir:
        effective_run_dir = Path(install_dir) / "run"
    children: dict[int, list[int]] = {}
    for process in records.values():
        children.setdefault(process.parent_pid, []).append(process.pid)

    selected = {
        process.pid
        for process in records.values()
        if _is_supervisor_wrapper(process, install_dir)
        or _is_supervisor_runtime(process, install_dir)
        or _is_materialized_supervisor_child(
            process,
            install_dir,
            effective_run_dir,
        )
    }
    selected.update(pid for pid in registered_roots if pid in records)
    stack = list(selected)
    while stack:
        parent = stack.pop()
        for child in children.get(parent, []):
            if child not in selected:
                selected.add(child)
                stack.append(child)

    def depth(pid: int) -> int:
        seen: set[int] = set()
        current = records.get(pid)
        value = 0
        while current is not None and current.parent_pid in records:
            if current.parent_pid in seen:
                break
            seen.add(current.parent_pid)
            value += 1
            current = records.get(current.parent_pid)
        return value

    return sorted(selected, key=lambda pid: (depth(pid), pid))


def parse_windows_process_json(text: str) -> list[WindowsProcess]:
    """Parse the compact JSON emitted by the Win32_Process inventory query."""

    if not text.strip():
        return []
    payload = json.loads(text)
    rows = payload if isinstance(payload, list) else [payload]
    result: list[WindowsProcess] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            pid = int(row.get("ProcessId") or 0)
            parent_pid = int(row.get("ParentProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        result.append(
            WindowsProcess(
                pid=pid,
                parent_pid=parent_pid,
                executable=str(row.get("ExecutablePath") or ""),
                command_line=str(row.get("CommandLine") or ""),
                start_time=str(row.get("CreationFileTime") or ""),
            )
        )
    return result


def iter_windows_processes(*, timeout: float = _ENUM_TIMEOUT_S) -> list[WindowsProcess]:
    """Read the Windows process inventory (best-effort)."""

    script = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$rows = @(Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine,"
        "@{Name='CreationFileTime';Expression={if($_.CreationDate){"
        "$_.CreationDate.ToUniversalTime().ToFileTimeUtc().ToString()}}}); "
        "[Console]::Out.Write((ConvertTo-Json -InputObject $rows -Compress))"
    )
    completed = subprocess.run(
        [
            powershell_host(),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
        **no_window_kwargs(),
    )
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or "Win32_Process query failed").strip())
    from zdd.diagnostics import process_start_time

    records = []
    for process in parse_windows_process_json(completed.stdout or ""):
        actual = process_start_time(process.pid)
        # CIM keeps microseconds; the shared terminator requires the exact
        # 100-ns handle token, obtained only after checking the census identity.
        matching = (actual and actual.isdigit() and process.start_time.isdigit()
                    and int(actual) // 10 == int(process.start_time) // 10)
        records.append(replace(process, start_time=actual if matching and actual is not None else ""))
    return records


def terminate_process(pid: int, *, expected_start_time: str = "") -> bool:
    """Retire through the shared creation-identity-bound Windows handle."""
    from zdd.diagnostics import terminate_pid_if_identity

    result = terminate_pid_if_identity(pid, expected_start_time, exit_timeout=5)
    if result.get("killed") and result.get("exit_confirmed"):
        return True
    from zdd.diagnostic_exit import pid_alive_windows

    return not pid_alive_windows(pid)


def retire_windows_supervisor_generations(
    install_dir: str | Path,
    *,
    list_processes: Callable[[], list[WindowsProcess]] = iter_windows_processes,
    terminate: Callable[[int], bool] = terminate_process,
    graceful_retire: Callable[[Path, Iterable[int]], set[int]] | None = None,
    platform_name: str | None = None,
    run_dir: str | Path | None = None,
) -> SupervisorRetireResult:
    """Retire every installed supervisor wrapper/master/child generation."""

    result = SupervisorRetireResult()
    if (platform_name or os.name) != "nt":
        return result
    effective_run_dir = Path(
        run_dir or os.environ.get("AGENT_DISPATCH_RUN_DIR") or (Path(install_dir) / "run")
    )
    attempted: set[int] = set()
    for _ in range(3):
        try:
            processes = list_processes()
        except Exception as exc:
            result.errors.append(f"process enumeration failed: {exc}")
            break
        try:
            verified_births: dict[int, str] = {}
            cooperative_only_births: dict[int, str] = {}
            if _registered_supervisor_roots is _DEFAULT_REGISTERED_ROOTS:
                registered_roots, verified_births, cooperative_only_births = (
                    _discover_registered_supervisors(processes, install_dir)
                )
            else:
                registered_roots = _registered_supervisor_roots(processes, install_dir)
        except Exception as exc:
            result.errors.append(f"native supervisor custody unavailable: {exc}")
            break
        selected = [
            pid
            for pid in select_supervisor_generation_pids(
                processes,
                install_dir,
                run_dir=effective_run_dir,
                registered_roots=registered_roots,
            )
            if pid not in attempted
        ]
        coop_pids = [
            pid for pid in sorted(cooperative_only_births) if pid not in attempted and pid not in selected
        ]
        if not selected and not coop_pids:
            break
        result.selected.extend(selected)
        result.selected.extend(coop_pids)
        pending = [pid for pid in selected if pid != os.getpid()]
        pending_coop = [pid for pid in coop_pids if pid != os.getpid()]
        attempted.update(selected)
        attempted.update(coop_pids)

        target_births: dict[int, str] = dict(verified_births)
        target_births.update(cooperative_only_births)
        for process in processes:
            if process.pid not in target_births and process.start_time.isdigit():
                target_births[process.pid] = "windows:" + process.start_time

        all_pending = pending + pending_coop
        gracefully_retired: set[int] = set()
        if all_pending:
            if graceful_retire is not None:
                gracefully_retired = set(graceful_retire(effective_run_dir, all_pending))
            elif terminate is terminate_process:
                from zdd.diagnostic_exit import pid_alive_windows
                from .supervisor_retire_signal import request_graceful_retirement

                gracefully_retired = request_graceful_retirement(
                    effective_run_dir,
                    all_pending,
                    is_alive=pid_alive_windows,
                    target_births=target_births,
                )
        for pid in pending_coop:
            if pid in gracefully_retired:
                result.retired.append(pid)
            else:
                # Never call forceful TerminateProcess on a PID whose live birth
                # could not be verified cross-session.
                result.errors.append(
                    f"cooperative retirement timed out for unverified opaque pid={pid}"
                )
        for pid in pending:
            if pid in gracefully_retired:
                result.retired.append(pid)
                continue
            if terminate is terminate_process:
                snapshot = next(process for process in processes if process.pid == pid)
                expected = snapshot.start_time
                if not expected and pid in verified_births:
                    reg_birth = verified_births[pid]
                    if reg_birth.startswith("windows:"):
                        expected = reg_birth.partition(":")[2]
                stopped = terminate_process(pid, expected_start_time=expected)
            else:
                stopped = terminate(pid)
            if stopped:
                result.retired.append(pid)
            else:
                result.errors.append(f"terminate pid={pid} failed")
    return result
