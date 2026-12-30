"""Read-only evidence for a selected Linux user service invocation."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NoReturn

from .diagnostics import process_start_time
from .private_protocol import PeerIdentity


class NativePreparationError(RuntimeError):
    """The native owner cannot establish passive preparation."""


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


def read_native_unit(name: str, timeout: float) -> NativeUnit:
    """Read the selected user-manager definition and invocation without mutation."""
    if not re.fullmatch(r"agent-(bridge|dispatch)(?:-[a-f0-9]{12})?\.service", name):
        raise NativePreparationError("unsupported selected service name")
    fields = (
        "Id", "Type", "Restart", "RestartForceExitStatus", "LoadState", "UnitFileState",
        "NeedDaemonReload", "ActiveState",
        "SubState", "MainPID", "ControlGroup", "InvocationID", "FragmentPath", "WorkingDirectory",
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
        return NativeUnit(
            name, values["ActiveState"], values["SubState"], int(values["MainPID"]),
            values["ControlGroup"], values["InvocationID"], Path(values["FragmentPath"]),
            Path(values["WorkingDirectory"]),
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise NativePreparationError("selected native service definition is unavailable") from None


def refuse_entry(root: Path, name: str) -> NoReturn:
    """Distinguish a refusal from success without restarting the rejected standby."""
    invocation = os.environ.get("INVOCATION_ID")
    selected_self = False
    if sys.platform == "linux" and invocation:
        try:
            unit = read_native_unit(name, 2)
            selected_self = (
                unit.working_directory == root and unit.invocation == invocation
                and unit.peer().pid == os.getpid()
            )
        except (OSError, ValueError, RuntimeError):
            pass
        if selected_self:
            # systemd's Restart=on-failure treats SIGTERM as clean for this
            # service type, while ExecMainStatus still distinguishes refusal.
            # Signal only this pre-application process, never either route owner.
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
            signal.raise_signal(signal.SIGTERM)
    raise SystemExit(78)
