"""Bounded retirement of one demoted central process, never its descendants."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from agent_procutil import _daemon_instance_identity, process_retirement
from zdd import diagnostics, process_exit, routing
from zdd.routing import Endpoint

from .retirement_store import STORE_UNCONFIRMED, same_retirement_store

class _Client(Protocol):
    def health(self) -> dict[str, Any]: ...


# Windows reads a command line by starting PowerShell for a CIM query. That
# routinely takes about a second and exceeds two seconds under update load; a
# timeout must not be mistaken for a foreign process.
IDENTITY_CHECK_TIMEOUT = 10.0

_OWNERSHIP_CHANGED = "central retirement ownership changed"
_NO_NATIVE_IDENTITY = "central predecessor has no native identity"
_PREDECESSOR_UNAVAILABLE = "central predecessor identity is unavailable"
_SUCCESSOR_NOT_READY = "central successor is not ready"
_EXACT_RETIREMENT_HELD = "exact retirement keeps predecessor active"
_REFUSALS = frozenset({
    _OWNERSHIP_CHANGED, _NO_NATIVE_IDENTITY, _PREDECESSOR_UNAVAILABLE, _SUCCESSOR_NOT_READY, _EXACT_RETIREMENT_HELD,
    STORE_UNCONFIRMED,
})


def _failure(exc: Exception) -> dict[str, Any]:
    outcome: dict[str, Any] = {"exit_confirmed": False, "reason": type(exc).__name__}
    # Only fixed refusal texts are recorded, so the lifecycle log names the
    # failed check without copying arbitrary exception content.
    if isinstance(exc, RuntimeError) and str(exc) in _REFUSALS:
        outcome["detail"] = str(exc)
    return outcome


def retire_predecessor(
    root: Path, previous: Endpoint, successor: Endpoint, *,
    make_client: Callable[[Endpoint], _Client], graceful_timeout: float = 5.0,
    source_retirement_db: Path | None = None,
) -> dict[str, Any]:
    """Keep cleanup failure separate from the incoming generation's readiness."""
    from .db_end_retirement import source_retirement_admission
    from .service_process_cli import _pid_is_agent_bridge

    def verify_route(*, require_previous: bool = True) -> None:
        table = routing.read_table(root, strict=True) or {}
        routing._validate_endpoint_rows(table)
        if (
            table.get("active") != successor.to_dict()
            or (require_previous and table.get("previous") != previous.to_dict())
            or successor.generation <= previous.generation
            or successor.pid == previous.pid
            or successor.pid is None
            or not successor.process_start_time
            or diagnostics.process_start_time(successor.pid) != successor.process_start_time
        ):
            raise RuntimeError(_OWNERSHIP_CHANGED)

    def verify_previous(*, command: bool = True) -> None:
        if (
            not previous.pid or not previous.process_start_time
            or diagnostics.process_start_time(previous.pid) != previous.process_start_time
            or (command and not _pid_is_agent_bridge(previous.pid, timeout=IDENTITY_CHECK_TIMEOUT))
        ):
            raise RuntimeError(_PREDECESSOR_UNAVAILABLE)

    def verify_successor_health() -> None:
        body = make_client(successor).health()
        slot = body.get("slot")
        if (
            body.get("status") != "ok" or body.get("service") != "agent-bridge"
            or body.get("ready") is not True or body.get("draining") is True
            or not isinstance(slot, dict) or slot.get("pid") != successor.pid
            or slot.get("role") != "active" or slot.get("active") != successor.to_dict()
        ):
            raise RuntimeError(_SUCCESSOR_NOT_READY)

    def verify_signal_boundary(successor_ref: process_exit.ProcessExitReference) -> None:
        verify_route()
        verify_previous(command=False)
        if successor_ref.wait(0.0):
            raise RuntimeError(_SUCCESSOR_NOT_READY)

    try:
        verify_route(require_previous=False)
        if not previous.pid or not previous.process_start_time:
            raise RuntimeError(_NO_NATIVE_IDENTITY)
        if process_exit.observe_original_exit(previous.pid, previous.process_start_time):
            return {"exit_confirmed": True, "forced": False}
        verify_previous()
        verify_successor_health()
        birth = _daemon_instance_identity.birth_identity(previous.pid)
        with process_retirement.PinnedProcess(previous.pid, birth) as pinned:
            verify_previous()
            verify_route()
            if pinned.exited():
                return {"exit_confirmed": True, "forced": False}
            # Observe self-retirement only. An old /shutdown request cannot be
            # fenced against reselection or recalled after an HTTP timeout.
            if pinned.exited(graceful_timeout):
                return {"exit_confirmed": True, "forced": False}
            # Serialize the irreversible signal with route publication. The
            # native handle/pidfd prevents PID reuse; no group or tree is signaled.
            if successor.pid is None or not successor.process_start_time:
                raise RuntimeError(_OWNERSHIP_CHANGED)
            with process_exit.open_process(successor.pid, successor.process_start_time) as successor_ref:
                verify_successor_health()
                if source_retirement_db is not None:
                    with source_retirement_admission(source_retirement_db, successor=successor) as held:
                        with routing.routing_lock(root, deadline=time.monotonic()):
                            if not same_retirement_store(source_retirement_db, previous):
                                raise RuntimeError(STORE_UNCONFIRMED)
                            if held():
                                raise RuntimeError(_EXACT_RETIREMENT_HELD)
                            verify_signal_boundary(successor_ref)
                            pinned.request_termination()
                    if not pinned.exited(5.0):
                        raise process_retirement.RetirementRefused("Central predecessor exit was not confirmed")
                else:
                    with routing.routing_lock(root, deadline=time.monotonic() + 2.0):
                        verify_signal_boundary(successor_ref)
                        pinned.terminate(timeout=5.0)
            return {"exit_confirmed": True, "forced": True}
    except Exception as exc:
        return _failure(exc)
