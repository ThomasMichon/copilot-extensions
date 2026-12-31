"""Verify retirement of the exact Linux SSH control-forward scope after restart."""

from __future__ import annotations

import os
import sys
from uuid import UUID

from .local_driver_transport import _probe_proc_start_ticks, _ProcTicksState, _read_local_boot_id
from .transports import TransportUnavailableError, TunnelHandle, UnixForwardTunnel


def original_venue_is_pinned(transport: object) -> bool:
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    return (
        type(transport) is MeshSshTransport
        and transport.requires_forward_identity and transport._generated_identity is not None
    )


def _namespace() -> str | None:
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def capture_stop_forward(tunnel: TunnelHandle) -> dict[str, object]:
    if sys.platform == "win32":
        from ssh_manager import LocalForward
        from zdd.diagnostics import process_start_time

        from .driver_transport import ForwardTunnel

        forward = tunnel._forward if isinstance(tunnel, ForwardTunnel) else None
        pid = forward.single_job_process_id() if isinstance(forward, LocalForward) else None
        birth = process_start_time(pid) if pid is not None else None
        if pid is None or birth is None:
            raise TransportUnavailableError("stop-forward-job-identity-unavailable")
        return {"windows_single_job": [pid, birth]}
    ids = tunnel.forward.owned_process_ids() if isinstance(tunnel, UnixForwardTunnel) else None
    boot, namespace = _read_local_boot_id(), _namespace()
    if ids is None or boot is None or namespace is None:
        raise TransportUnavailableError("stop-forward-custody-unavailable")
    processes = []
    for pid in ids:
        state, ticks = _probe_proc_start_ticks(pid)
        if state is not _ProcTicksState.PRESENT or ticks is None:
            raise TransportUnavailableError("stop-forward-identity-unavailable")
        processes.append([pid, ticks])
    return {"boot": boot, "pidns": namespace, "processes": processes}


def stop_forward_absent(witness: object) -> bool:
    if isinstance(witness, dict) and set(witness) == {"windows_single_job"}:
        from zdd.process_exit import observe_original_exit

        process = witness["windows_single_job"]
        if (
            sys.platform != "win32" or not isinstance(process, list) or len(process) != 2
            or type(process[0]) is not int or process[0] <= 0 or not isinstance(process[1], str)
        ):
            return False
        try:
            return observe_original_exit(process[0], process[1])
        except (OSError, ValueError):
            return False
    if not isinstance(witness, dict) or set(witness) != {"boot", "pidns", "processes"}:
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
    return True
