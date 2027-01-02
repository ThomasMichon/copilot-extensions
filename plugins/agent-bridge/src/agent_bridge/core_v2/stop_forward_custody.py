"""Verify retirement of the exact Linux SSH control-forward scope after restart."""

from __future__ import annotations

import math
import os
import plistlib
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING
from uuid import UUID

import psutil

from agent_procutil._interactive_groups import SessionCensus

from .local_driver_transport import _probe_proc_start_ticks, _ProcTicksState, _read_local_boot_id
from .transports import HostRegistration, TransportUnavailableError, TunnelHandle, UnixForwardTunnel

if TYPE_CHECKING:
    from .driver_transport import DriverRemoteVenueTransport

_PORTABLE_MACHINE_LOCK = threading.Lock()
_portable_machine: str | None = None
_portable_retry_at = 0.0


def original_venue_is_pinned(transport: object) -> bool:
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    return (
        type(transport) is MeshSshTransport
        and transport.requires_forward_identity and transport._generated_identity is not None
    )


def require_original_ssh_venue(transport: object) -> None:
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    if isinstance(transport, MeshSshTransport) and not original_venue_is_pinned(transport):
        raise TransportUnavailableError("session-end-original-venue-unverified")


async def known_stop_absence(owner: DriverRemoteVenueTransport, reg: HostRegistration) -> bool | None:
    """Return no verdict while a stop may still be needed; reuse any pinned census."""
    if not reg.pidns or not await owner.confirm_end_absence(reg.session_id, reg):
        return None
    return original_venue_is_pinned(owner._transport) or not await owner.list_registrations_for_end(reg.session_id)


def _namespace() -> str | None:
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def capture_stop_preparer() -> dict[str, object] | None:
    pid = os.getpid()
    boot, namespace = _read_local_boot_id(), _namespace()
    state, ticks = _probe_proc_start_ticks(pid)
    if pid <= 0 or boot is None or namespace is None or state is not _ProcTicksState.PRESENT or not ticks:
        return None
    return {"pid": pid, "ticks": ticks, "boot": boot, "pidns": namespace}


def stop_preparer_absent(evidence: object) -> bool:
    if (
        not isinstance(evidence, dict) or set(evidence) != {"pid", "ticks", "boot", "pidns"}
        or type(evidence["pid"]) is not int or evidence["pid"] <= 0
        or type(evidence["ticks"]) is not int or evidence["ticks"] <= 0
        or type(evidence["boot"]) is not str or type(evidence["pidns"]) is not str
    ):
        return False
    if stop_preparer_boot_changed(evidence):
        return True
    boot = _read_local_boot_id()
    if boot is None or boot != evidence["boot"]:
        return False
    if _namespace() != evidence["pidns"]:
        return False
    state, ticks = _probe_proc_start_ticks(evidence["pid"])
    return state is _ProcTicksState.ABSENT or (
        state is _ProcTicksState.PRESENT and ticks is not None and ticks != evidence["ticks"]
    )


def stop_preparer_boot_changed(evidence: object) -> bool:
    boot = _read_local_boot_id()
    if boot is None or not isinstance(evidence, dict) or type(evidence.get("boot")) is not str:
        return False
    try:
        return UUID(boot) != UUID(evidence["boot"])
    except ValueError:
        return False


def _read_portable_machine_id() -> str:
    raw: object = None
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            raw, _ = winreg.QueryValueEx(key, "MachineGuid")
    elif sys.platform == "darwin":
        result = subprocess.run(
            ["/usr/sbin/ioreg", "-a", "-d", "1", "-r", "-c", "IOPlatformExpertDevice"],
            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=1.0,
        )
        entries = plistlib.loads(result.stdout)
        raw = entries[0].get("IOPlatformUUID") if (
            isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict)
        ) else None
    else:
        raise ValueError("No native reattach process domain")
    if not isinstance(raw, str) or not (value := UUID(raw)).int:
        raise ValueError("Missing native reattach process domain")
    return str(value)


def _portable_machine_id() -> str:
    global _portable_machine, _portable_retry_at
    with _PORTABLE_MACHINE_LOCK:
        if _portable_machine is None:
            now = time.monotonic()
            if now < _portable_retry_at:
                raise ValueError("Native reattach process domain unavailable")
            _portable_retry_at = now + 2.0
            _portable_machine = _read_portable_machine_id()
        return _portable_machine


def capture_reattach_owner(venue_id: str) -> dict[str, object] | None:
    if sys.platform == "linux":
        return capture_stop_preparer()
    if not venue_id.startswith(("ssh:", "container:")):
        return None
    pid = os.getpid()
    try:
        machine = _portable_machine_id()
        started = psutil.Process(pid).create_time()
    except (OSError, psutil.Error, ValueError, subprocess.SubprocessError):
        return None
    if pid <= 1 or not math.isfinite(started) or started <= 0:
        return None
    return {"platform": sys.platform, "machine": machine, "pid": pid, "started": started}


def reattach_owner_absent(evidence: object) -> bool:
    if sys.platform == "linux":
        return stop_preparer_absent(evidence)
    if (
        not isinstance(evidence, dict) or set(evidence) != {"platform", "machine", "pid", "started"}
        or evidence["platform"] != sys.platform or type(evidence["machine"]) is not str
        or type(evidence["pid"]) is not int or evidence["pid"] <= 1
        or type(evidence["started"]) is not float or not math.isfinite(evidence["started"])
        or evidence["started"] <= 0
    ):
        return False
    try:
        if evidence["machine"] != _portable_machine_id():
            return False
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    try:
        proc = psutil.Process(evidence["pid"])
        return proc.create_time() != evidence["started"]
    except psutil.ZombieProcess:
        return False
    except psutil.NoSuchProcess:
        return True
    except (OSError, psutil.Error):
        return False


def capture_stop_forward(tunnel: TunnelHandle) -> dict[str, object]:
    if not isinstance(tunnel, UnixForwardTunnel):
        raise TransportUnavailableError("stop-forward-custody-unavailable")
    ids = tunnel.forward.owned_process_ids()
    if ids is None:
        raise TransportUnavailableError("stop-forward-custody-unavailable")
    return capture_stop_forward_births(*ids, directory=tunnel.forward.socket_directory_witness())


def capture_stop_forward_births(guardian: int, native: int, *, directory: dict[str, object]) -> dict[str, object]:
    boot, namespace = _read_local_boot_id(), _namespace()
    getsid = getattr(os, "getsid", None)
    if boot is None or namespace is None or getsid is None:
        raise TransportUnavailableError("stop-forward-custody-unavailable")
    session = guardian
    processes = []
    for pid in (guardian, native):
        state, ticks = _probe_proc_start_ticks(pid)
        if state is not _ProcTicksState.PRESENT or ticks is None:
            raise TransportUnavailableError("stop-forward-identity-unavailable")
        try:
            if getsid(pid) != session:
                raise TransportUnavailableError("stop-forward-session-mismatch")
        except OSError as exc:
            raise TransportUnavailableError("stop-forward-session-unavailable") from exc
        processes.append([pid, ticks])
    return {"boot": boot, "pidns": namespace, "session": session, "processes": processes, "directory": directory}


def stop_forward_absent(witness: object) -> bool:
    from ssh_manager.local_endpoint import settle_private_socket_directory

    fields = {"boot", "pidns", "session", "processes"}
    if not isinstance(witness, dict) or set(witness) not in (fields, fields | {"directory"}):
        return False
    boot, namespace, processes = witness["boot"], witness["pidns"], witness["processes"]
    current_boot = _read_local_boot_id()
    if not isinstance(boot, str) or not isinstance(namespace, str) or current_boot is None:
        return False
    if not isinstance(processes, list) or len(processes) != 2 or not all(
        isinstance(item, list) and len(item) == 2 and type(item[0]) is int and item[0] > 1
        and type(item[1]) is int and item[1] > 0 for item in processes
    ):
        return False
    session = witness["session"]
    if type(session) is not int or session != processes[0][0]:
        return False

    def directory_settled() -> bool:
        return "directory" not in witness or settle_private_socket_directory(witness["directory"])

    try:
        if UUID(current_boot) != UUID(boot):
            return directory_settled()
    except ValueError:
        return False
    if _namespace() != namespace:
        return False
    for pid, original in processes:
        state, current = _probe_proc_start_ticks(pid)
        if state is _ProcTicksState.UNREADABLE or (
            state is _ProcTicksState.PRESENT and current == original
        ):
            return False
    try:
        census = SessionCensus(session)
        return not census.groups() and not census.groups() and directory_settled()
    except (OSError, RuntimeError, ValueError):
        return False
