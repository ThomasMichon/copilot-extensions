"""Read-only evidence for a selected Linux user service invocation."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath

from .diagnostics import process_start_time
from .private_protocol import PeerIdentity

REFUSED_EXIT = 78


class PreparationReason(Enum):
    UNCONFIRMED = "unconfirmed-evidence"
    REQUEST_DEADLINE = "request-deadline-unavailable"
    NATIVE_INVOCATION = "native-invocation-mismatch"
    NATIVE_MANAGER = "native-manager-evidence-unavailable"
    NATIVE_STARTUP_UNPINNED = "native-startup-not-generation-pinned"
    INCUMBENT = "incumbent-ownership-changed"
    CUTOVER_OWNER = "cutover-owner-changed"
    MAINTENANCE = "maintenance-inhibited"


class NativePreparationError(RuntimeError):
    """The native owner cannot establish passive preparation."""

    def __init__(
        self, message: str, *, state: str = "preparation-unconfirmed",
        next_action: str = "inspect-selected-unit-and-retained-request",
        reason: PreparationReason = PreparationReason.UNCONFIRMED,
    ) -> None:
        super().__init__(message)
        self.state = state
        self.next_action = next_action
        self.reason = reason

    def report(self) -> dict[str, object]:
        return {
            "schema": "zdd.native-passive-result", "version": 1,
            "state": self.state, "reason": self.reason.value,
            "next_action": self.next_action, "ready": False,
        }


def linux_uid() -> int:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    return os.getuid()


@dataclass(frozen=True)
class NativeUnit:
    name: str
    active_state: str
    sub_state: str
    main_pid: int
    cgroup: str
    invocation: str
    fragment: Path
    working_directory: Path
    job: int = 0
    restarts: int = 0
    result: str = ""
    exec_main_pid: int = 0
    exec_code: int = 0
    exec_status: int = 0
    entrypoint: tuple[str, ...] | None = field(default=None, repr=False)

    def peer(self) -> PeerIdentity:
        group = PurePosixPath(self.cgroup)
        if (
            self.active_state != "active" or self.sub_state != "running" or self.main_pid <= 0
            or not group.is_absolute() or group.name != self.name or str(group) != self.cgroup
            or ".." in group.parts or not re.fullmatch(r"[a-f0-9]{32}", self.invocation)
            or self.invocation == "0" * 32
        ):
            raise NativePreparationError("selected native invocation is not running")
        proc = Path("/proc") / str(self.main_pid)
        birth = process_start_time(self.main_pid)
        if birth is None or proc.stat().st_uid != linux_uid():
            raise NativePreparationError("selected native process identity is unavailable")
        groups = set()
        for line in (proc / "cgroup").read_text(encoding="ascii").splitlines():
            hierarchy, controllers, group_name = line.split(":", 2)
            if (hierarchy == "0" and not controllers) or "name=systemd" in controllers.split(","):
                groups.add(group_name)
        if groups != {self.cgroup} or process_start_time(self.main_pid) != birth:
            raise NativePreparationError("selected native process is outside its reported cgroup")
        return PeerIdentity(self.main_pid, birth, str(linux_uid()))

    def _same_successful_main_exit(self, started: NativeUnit) -> bool:
        return (
            self.name == started.name and self.fragment == started.fragment and self.entrypoint == started.entrypoint
            and self.working_directory == started.working_directory
            and self.main_pid == 0 and self.job == 0 and self.restarts == started.restarts
            and self.exec_main_pid == started.main_pid and self.exec_code == 1
            and self.exec_status == 0 and self.result == "success"
        )

    def clean_exit_of(self, started: NativeUnit) -> bool:
        return (
            self.active_state == "inactive" and self.sub_state == "dead"
            and self.invocation in ("", "0" * 32, started.invocation)
            and self._same_successful_main_exit(started)
        )

    def clean_stop_post_of(self, started: NativeUnit) -> bool:
        return (
            self.active_state == "deactivating" and self.sub_state == "stop-post"
            and self.invocation == started.invocation and self._same_successful_main_exit(started)
        )


def _entrypoint(value: str) -> tuple[str, ...] | None:
    # Timing and PID fields in the manager's command record change on every invocation.
    command = re.fullmatch(
        r"\{\s*path=([^;{}\\\r\n]+?)\s*;\s*argv\[\]=([^;{}\\\r\n]+?)\s*;"
        r"\s*ignore_errors=no\s*;[^{}\r\n]*\}",
        value,
    )
    if command is None:
        return None
    argv = tuple(shlex.split(command[2]))
    return argv if argv and argv[0] == command[1] else None


def read_native_unit(name: str, timeout: float) -> NativeUnit:
    """Read the selected user-manager definition and invocation without mutation."""
    if not re.fullmatch(r"agent-(bridge|dispatch)(?:-[a-f0-9]{12})?\.service", name):
        raise NativePreparationError("unsupported selected service name")
    fields = (
        "Id", "Type", "Restart", "RestartForceExitStatus",
        "LoadState", "UnitFileState",
        "NeedDaemonReload", "ActiveState",
        "SubState", "MainPID", "ControlGroup", "InvocationID", "FragmentPath", "WorkingDirectory",
        "Job", "NRestarts", "Result", "ExecMainPID", "ExecMainCode", "ExecMainStatus", "ExecStart",
    )
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "--all", f"--property={','.join(fields)}", name],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=min(timeout, 3), check=False,
        )
        if result.returncode or len(result.stdout) > 8192:
            raise ValueError
        rows = [line.partition("=") for line in result.stdout.decode("utf-8").splitlines()]
        values = {key: value for key, separator, value in rows if separator}
        if (
            len(rows) != len(fields) or set(values) != set(fields) or values["Id"] != name
            or values["Type"] != "simple" or values["Restart"] != "on-failure"
            or values["RestartForceExitStatus"] != ""
            or values["LoadState"] != "loaded" or values["UnitFileState"] != "enabled"
            or values["NeedDaemonReload"] != "no"
            or not Path(values["FragmentPath"]).is_absolute()
            or not Path(values["WorkingDirectory"]).is_absolute()
        ):
            raise ValueError
        for field in ("MainPID", "Job", "NRestarts", "ExecMainPID", "ExecMainCode", "ExecMainStatus"):
            value = (values[field] or "0") if field == "Job" else values[field]
            if not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) > 2**32 - 1:
                raise ValueError
        return NativeUnit(
            name, values["ActiveState"], values["SubState"], int(values["MainPID"]),
            values["ControlGroup"], values["InvocationID"], Path(values["FragmentPath"]),
            Path(values["WorkingDirectory"]),
            int(values["Job"] or "0"), int(values["NRestarts"]), values["Result"],
            int(values["ExecMainPID"]), int(values["ExecMainCode"]), int(values["ExecMainStatus"]),
            _entrypoint(values["ExecStart"]),
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise NativePreparationError(
            "selected native service definition is unavailable", reason=PreparationReason.NATIVE_MANAGER,
        ) from None
