"""Hibernation-resilient, child-scoped Gateway SSH member supervisor helpers.

Design invariants:
- Single multiplexed outbound Gateway SSH connection (``ControlMaster=auto``,
  ``ControlPersist``, ``ExitOnForwardFailure=yes``, ``ServerAliveInterval=30``).
- Child-scoped process ownership: restarts ONLY the exact child PID spawned by
  this supervisor instance (never kills unrelated ``ssh`` / ``ssh.exe`` processes).
- Bounded retry with backoff on transient launch or transport errors.
- Windows autostart specification includes interactive logon, 15-minute health
  check, and **Event ID 1** (``Microsoft-Windows-Power-Troubleshooter``) wake
  from sleep/hibernation trigger, launched via ``conhost.exe --headless``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .protocol import Refused, machine

WINDOWS_WAKE_LOG = "System"
WINDOWS_WAKE_PROVIDER = "Microsoft-Windows-Power-Troubleshooter"
WINDOWS_WAKE_EVENT_ID = 1


class ManagedChild(Protocol):
    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


@dataclass(frozen=True)
class ReverseConnectorSpec:
    gateway_alias: str
    reverse_port: int
    local_sshd_port: int
    identity_file: Path
    control_path: Path | None = None
    server_alive_interval: int = 30
    server_alive_count_max: int = 3


def build_reverse_connector_argv(
    spec: ReverseConnectorSpec,
    *,
    ssh_binary: str = "ssh",
) -> list[str]:
    """Build a single muxed ``ssh -N -T`` reverse-forward command for the member."""
    machine(spec.gateway_alias)
    if not 1024 <= spec.reverse_port <= 65535:
        raise Refused("invalid-reverse-port")
    if not 1 <= spec.local_sshd_port <= 65535:
        raise Refused("invalid-local-sshd-port")
    argv = [
        ssh_binary,
        "-N",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"ServerAliveInterval={spec.server_alive_interval}",
        "-o",
        f"ServerAliveCountMax={spec.server_alive_count_max}",
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        str(spec.identity_file.expanduser()),
        "-R",
        f"127.0.0.1:{spec.reverse_port}:127.0.0.1:{spec.local_sshd_port}",
    ]
    if spec.control_path is not None:
        argv.extend([
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=10m",
            "-o",
            f"ControlPath={spec.control_path.expanduser()}",
        ])
    argv.append(spec.gateway_alias)
    return argv


class ChildScopedRelaySupervisor:
    """Supervises one owned reverse-relay child PID with bounded retries.

    Never enumerates or terminates host-wide SSH processes; only the exact
    :class:`ManagedChild` created by ``spawner`` is stopped on restart.
    """

    def __init__(
        self,
        argv: list[str],
        *,
        spawner: Callable[[list[str]], ManagedChild],
        sleeper: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
        base_backoff: float = 1.0,
    ) -> None:
        if not argv:
            raise Refused("empty-supervisor-argv")
        if max_retries < 1:
            raise Refused("max-retries-must-be-positive")
        self._argv = list(argv)
        self._spawner = spawner
        self._sleeper = sleeper
        self._max_retries = max_retries
        self._base_backoff = base_backoff
        self._child: ManagedChild | None = None
        self.owned_pids: list[int] = []

    @property
    def active_pid(self) -> int | None:
        if self._child is None or self._child.poll() is not None:
            return None
        return self._child.pid

    def healthy(self) -> bool:
        return self.active_pid is not None

    def ensure_running(self) -> dict[str, Any]:
        if self.healthy():
            return {"ok": True, "action": "kept", "pid": self.active_pid, "attempts": 0}
        last_error = ""
        for attempt in range(1, self._max_retries + 1):
            try:
                child = self._spawner(list(self._argv))
                self._child = child
                self.owned_pids.append(child.pid)
                if child.poll() is None:
                    return {
                        "ok": True,
                        "action": "started",
                        "pid": child.pid,
                        "attempts": attempt,
                    }
                last_error = f"relay child exited immediately with code {child.poll()}"
            except OSError as exc:
                last_error = str(exc)
            if attempt < self._max_retries:
                self._sleeper(self._base_backoff * attempt)
        return {
            "ok": False,
            "action": "failed",
            "pid": None,
            "attempts": self._max_retries,
            "detail": last_error or "relay failed to start",
        }

    def restart_owned_child(self) -> dict[str, Any]:
        """Stop ONLY the currently owned child (if any) and launch a fresh relay."""
        stopped_pid: int | None = None
        if self._child is not None:
            stopped_pid = self._child.pid
            if self._child.poll() is None:
                self._child.terminate()
                self._child.wait(timeout=5.0)
            self._child = None
        started = self.ensure_running()
        started["stopped_pid"] = stopped_pid
        return started


def render_windows_wake_autostart_plan(
    *,
    task_name: str,
    executable: str,
    arguments: list[str],
    working_directory: Path,
    periodic_minutes: int = 15,
) -> dict[str, Any]:
    """Declarative Windows Scheduled Task plan with logon, periodic, and wake triggers."""
    if not task_name or any(c in task_name for c in "\r\n\x00"):
        raise Refused("invalid-task-name")
    if periodic_minutes < 1 or periodic_minutes > 1440:
        raise Refused("invalid-periodic-minutes")
    return {
        "schema": "fleet-manager.windows-wake-autostart",
        "version": 1,
        "task_name": task_name,
        "execute": "conhost.exe",
        "headless": True,
        "wrapped_executable": executable,
        "wrapped_arguments": list(arguments),
        "working_directory": str(working_directory.expanduser()),
        "triggers": [
            {"kind": "logon", "scope": "current-user"},
            {"kind": "periodic", "interval_minutes": periodic_minutes},
            {
                "kind": "event",
                "log": WINDOWS_WAKE_LOG,
                "provider": WINDOWS_WAKE_PROVIDER,
                "event_id": WINDOWS_WAKE_EVENT_ID,
            },
        ],
    }


__all__ = [
    "WINDOWS_WAKE_EVENT_ID",
    "WINDOWS_WAKE_LOG",
    "WINDOWS_WAKE_PROVIDER",
    "ChildScopedRelaySupervisor",
    "ManagedChild",
    "ReverseConnectorSpec",
    "build_reverse_connector_argv",
    "render_windows_wake_autostart_plan",
]
