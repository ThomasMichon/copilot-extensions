"""Cross-platform contract and headless Scheduled Task spec for Windows ``<host>-wsl`` cold-boot Podman keepers.

Keeping rootless Podman and ``komodo-periphery`` alive inside a Windows WSL2
distro across cold reboots without interactive logon requires:

1. A headless Windows Scheduled Task that NEVER launches bare ``wsl.exe`` in a
   visible console window and ALWAYS invokes ``pythonw.exe`` directly to run the
   admitted ``fleet_manager.wsl_podman_keeper`` Python entrypoint (preserving
   nonzero keeper exit codes for Task Scheduler ``RestartOnFailure``, never
   wrapping in ``conhost.exe --headless`` which masks child exit status).
2. Daemon instance admission via ``agent_procutil.daemon_instances.admit_daemon_instance``
   before spawning the child ``wsl.exe`` keepalive process, retaining the guard
   for the keeper's full lifetime and terminating the child cleanly on exit.
3. Explicit distinction between unattended cold-boot triggers
   (``AtStartup`` + ``S4U`` / ``Password``) and interactive-only triggers
   (``AtLogon`` + ``InteractiveToken``).
4. Fail-closed scheduling eligibility: a Windows ``<host>-wsl`` target is refused
   unless fresh evidence proves the keeper is installed, cold-boot verified,
   rootless ``podman.sock`` is ready, and ``komodo-periphery`` is connected.
"""

from __future__ import annotations

import argparse
import json
import ntpath
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol
from xml.sax.saxutils import escape as xml_escape

from agent_procutil.daemon_instances import admit_daemon_instance

from .planning import PlanError, digest, identifier, integer
from .podman_verifier import verify_rootless_podman_socket

KEEPER_SCHEMA = "fleet-manager.wsl-podman-keeper.v1"
KEEPER_DAEMON_SERVICE = "fleet-manager-wsl-podman-keeper"
DEFAULT_MAX_VERIFICATION_AGE_SECONDS = 900
DEFAULT_KEEPER_MODULE = "fleet_manager.wsl_podman_keeper"

_POSIX_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
_DISTRO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_TASK_NAME = re.compile(r"\\?[A-Za-z0-9][A-Za-z0-9_./\\-]{0,127}\Z")
_MODULE_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*\Z")
_RESTART_INTERVAL_RE = re.compile(
    r"P(?:(?P<days>[0-9]+)D)?(?:T(?:(?P<hours>[0-9]+)H)?(?:(?P<minutes>[0-9]+)M)?(?:(?P<seconds>[0-9]+)S)?)?\Z"
)
_MIN_RESTART_INTERVAL_SECONDS = 60
_MAX_RESTART_INTERVAL_SECONDS = 31 * 86_400
_ALLOWED_WRAPPERS = frozenset({"pythonw"})
_ALLOWED_TRIGGERS = frozenset({"AtStartup", "AtLogon"})
_ALLOWED_LOGON_TYPES = frozenset({"S4U", "Password", "InteractiveToken"})
_COLD_BOOT_LOGON_TYPES = frozenset({"S4U", "Password"})
_FORBIDDEN_DIRECT_EXECUTABLES = frozenset({
    "wsl.exe",
    "wsl",
    "conhost.exe",
    "conhost",
    "cmd.exe",
    "cmd",
    "powershell.exe",
    "powershell",
    "pwsh.exe",
    "pwsh",
    "python.exe",
    "python",
})


def _validate_restart_interval(value: object) -> str:
    """Validate Task Scheduler RestartOnFailure/Interval (1 minute to 31 days inclusive)."""
    if type(value) is not str:
        raise PlanError("WSL keeper restart_interval must be an ISO-8601 duration between 1 minute and 31 days")
    match = _RESTART_INTERVAL_RE.fullmatch(value)
    if match is None:
        raise PlanError("WSL keeper restart_interval must be an ISO-8601 duration between 1 minute and 31 days")
    days_s, hours_s, mins_s, secs_s = (
        match.group("days"), match.group("hours"), match.group("minutes"), match.group("seconds"),
    )
    if days_s is None and hours_s is None and mins_s is None and secs_s is None:
        raise PlanError("WSL keeper restart_interval must specify at least one duration unit")
    if "T" in value and hours_s is None and mins_s is None and secs_s is None:
        raise PlanError("WSL keeper restart_interval cannot end with an empty 'T' time designator")
    total_seconds = (
        int(days_s or 0) * 86_400
        + int(hours_s or 0) * 3_600
        + int(mins_s or 0) * 60
        + int(secs_s or 0)
    )
    if total_seconds < _MIN_RESTART_INTERVAL_SECONDS or total_seconds > _MAX_RESTART_INTERVAL_SECONDS:
        raise PlanError(
            "WSL keeper restart_interval must be between 1 minute (PT1M) and 31 days (P31D) "
            "per Windows Task Scheduler schema limits"
        )
    return value


def _validate_windows_path(path: object, label: str) -> str:
    if type(path) is not str or not path:
        raise PlanError(f"{label} must be a non-empty Windows path")
    if len(path) > 512 or any(ord(ch) < 32 or ch in '"\r\n\0' for ch in path):
        raise PlanError(f"{label} contains unsupported characters")
    if path.startswith("\\\\") or ".." in path.replace("/", "\\").split("\\"):
        raise PlanError(f"{label} cannot use UNC or relative parent traversal")
    if not re.match(r"^[A-Za-z]:\\", path):
        raise PlanError(f"{label} must be an absolute Windows drive path")
    return path


@dataclass(frozen=True)
class WslPodmanKeeperSpec:
    """Declarative Windows Scheduled Task specification for a ``<host>-wsl`` Podman keeper."""

    machine: str
    distro: str
    wsl_user: str
    wsl_uid: int
    principal: str
    trigger: str = "AtStartup"
    logon_type: str = "S4U"
    wrapper_mode: str = "pythonw"
    pythonw_path: str = r"C:\Program Files\Python311\pythonw.exe"
    keeper_module: str = DEFAULT_KEEPER_MODULE
    conhost_path: str = r"C:\Windows\System32\conhost.exe"
    wsl_exe_path: str = r"C:\Windows\System32\wsl.exe"
    task_name: str | None = None
    restart_count: int = 3
    restart_interval: str = "PT1M"
    execution_time_limit: str = "PT0S"
    podman_socket: str | None = None
    periphery_unit: str = "komodo-periphery.service"

    def __post_init__(self) -> None:
        identifier(self.machine, "WSL keeper machine")
        if type(self.distro) is not str or not _DISTRO_NAME.fullmatch(self.distro):
            raise PlanError("WSL keeper distro name is invalid")
        if (type(self.wsl_user) is not str
                or not _POSIX_USER.fullmatch(self.wsl_user)
                or self.wsl_user == "root"):
            raise PlanError("WSL keeper wsl_user must be a valid non-root POSIX user")
        integer(self.wsl_uid, "WSL keeper wsl_uid", minimum=1000, maximum=65533)
        if (type(self.principal) is not str
                or not re.fullmatch(r"[A-Za-z0-9_.\\@-]{1,128}", self.principal)):
            raise PlanError("WSL keeper principal is invalid")
        if self.trigger not in _ALLOWED_TRIGGERS:
            raise PlanError("WSL keeper trigger must be 'AtStartup' or 'AtLogon'")
        if self.logon_type not in _ALLOWED_LOGON_TYPES:
            raise PlanError("WSL keeper logon_type must be 'S4U', 'Password', or 'InteractiveToken'")
        if self.trigger == "AtStartup" and self.logon_type == "InteractiveToken":
            raise PlanError(
                "AtStartup cold-boot keeper cannot use InteractiveToken; use S4U or Password"
            )
        if self.wrapper_mode not in _ALLOWED_WRAPPERS:
            raise PlanError(
                "WSL keeper wrapper_mode must be 'pythonw' "
                "(conhost-headless masks nonzero keeper exit codes from Task Scheduler RestartOnFailure)"
            )

        _validate_windows_path(self.wsl_exe_path, "wsl_exe_path")
        if ntpath.basename(self.wsl_exe_path).lower() != "wsl.exe":
            raise PlanError("wsl_exe_path must reference wsl.exe")

        _validate_windows_path(self.pythonw_path, "pythonw_path")
        if type(self.keeper_module) is not str or not _MODULE_NAME.fullmatch(self.keeper_module):
            raise PlanError("WSL keeper keeper_module must be a valid dotted Python module")
        py_base = ntpath.basename(self.pythonw_path).lower()
        if py_base != "pythonw.exe":
            raise PlanError("pythonw wrapper_mode requires pythonw.exe (never bare console python/wsl)")

        effective_task = self.effective_task_name
        if not _TASK_NAME.fullmatch(effective_task):
            raise PlanError("WSL keeper task_name is invalid")

        integer(self.restart_count, "WSL keeper restart_count", minimum=1, maximum=10)
        _validate_restart_interval(self.restart_interval)
        if self.execution_time_limit != "PT0S":
            raise PlanError("WSL keeper execution_time_limit must be 'PT0S' for resident survival")
        if (type(self.periphery_unit) is not str
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,62}\.service\Z", self.periphery_unit)):
            raise PlanError("WSL keeper periphery_unit must be a valid systemd .service unit name")

        socket_path = verify_rootless_podman_socket(self.effective_podman_socket)
        if not socket_path.startswith(f"/run/user/{self.wsl_uid}/"):
            raise PlanError("WSL keeper podman_socket UID must match wsl_uid")

    @property
    def effective_task_name(self) -> str:
        if self.task_name is not None:
            return self.task_name
        return rf"\FleetManager\WslPodmanKeeper-{self.machine}"

    @property
    def effective_podman_socket(self) -> str:
        if self.podman_socket is not None:
            return self.podman_socket
        return f"/run/user/{self.wsl_uid}/podman/podman.sock"

    @property
    def cold_boot_capable(self) -> bool:
        return self.trigger == "AtStartup" and self.logon_type in _COLD_BOOT_LOGON_TYPES


def _validate_headless_action(executable: str, arguments: list[str]) -> None:
    """Assert the Scheduled Task action invokes pythonw.exe directly and preserves keeper exit codes."""
    base = ntpath.basename(executable).lower()
    if base in _FORBIDDEN_DIRECT_EXECUTABLES or base != "pythonw.exe":
        raise PlanError(
            "WSL keeper Scheduled Task must invoke pythonw.exe directly "
            "(never bare wsl.exe, console shells, or conhost.exe which masks exit codes)"
        )
    if len(arguments) < 3 or arguments[:2] != ["-I", "-m"]:
        raise PlanError("pythonw.exe wrapper must invoke the admitted Python keeper entrypoint (-I -m ...)")


def _in_distro_keepalive_command(spec: WslPodmanKeeperSpec) -> str:
    return (
        f"systemctl --user start podman.socket {spec.periphery_unit} "
        "&& exec sleep infinity"
    )


def render_keeper_task_spec(spec: WslPodmanKeeperSpec) -> dict[str, Any]:
    """Render a deterministic, cross-platform headless Windows Scheduled Task specification."""
    if type(spec) is not WslPodmanKeeperSpec:
        raise PlanError("render_keeper_task_spec requires a WslPodmanKeeperSpec instance")

    keepalive_cmd = _in_distro_keepalive_command(spec)
    keeper_args = [
        "-I",
        "-m", spec.keeper_module,
        "--distro", spec.distro,
        "--user", spec.wsl_user,
        "--wsl-exe", spec.wsl_exe_path,
        "--podman-socket", spec.effective_podman_socket,
        "--periphery-unit", spec.periphery_unit,
    ]
    executable = spec.pythonw_path
    arguments = keeper_args
    spawn_policy = (
        "agent_procutil.no_window_kwargs "
        "(direct GUI pythonw.exe parent preserves nonzero exit codes for Task Scheduler RestartOnFailure)"
    )

    _validate_headless_action(executable, arguments)

    if spec.trigger == "AtStartup" and spec.logon_type == "S4U":
        logon_semantics = (
            "Unattended cold-boot capable (AtStartup + S4U): starts before interactive logon "
            "without stored password; local WSL distro, rootless Podman, and local Periphery "
            "keys operate without Windows network-credential delegation."
        )
    elif spec.trigger == "AtStartup" and spec.logon_type == "Password":
        logon_semantics = (
            "Unattended cold-boot capable (AtStartup + Password): starts before interactive logon "
            "with stored service credential."
        )
    else:
        logon_semantics = (
            "Interactive-logon only (AtLogon): does NOT survive unattended cold reboot; "
            "ineligible for unattended <host>-wsl fleet workload scheduling."
        )

    result: dict[str, Any] = {
        "schema": KEEPER_SCHEMA,
        "machine": spec.machine,
        "distro": spec.distro,
        "wsl_user": spec.wsl_user,
        "wsl_uid": spec.wsl_uid,
        "task_name": spec.effective_task_name,
        "cold_boot_capable": spec.cold_boot_capable,
        "principal": {
            "user_id": spec.principal,
            "logon_type": spec.logon_type,
            "run_level": "LeastPrivilege",
            "logon_semantics": logon_semantics,
        },
        "trigger": {
            "kind": spec.trigger,
            "enabled": True,
        },
        "action": {
            "wrapper_mode": spec.wrapper_mode,
            "executable": executable,
            "arguments": arguments,
            "bare_wsl_forbidden": True,
            "daemon_service": KEEPER_DAEMON_SERVICE,
            "headless_spawn_policy": spawn_policy,
            "in_distro_keepalive": keepalive_cmd,
        },
        "settings": {
            "restart_count": spec.restart_count,
            "restart_interval": spec.restart_interval,
            "execution_time_limit": spec.execution_time_limit,
            "multiple_instances_policy": "IgnoreNew",
            "hidden": True,
            "disallow_start_if_on_batteries": False,
            "stop_if_going_on_batteries": False,
            "start_when_available": True,
        },
        "podman_socket": spec.effective_podman_socket,
        "periphery_unit": spec.periphery_unit,
    }
    result["spec_digest"] = digest(result)
    return result


def render_keeper_task_xml(spec: WslPodmanKeeperSpec) -> str:
    """Render deterministic Windows Task Scheduler 1.2 XML for ``schtasks /Create /XML``."""
    rendered = render_keeper_task_spec(spec)
    trigger_xml = (
        "    <BootTrigger><Enabled>true</Enabled></BootTrigger>"
        if spec.trigger == "AtStartup"
        else "    <LogonTrigger><Enabled>true</Enabled></LogonTrigger>"
    )
    args_str = " ".join(
        f'"{arg}"' if (" " in arg or "\t" in arg) else arg
        for arg in rendered["action"]["arguments"]
    )
    lines = [
        '<?xml version="1.0" encoding="UTF-16"?>',
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">',
        "  <RegistrationInfo>",
        f"    <Description>Headless WSL rootless Podman + Komodo Periphery keeper ({xml_escape(spec.machine)})</Description>",
        f"    <URI>{xml_escape(spec.effective_task_name)}</URI>",
        "  </RegistrationInfo>",
        "  <Triggers>",
        trigger_xml,
        "  </Triggers>",
        "  <Principals>",
        '    <Principal id="Author">',
        f"      <UserId>{xml_escape(spec.principal)}</UserId>",
        f"      <LogonType>{xml_escape(spec.logon_type)}</LogonType>",
        "      <RunLevel>LeastPrivilege</RunLevel>",
        "    </Principal>",
        "  </Principals>",
        "  <Settings>",
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>",
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>",
        "    <StartWhenAvailable>true</StartWhenAvailable>",
        "    <Hidden>true</Hidden>",
        f"    <ExecutionTimeLimit>{xml_escape(spec.execution_time_limit)}</ExecutionTimeLimit>",
        "    <RestartOnFailure>",
        f"      <Interval>{xml_escape(spec.restart_interval)}</Interval>",
        f"      <Count>{spec.restart_count}</Count>",
        "    </RestartOnFailure>",
        "  </Settings>",
        "  <Actions Context=\"Author\">",
        "    <Exec>",
        f"      <Command>{xml_escape(rendered['action']['executable'])}</Command>",
        f"      <Arguments>{xml_escape(args_str)}</Arguments>",
        "    </Exec>",
        "  </Actions>",
        "</Task>",
        "",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class WslPodmanKeeperStatus:
    """Observed live proof of a ``<host>-wsl`` cold-boot Podman keeper (no implicit defaults)."""

    machine: str
    installed: bool
    cold_boot_verified: bool
    podman_socket_ready: bool
    periphery_connected: bool
    last_verified_at: int
    trigger: str
    logon_type: str


@dataclass(frozen=True)
class WslPodmanEligibility:
    """Fail-closed eligibility verdict for scheduling workloads onto a ``<host>-wsl`` target."""

    machine: str
    eligible: bool
    reason_code: str
    blockers: tuple[str, ...]
    checked_at: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "eligible": self.eligible,
            "reason_code": self.reason_code,
            "blockers": list(self.blockers),
            "checked_at": self.checked_at,
        }


def _coerce_status(
    keeper_status: WslPodmanKeeperStatus | Mapping[str, Any] | None,
) -> tuple[WslPodmanKeeperStatus | None, str | None]:
    if keeper_status is None:
        return None, "keeper-status-missing"
    if isinstance(keeper_status, WslPodmanKeeperStatus):
        status = keeper_status
    elif isinstance(keeper_status, Mapping):
        required = (
            "machine",
            "installed",
            "cold_boot_verified",
            "podman_socket_ready",
            "periphery_connected",
            "last_verified_at",
            "trigger",
            "logon_type",
        )
        if any(field not in keeper_status for field in required):
            return None, "keeper-status-incomplete"
        status_machine = keeper_status["machine"]
        installed = keeper_status["installed"]
        cold_boot_verified = keeper_status["cold_boot_verified"]
        podman_socket_ready = keeper_status["podman_socket_ready"]
        periphery_connected = keeper_status["periphery_connected"]
        last_verified_at = keeper_status["last_verified_at"]
        trigger = keeper_status["trigger"]
        logon_type = keeper_status["logon_type"]
        if (type(status_machine) is not str
                or type(installed) is not bool
                or type(cold_boot_verified) is not bool
                or type(podman_socket_ready) is not bool
                or type(periphery_connected) is not bool
                or type(trigger) is not str
                or type(logon_type) is not str):
            return None, "keeper-status-invalid"
        if type(last_verified_at) is not int:
            return None, "verification-timestamp-invalid"
        status = WslPodmanKeeperStatus(
            machine=status_machine,
            installed=installed,
            cold_boot_verified=cold_boot_verified,
            podman_socket_ready=podman_socket_ready,
            periphery_connected=periphery_connected,
            last_verified_at=last_verified_at,
            trigger=trigger,
            logon_type=logon_type,
        )
    else:
        return None, "keeper-status-invalid"

    if (type(status.machine) is not str
            or type(status.installed) is not bool
            or type(status.cold_boot_verified) is not bool
            or type(status.podman_socket_ready) is not bool
            or type(status.periphery_connected) is not bool
            or type(status.trigger) is not str
            or type(status.logon_type) is not str):
        return None, "keeper-status-invalid"
    if type(status.last_verified_at) is not int:
        return None, "verification-timestamp-invalid"
    return status, None


def check_mdb_wsl_eligibility(
    machine: str,
    keeper_status: WslPodmanKeeperStatus | Mapping[str, Any] | None,
    *,
    now: int | None = None,
    max_age_seconds: int = DEFAULT_MAX_VERIFICATION_AGE_SECONDS,
) -> WslPodmanEligibility:
    """Return ``eligible=True`` only when every cold-boot keeper proof is explicit and fresh."""
    identifier(machine, "WSL target machine")
    integer(max_age_seconds, "max_age_seconds", minimum=1, maximum=86400)
    checked_at = int(time.time()) if now is None else now
    integer(checked_at, "checked_at", minimum=1)

    status, parse_error = _coerce_status(keeper_status)
    if parse_error is not None or status is None:
        code = parse_error or "keeper-status-invalid"
        return WslPodmanEligibility(
            machine=machine,
            eligible=False,
            reason_code=code,
            blockers=(code,),
            checked_at=checked_at,
        )

    blockers: list[str] = []
    if status.machine != machine:
        blockers.append("keeper-machine-mismatch")
    if not status.installed:
        blockers.append("keeper-not-installed")
    if status.trigger != "AtStartup" or status.logon_type != "S4U":
        blockers.append("keeper-not-cold-boot-trigger")
    if not status.cold_boot_verified:
        blockers.append("cold-boot-unverified")
    if not status.podman_socket_ready:
        blockers.append("podman-socket-not-ready")
    if not status.periphery_connected:
        blockers.append("periphery-not-connected")

    if status.last_verified_at <= 0:
        blockers.append("verification-timestamp-missing")
    elif status.last_verified_at > checked_at + 60:
        blockers.append("verification-timestamp-in-future")
    elif checked_at - status.last_verified_at > max_age_seconds:
        blockers.append("verification-stale")

    if blockers:
        return WslPodmanEligibility(
            machine=machine,
            eligible=False,
            reason_code=blockers[0],
            blockers=tuple(blockers),
            checked_at=checked_at,
        )

    return WslPodmanEligibility(
        machine=machine,
        eligible=True,
        reason_code="eligible",
        blockers=(),
        checked_at=checked_at,
    )


def _validate_keeper_cli_args(
    *,
    distro: str,
    user: str,
    wsl_exe: str,
    podman_socket: str,
    periphery_unit: str,
) -> list[str]:
    if not _DISTRO_NAME.fullmatch(distro):
        raise PlanError("WSL keeper distro name is invalid")
    if not _POSIX_USER.fullmatch(user) or user == "root":
        raise PlanError("WSL keeper user must be a valid non-root POSIX user")
    _validate_windows_path(wsl_exe, "wsl_exe")
    if ntpath.basename(wsl_exe).lower() != "wsl.exe":
        raise PlanError("wsl_exe must reference wsl.exe")
    verify_rootless_podman_socket(podman_socket)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,62}\.service\Z", periphery_unit):
        raise PlanError("WSL keeper periphery_unit must be a valid systemd .service unit name")
    keepalive_cmd = (
        f"systemctl --user start podman.socket {periphery_unit} "
        "&& exec sleep infinity"
    )
    return [wsl_exe, "-d", distro, "--user", user, "--", "sh", "-ec", keepalive_cmd]


_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESHOWWINDOW = 0x00000001
_SW_HIDE = 0
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102


class _KeepaliveProcess(Protocol):
    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


@lru_cache(maxsize=1)
def _win32_kernel32() -> Any:
    if sys.platform != "win32":
        raise NotImplementedError("Windows Job Object child spawn is only supported on Windows")
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures: dict[str, tuple[list[Any], Any]] = {
        "CreateJobObjectW": ([wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": (
            [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD], wintypes.BOOL,
        ),
        "InitializeProcThreadAttributeList": (
            [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)],
            wintypes.BOOL,
        ),
        "UpdateProcThreadAttribute": (
            [
                wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.LPVOID,
                ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID,
            ],
            wintypes.BOOL,
        ),
        "DeleteProcThreadAttributeList": ([wintypes.LPVOID], None),
        "CreateProcessW": (
            [
                wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
                wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
                wintypes.LPVOID, wintypes.LPVOID,
            ],
            wintypes.BOOL,
        ),
        "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        "GetExitCodeProcess": (
            [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL,
        ),
        "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
    }
    for name, (argtypes, restype) in signatures.items():
        fn = getattr(kernel32, name)
        fn.argtypes = argtypes
        fn.restype = restype
    return kernel32


class _KillOnCloseJob:
    """Keeper-owned Windows Job Object that terminates assigned children on handle close."""

    def __init__(self, handle: int) -> None:
        self._handle: int | None = handle

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        if sys.platform == "win32":
            from ctypes import wintypes

            _win32_kernel32().CloseHandle(wintypes.HANDLE(handle))


class _WindowsChildProcess:
    """Minimal Popen-like process handle wrapper for an atomic Job-bound CreateProcessW child."""

    def __init__(self, args: list[str], handle: int, pid: int) -> None:
        self.args = list(args)
        self.pid = pid
        self.returncode: int | None = None
        self._handle: int | None = handle

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if self._handle is None:
            raise OSError("Windows keeper child process handle is closed")
        if sys.platform != "win32":
            raise NotImplementedError("Windows child wait is only supported on Windows")
        import ctypes
        from ctypes import wintypes

        kernel32 = _win32_kernel32()
        if timeout is None:
            while True:
                status = int(kernel32.WaitForSingleObject(wintypes.HANDLE(self._handle), 250))
                if status != _WAIT_TIMEOUT:
                    break
        else:
            milliseconds = 0 if timeout <= 0 else min(0xFFFFFFFE, max(1, int(timeout * 1000)))
            status = int(kernel32.WaitForSingleObject(wintypes.HANDLE(self._handle), milliseconds))
            if status == _WAIT_TIMEOUT:
                raise subprocess.TimeoutExpired(self.args, timeout)
        if status != _WAIT_OBJECT_0:
            raise ctypes.WinError(ctypes.get_last_error())
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(wintypes.HANDLE(self._handle), ctypes.byref(exit_code)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.returncode = int(exit_code.value)
        return self.returncode

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        try:
            return self.wait(timeout=0)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self) -> None:
        if self.poll() is not None or self._handle is None:
            return
        if sys.platform != "win32":
            return
        import ctypes
        from ctypes import wintypes

        kernel32 = _win32_kernel32()
        if not kernel32.TerminateProcess(wintypes.HANDLE(self._handle), 1):
            err = ctypes.get_last_error()
            if self.poll() is None:
                raise ctypes.WinError(err)

    def kill(self) -> None:
        self.terminate()

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        if sys.platform == "win32":
            from ctypes import wintypes

            _win32_kernel32().CloseHandle(wintypes.HANDLE(handle))


def _spawn_windows_job_child(
    cmd: list[str],
    spawn_kwargs: dict[str, Any],
) -> tuple[_WindowsChildProcess, _KillOnCloseJob]:
    """Spawn a Windows child atomically inside a keeper-owned KILL_ON_JOB_CLOSE Job Object."""
    if sys.platform != "win32":
        raise NotImplementedError("Windows Job Object child spawn is only supported on Windows")
    import ctypes
    from ctypes import wintypes

    from agent_procutil import no_window_flags

    class _BasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _ExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInfo), ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _StartupInfoW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
            *[(n, wintypes.DWORD) for n in (
                "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars",
                "dwFillAttribute", "dwFlags",
            )],
            ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
            ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _StartupInfoExW(ctypes.Structure):
        _fields_ = [("StartupInfo", _StartupInfoW), ("lpAttributeList", wintypes.LPVOID)]

    class _ProcessInformation(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
        ]

    kernel32 = _win32_kernel32()
    job_handle = kernel32.CreateJobObjectW(None, None)
    if not job_handle:
        raise ctypes.WinError(ctypes.get_last_error())

    proc_info = _ProcessInformation()
    proc_handle_transferred = False
    try:
        limit_info = _ExtendedLimitInfo()
        limit_info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            wintypes.HANDLE(job_handle), _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limit_info), ctypes.sizeof(limit_info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        attr_size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        if not attr_size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            raise ctypes.WinError(ctypes.get_last_error())

        jobs = (ctypes.c_void_p * 1)(int(job_handle))
        try:
            if not kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, _PROC_THREAD_ATTRIBUTE_JOB_LIST,
                ctypes.byref(jobs), ctypes.sizeof(jobs), None, None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            startup_info = _StartupInfoExW()
            startup_info.StartupInfo.cb = ctypes.sizeof(_StartupInfoExW)
            startup_info.StartupInfo.dwFlags = _STARTF_USESHOWWINDOW
            startup_info.StartupInfo.wShowWindow = _SW_HIDE
            startup_info.lpAttributeList = ctypes.cast(attr_buf, wintypes.LPVOID)

            cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
            creation_flags = (
                int(spawn_kwargs.get("creationflags", 0))
                | no_window_flags()
                | _EXTENDED_STARTUPINFO_PRESENT
            )
            if not kernel32.CreateProcessW(
                None, cmd_buf, None, None, False, creation_flags, None, None,
                ctypes.byref(startup_info), ctypes.byref(proc_info),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.DeleteProcThreadAttributeList(attr_buf)

        if proc_info.hThread:
            kernel32.CloseHandle(proc_info.hThread)
            proc_info.hThread = None

        proc = _WindowsChildProcess(cmd, int(proc_info.hProcess), int(proc_info.dwProcessId))
        proc_handle_transferred = True
        return proc, _KillOnCloseJob(int(job_handle))
    except BaseException:
        if proc_info.hThread:
            kernel32.CloseHandle(proc_info.hThread)
        if proc_info.hProcess and not proc_handle_transferred:
            kernel32.CloseHandle(proc_info.hProcess)
        kernel32.CloseHandle(wintypes.HANDLE(job_handle))
        raise


def _terminate_child(proc: _KeepaliveProcess) -> None:
    """Ensure the spawned wsl.exe keepalive child is stopped before releasing keeper admission."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            return
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _run_child_keepalive(cmd: list[str], spawn_kwargs: dict[str, Any]) -> int:
    proc: _KeepaliveProcess
    job: _KillOnCloseJob | None = None
    if sys.platform == "win32":
        proc, job = _spawn_windows_job_child(cmd, spawn_kwargs)
    else:
        proc = subprocess.Popen(cmd, **spawn_kwargs)
    previous_sigterm: Any = None
    installed_sigterm = False
    try:
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
            def _handle_sigterm(_signum: int, _frame: Any) -> None:
                _terminate_child(proc)
                raise SystemExit(0)

            previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True
        return int(proc.wait())
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)
        _terminate_child(proc)
        close_proc = getattr(proc, "close", None)
        if callable(close_proc):
            close_proc()
        if job is not None:
            job.close()


def _admit_and_run_keeper(
    cmd: list[str],
    spawn_kwargs: dict[str, Any],
    *,
    runner: Callable[[list[str], dict[str, Any]], int] | None = None,
    runtime_root: str | os.PathLike[str] | None = None,
    registry_root: str | os.PathLike[str] | None = None,
) -> int:
    """Shared daemon-instance admission entrypoint for the resident WSL Podman keeper."""
    with admit_daemon_instance(
        "fleet-manager-wsl-podman-keeper",
        source=__file__,
        purpose="production",
        runtime_root=runtime_root,
        registry_root=registry_root,
    ):
        if runner is not None:
            return int(runner(cmd, spawn_kwargs))
        return _run_child_keepalive(cmd, spawn_kwargs)


def run_keeper(
    *,
    distro: str,
    user: str,
    wsl_exe: str,
    podman_socket: str,
    periphery_unit: str,
    dry_run: bool = False,
    runner: Callable[[list[str], dict[str, Any]], int] | None = None,
    runtime_root: str | os.PathLike[str] | None = None,
    registry_root: str | os.PathLike[str] | None = None,
) -> int:
    """Admit a daemon instance, then run WSL keepalive headlessly for the keeper's lifetime."""
    cmd = _validate_keeper_cli_args(
        distro=distro,
        user=user,
        wsl_exe=wsl_exe,
        podman_socket=podman_socket,
        periphery_unit=periphery_unit,
    )
    spawn_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        from agent_procutil import no_window_kwargs

        spawn_kwargs.update(no_window_kwargs())
    if dry_run:
        print(json.dumps({
            "schema": KEEPER_SCHEMA,
            "service": KEEPER_DAEMON_SERVICE,
            "argv": cmd,
            "headless": True,
        }, sort_keys=True))
        return 0
    return _admit_and_run_keeper(
        cmd,
        spawn_kwargs,
        runner=runner,
        runtime_root=runtime_root,
        registry_root=registry_root,
    )


def main(
    argv: list[str] | None = None,
    *,
    runner: Callable[[list[str], dict[str, Any]], int] | None = None,
    runtime_root: str | os.PathLike[str] | None = None,
    registry_root: str | os.PathLike[str] | None = None,
) -> int:
    """Runnable ``pythonw.exe -I -m fleet_manager.wsl_podman_keeper`` entrypoint."""
    parser = argparse.ArgumentParser(
        prog="fleet_manager.wsl_podman_keeper",
        description="Headless WSL2 rootless Podman + Komodo Periphery keeper.",
    )
    parser.add_argument("--distro", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--wsl-exe", default=r"C:\Windows\System32\wsl.exe")
    parser.add_argument("--podman-socket", required=True)
    parser.add_argument("--periphery-unit", default="komodo-periphery.service")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    return run_keeper(
        distro=args.distro,
        user=args.user,
        wsl_exe=args.wsl_exe,
        podman_socket=args.podman_socket,
        periphery_unit=args.periphery_unit,
        dry_run=args.dry_run,
        runner=runner,
        runtime_root=runtime_root,
        registry_root=registry_root,
    )


__all__ = [
    "DEFAULT_KEEPER_MODULE",
    "DEFAULT_MAX_VERIFICATION_AGE_SECONDS",
    "KEEPER_DAEMON_SERVICE",
    "KEEPER_SCHEMA",
    "WslPodmanEligibility",
    "WslPodmanKeeperSpec",
    "WslPodmanKeeperStatus",
    "check_mdb_wsl_eligibility",
    "main",
    "render_keeper_task_spec",
    "render_keeper_task_xml",
    "run_keeper",
]


if __name__ == "__main__":
    raise SystemExit(main())
