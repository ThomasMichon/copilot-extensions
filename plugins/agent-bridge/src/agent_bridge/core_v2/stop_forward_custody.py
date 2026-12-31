"""Verify retirement of the exact Linux SSH control-forward scope after restart."""

from __future__ import annotations

import math
import os
import socket
import sys
from uuid import UUID

import psutil

from agent_procutil._interactive_groups import SessionCensus

from .local_driver_transport import _probe_proc_start_ticks, _ProcTicksState, _read_local_boot_id
from .transports import TransportUnavailableError, TunnelHandle, UnixForwardTunnel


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


def capture_reattach_owner(venue_id: str) -> dict[str, object] | None:
    if sys.platform == "linux":
        return capture_stop_preparer()
    if not venue_id.startswith(("ssh:", "container:")):
        return None
    pid, host = os.getpid(), socket.gethostname()
    try:
        started = psutil.Process(pid).create_time()
    except (OSError, psutil.Error):
        return None
    if pid <= 1 or not host or not math.isfinite(started) or started <= 0:
        return None
    return {"platform": sys.platform, "host": host, "pid": pid, "started": started}


def reattach_owner_absent(evidence: object) -> bool:
    if sys.platform == "linux":
        return stop_preparer_absent(evidence)
    if (
        not isinstance(evidence, dict) or set(evidence) != {"platform", "host", "pid", "started"}
        or evidence["platform"] != sys.platform or evidence["host"] != socket.gethostname()
        or not evidence["host"] or type(evidence["pid"]) is not int or evidence["pid"] <= 1
        or type(evidence["started"]) is not float or not math.isfinite(evidence["started"])
        or evidence["started"] <= 0
    ):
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
    ids = tunnel.forward.owned_process_ids() if isinstance(tunnel, UnixForwardTunnel) else None
    if ids is None:
        raise TransportUnavailableError("stop-forward-custody-unavailable")
    return capture_stop_forward_births(*ids)


def capture_stop_forward_births(guardian: int, native: int) -> dict[str, object]:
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
    return {"boot": boot, "pidns": namespace, "session": session, "processes": processes}


def stop_forward_absent(witness: object) -> bool:
    if not isinstance(witness, dict) or set(witness) != {"boot", "pidns", "session", "processes"}:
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
    try:
        if UUID(current_boot) != UUID(boot):
            return True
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
        return not census.groups() and not census.groups()
    except (OSError, RuntimeError, ValueError):
        return False
