"""Compose the elected resident's health without exposing private work items."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from collections.abc import Callable
from typing import Any, Protocol

from zdd.cutover import CutoverError
from zdd import breadcrumb, diagnostics

from .runtime_identity import PROCESS_GENERATION, PROCESS_VERSION
from .runtime_monitor_retirements import CAPABILITY
from .runtime_monitor_grace import CAPABILITY as GRACE_CAPABILITY


class HealthSurface(Protocol):
    def health(self) -> dict[str, Any]: ...


def check_predecessor(
    host: str, port: int, client_factory: Callable[[str], HealthSurface],
) -> bool:
    """A fenced resident can recover only after rollback restores its election."""
    try:
        status = client_factory(f"http://{host}:{port}").health()
        roster = status.get("worktrees")
        return status.get("status") in {"ready", "draining", "unavailable"} and (
            not isinstance(roster, dict) or roster.get("status") not in {"shutdown", "closed"}
        )
    except Exception:
        return False


def env_timeout(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw:
        try:
            parsed = float(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return default


def check_successor(
    host: str, port: int, client_factory: Callable[[str], HealthSurface], *,
    require_async_retirement: bool = False,
    expected_identity: tuple[int, str] | None = None,
    supported_capabilities: set[str] | None = None,
) -> bool:
    try:
        status = client_factory(f"http://{host}:{port}").health()
        if expected_identity is not None and (
            (status.get("pid"), status.get("process_start_time")) != expected_identity
            or diagnostics.process_start_time(expected_identity[0]) != expected_identity[1]
        ):
            return False
        if status.get("status") != "ready":
            return False
        capabilities = status.get("capabilities")
        if require_async_retirement and (
            not isinstance(capabilities, list) or CAPABILITY not in capabilities
        ):
            raise CutoverError("Incoming monitor does not support asynchronous predecessor retirement")
        if require_async_retirement:
            from .status_monitor_recovery_contract import CAPABILITY as RECOVERY, ReceiverIdentity

            if not isinstance(capabilities, list) or RECOVERY not in capabilities:
                raise CutoverError("Incoming monitor does not support guarded preparation recovery")
            try:
                ReceiverIdentity.parse({
                    "pid": status.get("pid"), "processStartTime": status.get("process_start_time"),
                    "runtimeGeneration": status.get("runtime_generation"),
                })
            except ValueError as error:
                raise CutoverError("Incoming monitor preparation recovery identity is unavailable") from error
        if supported_capabilities is not None:
            supported_capabilities.clear()
            if isinstance(capabilities, list):
                supported_capabilities.update(value for value in capabilities if isinstance(value, str))
        roster = status.get("worktrees")
        if not isinstance(roster, dict):
            return True
        return roster.get("status") == "ready" or (
            status.get("published") is False and roster.get("status") == "unready"
        )
    except CutoverError:
        raise
    except Exception:
        return False


def prepared_check(
    handle: Any, directory: str | os.PathLike[str],
    client_factory: Callable[[str], HealthSurface], *,
    supported_capabilities: set[str] | None = None,
) -> Callable[[str, int], bool]:
    pid = getattr(handle, "pid", None)
    start = getattr(handle, "process_start_time", None) or (
        diagnostics.process_start_time(pid) if type(pid) is int and pid > 0 else None
    )

    def check(host: str, port: int) -> bool:
        nonlocal start
        if type(pid) is not int or pid <= 0 or handle.poll() is not None:
            return False
        if start is None:
            record = breadcrumb.read_breadcrumb(directory)
            if isinstance(record, dict) and (
                record.get("self_retirement") is True
                and (record.get("new_pid"), record.get("new_port")) == (pid, port)
            ):
                start = record.get("new_process_start_time")
        if not isinstance(start, str) or not start:
            return False
        # The orchestrator rechecks this captured birth at its publication boundary.
        handle.process_start_time = start
        return check_successor(
            host, port, client_factory, require_async_retirement=True, expected_identity=(pid, start),
            supported_capabilities=supported_capabilities,
        )

    return check


def process_memory(status_path: Path = Path("/proc/self/status")) -> dict[str, int]:
    """Best-effort resident and peak memory of this process, in bytes."""
    memory: dict[str, int] = {}
    try:
        for line in status_path.read_text(encoding="ascii", errors="replace").splitlines():
            name, _, value = line.partition(":")
            fields = value.split()
            if name in {"VmRSS", "VmHWM"} and len(fields) == 2 and fields[1] == "kB" and fields[0].isdigit():
                memory["rss_bytes" if name == "VmRSS" else "peak_rss_bytes"] = int(fields[0]) * 1024
    except OSError:
        pass
    if "peak_rss_bytes" not in memory and sys.platform != "win32":
        try:
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            memory["peak_rss_bytes"] = peak if sys.platform == "darwin" else peak * 1024
        except (ImportError, OSError, ValueError):
            pass
    return memory


def response(
    *, worktrees: HealthSurface,
    repositories: HealthSurface, allocations: HealthSurface,
    admission_closed: bool, published: bool, shutdown: bool,
    receipts: HealthSurface | None = None,
    retirements: dict[str, Any] | None = None,
) -> dict[str, Any]:
    roster = worktrees.health()
    receipt = receipts.health() if receipts is not None else None
    repository = repositories.health()
    allocation = allocations.health()
    roster["capabilities"] = [
        *roster["capabilities"],
        *(receipt["capabilities"] if receipt is not None else ()),
        *repository["capabilities"], *allocation["capabilities"],
        CAPABILITY, GRACE_CAPABILITY,
    ]
    if shutdown:
        roster["worktrees"]["status"] = "shutdown"
    ready = roster["worktrees"]["status"] in {"ready", "unready"}
    environment = Path(sys.prefix).resolve()
    slot = environment.parent if environment.name == ".venv" else environment
    payload: dict[str, Any] = {
        "status": "draining" if admission_closed else ("ready" if ready else "unavailable"),
        "published": published, "pid": os.getpid(), **roster,
        "process_start_time": diagnostics.process_start_time(os.getpid()),
        "repositories": repository["repositories"],
        "allocationLinker": allocation["allocationLinker"],
        "runtime_generation": PROCESS_GENERATION, "version": PROCESS_VERSION,
        "runtime_slot": slot.name,
        "runtime_prefix": os.path.realpath(sys.prefix),
        "predecessorRetirement": retirements,
        "memory": process_memory(),
    }
    if receipt is not None and "promptReceipt" in receipt:
        payload["promptReceipt"] = receipt["promptReceipt"]
    return payload
