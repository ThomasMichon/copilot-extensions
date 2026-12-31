"""Owner-led writer reconciliation for retained stateful ZDD cutover breadcrumbs.

When a stateful cutover aborts and leaves ``cutover.json`` with
``requires_writer_reconciliation: true`` (for example, when a newly spawned
passive daemon exceeds ``--health-timeout`` before recording ``new_pid`` and
later binds ``new_port`` as an unpromoted passive), both legacy ``deploy
--recover`` and installer ``deploy --reconcile-serving --probe-serving``
deliberately fail closed.

This module implements the supported, lock-held ``agent-bridge deploy
--reconcile-writer`` transaction:

1. Acquires ``CutoverLock`` (never waiting on an in-flight cutover).
2. Verifies the original cutover orchestrator positively exited.
3. Verifies single-writer custody on the live local active daemon in
   ``active.json`` (undraining only a proven stranded ``old`` survivor left
   draining by the aborted cutover, and proving any ``previous`` daemon exited).
4. Verifies any listener on ``new_port`` (or recorded ``new_pid``) is a
   never-promoted passive with ``sessions_loaded is False`` and matching native
   process identity, retires it gracefully via authenticated ``/api/v1/shutdown``
   (with identity-bound termination fallback only if graceful shutdown does not
   exit), and confirms OS exit.
5. Cleans up confirmed-exited ``serving-launch-*.json`` receipts (refusing if
   any other live serving-launch worker exists), re-verifies single-writer
   custody, and atomically clears ``cutover.json``.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import socket
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from zdd import breadcrumb, diagnostics, process_exit, publication_history, routing
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from .client import BridgeClient, BridgeClientError, BridgeConnectionError
from .config import config_dir
from .routing_state import active_route_is_forward
from .serving_candidate import mark_launches_reconciled_unlocked, read_launch_state
from .serving_reconcile import ServingReconcileError, existing_auth_token


def _core() -> ModuleType:
    from . import __main__ as core

    return core


class WriterReconcileError(RuntimeError):
    """Owner-led writer reconciliation refused because single-writer custody is unverified."""


_SUPPORTED_STATES = frozenset({"started", "draining", "flipped", "rolled_back", "committed"})


def _process_confirmed_exited(pid: int, start_time: str) -> bool:
    """Read-only original-identity exit proof; distinguishes exit/PID reuse from unavailable evidence."""
    try:
        return process_exit.observe_original_exit(pid, start_time) is True
    except (OSError, ValueError, RuntimeError, NotImplementedError):
        return False


def _previous_confirmed_exited(previous: object) -> bool:
    ep = routing.Endpoint.from_dict(previous) if isinstance(previous, dict) else None
    if ep is None or type(ep.pid) is not int or ep.pid <= 0 or not ep.process_start_time:
        return False
    return _process_confirmed_exited(ep.pid, ep.process_start_time)


def _read_auth_token(root: Path) -> str:
    try:
        return existing_auth_token(root)
    except ServingReconcileError as exc:
        raise WriterReconcileError(str(exc)) from exc


def _find_launch_receipt_names(root: Path) -> list[str]:
    """Fast O(entries) scan for any ``serving-launch-*.json`` files under ``root``."""
    names: list[str] = []
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name.startswith("serving-launch-") and entry.name.endswith(".json"):
                names.append(entry.name)
    names.sort()
    return names


def _cutover_requested_drain(record: dict[str, Any]) -> bool:
    """True only when the retained breadcrumb proves this cutover requested predecessor drain."""
    if "predecessor_drain_requested" in record:
        req = record["predecessor_drain_requested"]
        if type(req) is not bool:
            raise WriterReconcileError(
                "predecessor_drain_requested marker is malformed; refusing to mutate admission"
            )
        return req
    state = record.get("state")
    return isinstance(state, str) and state in {"draining", "flipped"}


def _port_is_listening(host: str, port: int, *, timeout: float = 1.0) -> bool:
    """Return False only on positive connection refusal; fail closed (True) on connect or timeout."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return False
    except OSError as exc:
        if exc.errno == errno.ECONNREFUSED or getattr(exc, "winerror", None) == 10061:
            return False
        return True


def _is_potentially_relevant_worker_name(name: str) -> bool:
    lower = name.casefold()
    return lower.startswith(("python", "agent-bridge")) or lower in ("py", "py.exe")


def _pending_passive_process_exists(new_port: int, *, active_pid: int | None) -> bool | None:
    """Tri-state check for a live passive worker starting on ``new_port``.

    Returns:
      - ``True`` when a matching ``agent-bridge --passive --port <new_port>`` worker is found.
      - ``False`` when every potentially relevant same-owner worker was inspected and none matched.
      - ``None`` when process inspection is unavailable or incomplete for a potentially relevant
        same-owner worker (never conflated with absence).
    """
    from .service_process_identity import bridge_daemon_argv

    try:
        import psutil
    except ImportError:
        return None
    self_pid = os.getpid()
    current_uid = os.geteuid() if hasattr(os, "geteuid") else None
    current_user: str | None = None
    try:
        raw_me = psutil.Process(self_pid).username()
        if isinstance(raw_me, str) and raw_me:
            current_user = raw_me.casefold()
    except (psutil.Error, OSError):
        current_user = None

    attrs = ["pid", "name", "username", "cmdline"]
    if current_uid is not None:
        attrs.append("uids")
    try:
        iterator = psutil.process_iter(attrs)
    except (psutil.Error, OSError):
        return None

    port_str = str(new_port)
    saw_unknown = False
    for proc in iterator:
        try:
            info = proc.info
            pid = info.get("pid")
            if type(pid) is not int or pid <= 0 or pid == active_pid or pid == self_pid:
                continue
            same_owner: bool | None = None
            if current_uid is not None:
                uids = info.get("uids")
                if uids is not None:
                    same_owner = uids.real == current_uid or uids.effective == current_uid
            if same_owner is None and current_user is not None:
                raw_user = info.get("username")
                if isinstance(raw_user, str) and raw_user:
                    same_owner = raw_user.casefold() == current_user
            if same_owner is False:
                continue

            raw_name = info.get("name")
            if isinstance(raw_name, str) and raw_name:
                if not _is_potentially_relevant_worker_name(raw_name):
                    continue
            elif same_owner is None:
                # OS-protected/foreign process where name, owner, and cmdline are all hidden.
                continue

            cmdline = info.get("cmdline")
            if (
                not isinstance(cmdline, list)
                or not cmdline
                or any(not isinstance(arg, str) for arg in cmdline)
            ):
                try:
                    if not proc.is_running():
                        continue
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    continue
                except (psutil.Error, OSError):
                    pass
                saw_unknown = True
                continue
            if not bridge_daemon_argv(cmdline) or "--passive" not in cmdline:
                continue
            for idx, arg in enumerate(cmdline):
                if arg == "--port" and idx + 1 < len(cmdline) and cmdline[idx + 1] == port_str:
                    return True
                if arg == f"--port={port_str}":
                    return True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (psutil.AccessDenied, psutil.Error, OSError, ValueError):
            saw_unknown = True
            continue
    return None if saw_unknown else False


def _assert_no_pending_passive_process(new_port: int, *, active_pid: int | None) -> None:
    pending = _pending_passive_process_exists(new_port, active_pid=active_pid)
    if pending is True:
        raise WriterReconcileError(
            f"detached passive worker for port {new_port} is still starting; "
            "refusing premature breadcrumb clearance"
        )
    if pending is not False:
        raise WriterReconcileError(
            f"cannot verify absence of pending passive worker for port {new_port} "
            "(relevant process evidence unavailable); refusing breadcrumb clearance"
        )


def _endpoint_matches_old(active: routing.Endpoint, old: object) -> bool:
    if not isinstance(old, dict):
        return False
    if old.get("pid") != active.pid or old.get("port") != active.port:
        return False
    old_start = old.get("process_start_time")
    return isinstance(old_start, str) and bool(old_start) and old_start == active.process_start_time


def _parse_launch_receipts(root: Path) -> list[tuple[Path, int, str]]:
    """Read every ``serving-launch-*.json`` receipt strictly; malformed receipts fail closed."""
    receipts: list[tuple[Path, int, str]] = []
    for path in sorted(root.glob("serving-launch-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WriterReconcileError(
                f"serving launch receipt {path.name} is unreadable or malformed"
            ) from exc
        raw_pid = data.get("pid") if isinstance(data, dict) else None
        raw_start = data.get("process_start_time") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or type(raw_pid) is not int
            or raw_pid <= 0
            or not isinstance(raw_start, str)
            or not raw_start
        ):
            raise WriterReconcileError(f"serving launch receipt {path.name} has invalid identity")
        receipts.append((path, raw_pid, raw_start))
    return receipts


def _verify_unlisted_predecessor_exited(
    active_ep: routing.Endpoint,
    record: dict[str, Any],
) -> None:
    """Require any retained predecessor in ``cutover.json`` either to match active or to have exited."""
    for key in ("old", "observed_predecessor"):
        raw = record.get(key)
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise WriterReconcileError(
                f"retained predecessor ({key}) is malformed ({type(raw).__name__}); "
                "single-writer custody unverified"
            )
        if _endpoint_matches_old(active_ep, raw):
            continue
        old_pid = raw.get("pid")
        old_start = raw.get("process_start_time")
        old_port = raw.get("port")
        has_valid_pid = type(old_pid) is int and old_pid > 0
        has_valid_port = type(old_port) is int and 0 < old_port < 65536
        if old_pid is not None and not has_valid_pid:
            raise WriterReconcileError(
                f"retained predecessor ({key}) has malformed pid ({old_pid!r}); "
                "single-writer custody unverified"
            )
        if old_port is not None and not has_valid_port:
            raise WriterReconcileError(
                f"retained predecessor ({key}) has malformed port ({old_port!r}); "
                "single-writer custody unverified"
            )
        if not has_valid_pid and not has_valid_port:
            raise WriterReconcileError(
                f"retained predecessor ({key}) lacks verifiable pid and port; "
                "single-writer custody unverified"
            )
        if type(old_pid) is int and old_pid > 0:
            if isinstance(old_start, str) and old_start:
                if _process_confirmed_exited(old_pid, old_start):
                    continue
                raise WriterReconcileError(
                    f"retained predecessor ({key} pid={old_pid}) has not positively exited; "
                    "single-writer custody unverified"
                )
            if diagnostics._pid_alive(old_pid) is False:
                continue
            raise WriterReconcileError(
                f"retained predecessor ({key} pid={old_pid}) lacks birth proof and PID absence "
                "is unconfirmed; single-writer custody unverified"
            )
        if type(old_port) is int and 0 < old_port < 65536:
            if old_port == active_ep.port:
                raise WriterReconcileError(
                    f"retained predecessor ({key} port={old_port}) shares active port without "
                    "matching active identity; single-writer custody unverified"
                )
            raw_bind = raw.get("bind")
            if raw_bind is not None and not isinstance(raw_bind, str):
                raise WriterReconcileError(
                    f"retained predecessor ({key}) has malformed bind ({raw_bind!r}); "
                    "single-writer custody unverified"
                )
            bind = raw_bind or "127.0.0.1"
            old_host = "::1" if bind == "::" else "127.0.0.1" if bind in ("0.0.0.0", "") else bind
            if _port_is_listening(old_host, old_port):
                raise WriterReconcileError(
                    f"retained predecessor ({key} port={old_port}) is still listening; "
                    "single-writer custody unverified"
                )


def _verify_active_writer(
    root: Path,
    table: dict[str, Any],
    record: dict[str, Any],
    core: ModuleType,
) -> tuple[routing.Endpoint, process_exit.ProcessExitReference, bool]:
    """Read-only active writer check; returns ``(endpoint, native_ref, needs_undrain)`` without mutating."""
    _ = root
    active_raw = table.get("active")
    if active_route_is_forward(active_raw):
        raise WriterReconcileError("active route is forwarded; no local writer to reconcile")
    try:
        routing._validate_endpoint_rows(table)
    except (routing.ActivePublicationRefused, ValueError) as exc:
        raise WriterReconcileError(str(exc)) from exc
    active_ep = routing.Endpoint.from_dict(active_raw) if isinstance(active_raw, dict) else None
    if (
        not isinstance(active_raw, dict)
        or active_ep is None
        or type(active_ep.pid) is not int
        or active_ep.pid <= 0
        or active_ep.generation <= 0
        or not 0 < active_ep.port < 65536
        or not active_ep.process_start_time
    ):
        raise WriterReconcileError("active route does not identify a verified local daemon")
    if not core._pid_is_agent_bridge(active_ep.pid):
        raise WriterReconcileError("active route pid is not a verified agent-bridge daemon")
    observed_start = diagnostics.process_start_time(active_ep.pid)
    if not observed_start or observed_start != active_ep.process_start_time:
        raise WriterReconcileError("active daemon native process identity is unverified")

    previous_raw = table.get("previous")
    if previous_raw is not None and not _previous_confirmed_exited(previous_raw):
        raise WriterReconcileError(
            "previous generation daemon has not positively exited; single-writer custody unverified"
        )
    _verify_unlisted_predecessor_exited(active_ep, record)

    active_ref = process_exit.open_process(active_ep.pid, active_ep.process_start_time)
    try:
        if active_ref.wait(0):
            raise WriterReconcileError("active daemon exited during writer reconciliation")
        health = core._service_health_on_port(active_ep.port, host=active_ep.client_host)
        slot = health.get("slot") if isinstance(health, dict) else None
        if (
            not isinstance(health, dict)
            or health.get("status") != "ok"
            or health.get("service") != "agent-bridge"
            or health.get("ready") is not True
            or not isinstance(slot, dict)
            or type(slot.get("pid")) is not int
            or slot.get("pid") != active_ep.pid
            or slot.get("role") != "active"
            or slot.get("active") != active_raw
        ):
            raise WriterReconcileError("active daemon health or slot ownership is unverified")

        needs_undrain = False
        if health.get("draining") is True:
            if not _endpoint_matches_old(active_ep, record.get("old")):
                raise WriterReconcileError(
                    "active daemon is draining but does not match this cutover's old survivor"
                )
            if not _cutover_requested_drain(record):
                raise WriterReconcileError(
                    "active daemon is draining, but this cutover did not request predecessor drain"
                )
            needs_undrain = True
        elif health.get("draining") is not False:
            raise WriterReconcileError("active daemon drain state is unknown")
        return active_ep, active_ref, needs_undrain
    except Exception:
        active_ref.close()
        raise


def _undrain_active_survivor(
    root: Path,
    table: dict[str, Any],
    active_ep: routing.Endpoint,
    active_ref: process_exit.ProcessExitReference,
    core: ModuleType,
) -> None:
    """Reopen admission on a proven cutover-drained old survivor after rechecking identity/slot."""
    if routing.read_table(root, strict=True) != table:
        raise WriterReconcileError("active routing changed before undraining stranded survivor")
    if (
        type(active_ep.pid) is not int
        or active_ref.wait(0)
        or diagnostics.process_start_time(active_ep.pid) != active_ep.process_start_time
    ):
        raise WriterReconcileError(
            "active daemon exited or process identity changed before undrain; refusing port control"
        )
    pre_health = core._service_health_on_port(active_ep.port, host=active_ep.client_host)
    pre_slot = pre_health.get("slot") if isinstance(pre_health, dict) else None
    if (
        not isinstance(pre_health, dict)
        or pre_health.get("service") != "agent-bridge"
        or not isinstance(pre_slot, dict)
        or pre_slot.get("pid") != active_ep.pid
        or pre_slot.get("role") != "active"
        or pre_slot.get("active") != table.get("active")
        or active_ref.wait(0)
    ):
        raise WriterReconcileError(
            "active endpoint identity or slot ownership changed before undrain; refusing port control"
        )
    if pre_health.get("draining") is False:
        return
    token = _read_auth_token(root)
    client = BridgeClient(active_ep.base_url, token, timeout=10, connect_grace=0)
    try:
        resp = client.undrain()
    except (BridgeClientError, BridgeConnectionError, OSError) as exc:
        raise WriterReconcileError(f"failed to undrain stranded active survivor: {exc}") from exc
    if not isinstance(resp, dict) or resp.get("draining") is not False:
        raise WriterReconcileError("stranded active survivor did not acknowledge undrain")
    health_after = core._service_health_on_port(active_ep.port, host=active_ep.client_host)
    if not isinstance(health_after, dict) or health_after.get("draining") is not False:
        raise WriterReconcileError("stranded active survivor remained draining after undrain")


def _probe_passive_candidate(
    table: dict[str, Any],
    record: dict[str, Any],
    active_ep: routing.Endpoint,
    receipts: list[tuple[Path, int, str]],
    core: ModuleType,
) -> tuple[int, str, int] | None:
    """Read-only verification of any abandoned passive candidate on ``new_port`` / ``new_pid``.

    Returns ``(passive_pid, passive_start, new_port)`` when a verified unpromoted passive
    is live on ``new_port`` and safe to retire, or ``None`` when no passive remains live.
    Fails closed without mutation on any unverified listener, missing/invalid ``new_port``,
    or live unverified ``new_pid``.
    """
    new_port = record.get("new_port")
    new_pid_rec = record.get("new_pid")
    new_start_rec = record.get("new_process_start_time")
    witness = record.get("publication_witness")

    if type(new_port) is not int or not (0 < new_port < 65536):
        raise WriterReconcileError(
            f"cutover breadcrumb has missing or invalid new_port ({new_port!r}); "
            "cannot exclude an abandoned successor"
        )
    if new_pid_rec is not None and (type(new_pid_rec) is not int or new_pid_rec <= 0):
        raise WriterReconcileError(
            f"cutover breadcrumb has malformed new_pid ({new_pid_rec!r}); "
            "refusing to probe or clear breadcrumb"
        )

    if new_port == active_ep.port:
        if type(new_pid_rec) is int and new_pid_rec > 0 and new_pid_rec != active_ep.pid:
            raise WriterReconcileError(
                f"breadcrumb new_pid ({new_pid_rec}) disagrees with active daemon on new_port {new_port}"
            )
        return None

    host = active_ep.client_host
    body = core._service_health_on_port(new_port, host=host, require_ready=False)
    if body is None:
        if _port_is_listening(host, new_port):
            raise WriterReconcileError(
                f"port {new_port} is still occupied by an unresponsive or foreign listener"
            )
        if new_pid_rec is None:
            _assert_no_pending_passive_process(new_port, active_pid=active_ep.pid)
            age = breadcrumb._record_age_seconds(record)
            if age is None or age < breadcrumb.DEFAULT_ABANDONED_PASSIVE_GRACE_S:
                raise WriterReconcileError(
                    f"cutover breadcrumb with unknown new_pid is too fresh or unaged "
                    f"(age={age}); a detached successor may still be starting"
                )
    else:
        slot = body.get("slot") if isinstance(body, dict) else None
        passive_pid = slot.get("pid") if isinstance(slot, dict) else None
        if (
            not isinstance(body, dict)
            or body.get("service") != "agent-bridge"
            or not isinstance(slot, dict)
            or type(passive_pid) is not int
            or passive_pid <= 0
            or passive_pid == active_ep.pid
            or slot.get("role") != "passive"
            or slot.get("active") != table.get("active")
            or body.get("sessions_loaded") is not False
        ):
            raise WriterReconcileError(
                f"listener on new_port {new_port} is not a verified unpromoted passive daemon"
            )
        if not core._pid_is_agent_bridge(passive_pid):
            raise WriterReconcileError(
                f"passive pid {passive_pid} on port {new_port} is not a verified agent-bridge daemon"
            )
        passive_start = diagnostics.process_start_time(passive_pid)
        if not passive_start:
            raise WriterReconcileError(
                f"native process birth unavailable for passive pid {passive_pid}"
            )
        if type(new_pid_rec) is int and new_pid_rec > 0:
            if passive_pid != new_pid_rec or (
                isinstance(new_start_rec, str) and new_start_rec and passive_start != new_start_rec
            ):
                raise WriterReconcileError(
                    f"passive pid {passive_pid} on port {new_port} does not match breadcrumb new_pid"
                )
        for _path, pid, start in receipts:
            if pid != passive_pid or start == passive_start:
                continue
            if _process_confirmed_exited(pid, start):
                continue
            raise WriterReconcileError(
                f"passive pid {passive_pid} birth does not match its serving-launch receipt"
            )
        if not publication_history.never_published(
            table, witness, pid=passive_pid, port=new_port,
        ):
            raise WriterReconcileError(
                f"passive pid {passive_pid} on port {new_port} cannot be proven never-published"
            )
        return passive_pid, passive_start, new_port

    # No verified passive listener on new_port: require positive exit/absence evidence
    # for any recorded new_pid; never force-terminate without verified worker health.
    if type(new_pid_rec) is int and new_pid_rec > 0:
        if new_pid_rec == active_ep.pid:
            raise WriterReconcileError(
                "breadcrumb new_pid matches the active daemon -- it was promoted"
            )
        if isinstance(new_start_rec, str) and new_start_rec:
            if _process_confirmed_exited(new_pid_rec, new_start_rec):
                return None
            raise WriterReconcileError(
                f"recorded passive pid {new_pid_rec} is still live without verified worker health; "
                "refusing termination"
            )
        if diagnostics._pid_alive(new_pid_rec) is False:
            return None
        raise WriterReconcileError(
            f"recorded passive pid {new_pid_rec} has no native birth proof and PID absence is unconfirmed"
        )
    return None


def _preflight_launch_receipts(
    receipts: list[tuple[Path, int, str]],
    active_ep: routing.Endpoint,
    *,
    allowed_passive: tuple[int, str] | None,
) -> None:
    """Verify no unrelated live serving-launch worker exists BEFORE any mutation or undrain."""
    for path, pid, start in receipts:
        if pid == active_ep.pid and start == active_ep.process_start_time:
            continue
        if allowed_passive is not None and (pid, start) == allowed_passive:
            continue
        if _process_confirmed_exited(pid, start):
            continue
        raise WriterReconcileError(
            f"another live serving-launch worker (pid={pid}, receipt={path.name}) "
            "is still running; single-writer custody unverified"
        )


def _retire_verified_passive(
    root: Path,
    table: dict[str, Any],
    active_ep: routing.Endpoint,
    passive: tuple[int, str, int],
    core: ModuleType,
    *,
    shutdown_timeout: float = 10.0,
) -> dict[str, Any]:
    """Retire a health-verified, never-published passive daemon and confirm native exit."""
    passive_pid, passive_start, new_port = passive
    host = active_ep.client_host
    with process_exit.open_process(passive_pid, passive_start) as passive_ref:
        if passive_ref.wait(0):
            return {
                "pid": passive_pid,
                "port": new_port,
                "method": "already-exited",
                "exit_confirmed": True,
            }
        if routing.read_table(root, strict=True) != table:
            raise WriterReconcileError("active routing changed before passive retirement")
        if diagnostics.process_start_time(passive_pid) != passive_start:
            raise WriterReconcileError(
                f"passive pid {passive_pid} identity changed before shutdown; refusing port control"
            )
        recheck = core._service_health_on_port(new_port, host=host, require_ready=False)
        recheck_slot = recheck.get("slot") if isinstance(recheck, dict) else None
        if passive_ref.wait(0):
            return {
                "pid": passive_pid,
                "port": new_port,
                "method": "already-exited",
                "exit_confirmed": True,
            }
        if (
            not isinstance(recheck, dict)
            or recheck.get("service") != "agent-bridge"
            or not isinstance(recheck_slot, dict)
            or recheck_slot.get("pid") != passive_pid
            or recheck_slot.get("role") != "passive"
            or recheck_slot.get("active") != table.get("active")
            or recheck.get("sessions_loaded") is not False
        ):
            raise WriterReconcileError(
                f"listener on port {new_port} changed before shutdown; refusing port control"
            )
        token = _read_auth_token(root)
        passive_url = f"http://{routing.format_authority(host, new_port)}"
        method = "shutdown"
        try:
            BridgeClient(passive_url, token, timeout=5, connect_grace=0).shutdown()
        except Exception:
            # A shutting-down daemon may close the connection before finishing the response;
            # still wait on the retained native handle before considering termination.
            pass
        exited = passive_ref.wait(shutdown_timeout)
        if not exited:
            method = "terminate"
            term = diagnostics.terminate_pid_if_identity(
                passive_pid, passive_start, exit_timeout=5.0,
            )
            if not all(
                term.get(key) is True
                for key in ("killed", "identity_verified", "exit_confirmed")
            ):
                raise WriterReconcileError(
                    f"identity-bound retirement of passive pid {passive_pid} was unconfirmed"
                )
            if not passive_ref.wait(1.0):
                raise WriterReconcileError(
                    f"native exit of passive pid {passive_pid} was unconfirmed"
                )
    return {
        "pid": passive_pid,
        "port": new_port,
        "method": method,
        "exit_confirmed": True,
    }


def _reconcile_launch_receipts(
    receipts: list[tuple[Path, int, str]],
    active_ep: routing.Endpoint,
) -> list[str]:
    """Verify no extra live serving-launch worker remains and unlink exited/active receipts."""
    cleaned: list[str] = []
    for path, pid, start in receipts:
        if pid == active_ep.pid and start == active_ep.process_start_time:
            path.unlink(missing_ok=True)
            cleaned.append(path.name)
            continue
        if _process_confirmed_exited(pid, start):
            path.unlink(missing_ok=True)
            cleaned.append(path.name)
            continue
        raise WriterReconcileError(
            f"another live serving-launch worker (pid={pid}, receipt={path.name}) "
            "is still running; single-writer custody unverified"
        )
    return cleaned


def reconcile_writer(
    root: Path,
    *,
    shutdown_timeout: float = 10.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute (or preview with ``dry_run=True``) owner-led writer reconciliation."""
    core = _core()
    lock: CutoverLock | None = None
    if not dry_run:
        try:
            lock = CutoverLock(root)
            lock.acquire(timeout=0.0)
        except CutoverLockedError as exc:
            raise WriterReconcileError(
                "native cutover in progress; writer reconciliation refused"
            ) from exc
        except OSError as exc:
            raise WriterReconcileError(
                f"native cutover authority unavailable ({type(exc).__name__})"
            ) from exc

    try:
        bpath = breadcrumb.breadcrumb_path(root)
        if not bpath.exists():
            res: dict[str, Any] = {
                "ok": True,
                "reconciled": False,
                "reason": "no retained cutover breadcrumb",
                "breadcrumb_cleared": False,
            }
            if dry_run:
                res["dry_run"] = True
            return res
        record = breadcrumb.read_breadcrumb(root)
        if record is None:
            raise WriterReconcileError("retained cutover breadcrumb is corrupt or unreadable")
        if record.get("self_retirement") is True:
            raise WriterReconcileError(
                "asynchronous self-retirement cutover requires resident completion"
            )
        state = record.get("state")
        if not isinstance(state, str):
            raise WriterReconcileError(f"unsupported cutover breadcrumb state: {state!r}")
        if state == "publication-uncertain":
            raise WriterReconcileError(
                "publication commit uncertain; owner audit required before clearing breadcrumb"
            )
        if state not in _SUPPORTED_STATES:
            raise WriterReconcileError(f"unsupported cutover breadcrumb state: {state!r}")
        if "predecessor_drain_requested" in record and type(record["predecessor_drain_requested"]) is not bool:
            raise WriterReconcileError(
                "predecessor_drain_requested marker in cutover breadcrumb is malformed"
            )
        if breadcrumb.owner_exited(record) is not True:
            raise WriterReconcileError(
                "cutover orchestrator is still alive or its exit could not be verified"
            )

        table = routing.read_table(root, strict=True)
        if table is None:
            raise WriterReconcileError("active routing table is absent; cannot verify active writer")

        receipts = _parse_launch_receipts(root)
        active_ep, active_ref, needs_undrain = _verify_active_writer(root, table, record, core)
        try:
            # Preflight passive candidate AND all serving-launch receipts BEFORE any mutation
            # (never reopen admission on a draining active daemon if another worker blocks custody).
            passive_candidate = _probe_passive_candidate(table, record, active_ep, receipts, core)
            allowed_passive = (
                (passive_candidate[0], passive_candidate[1]) if passive_candidate is not None else None
            )
            _preflight_launch_receipts(receipts, active_ep, allowed_passive=allowed_passive)
            try:
                launch_state_preflight = read_launch_state(root)
            except ServingReconcileError as exc:
                raise WriterReconcileError(str(exc)) from exc
            if dry_run:
                if needs_undrain or passive_candidate is not None:
                    _read_auth_token(root)
                return {
                    "ok": True,
                    "dry_run": True,
                    "reconciled": False,
                    "active": {
                        "pid": active_ep.pid,
                        "port": active_ep.port,
                        "generation": active_ep.generation,
                        "version": active_ep.version,
                    },
                    "planned_undrain_active": needs_undrain,
                    "planned_retire_passive": (
                        {"pid": passive_candidate[0], "port": passive_candidate[2]}
                        if passive_candidate is not None
                        else None
                    ),
                    "planned_clean_receipts": [path.name for path, _, _ in receipts],
                    "planned_clear_breadcrumb": True,
                    "launch_fence_enforced": bool(launch_state_preflight["pending_enforced"]),
                    "breadcrumb_cleared": False,
                }

            retired_passive = (
                _retire_verified_passive(
                    root, table, active_ep, passive_candidate, core, shutdown_timeout=shutdown_timeout,
                )
                if passive_candidate is not None
                else None
            )
            undrained = False
            if needs_undrain:
                _undrain_active_survivor(root, table, active_ep, active_ref, core)
                undrained = True

            # Perform HTTP health check AND refreshed receipt/exit inventory OUTSIDE the
            # routing lock (never stall routing publication on directory walks or exit probes),
            # capturing the tiny launch-revision token beforehand so the final lock-held CAS
            # detects any concurrent receipt publication or delayed launch.
            final_health = core._service_health_on_port(active_ep.port, host=active_ep.client_host)
            final_slot = final_health.get("slot") if isinstance(final_health, dict) else None
            if (
                not isinstance(final_health, dict)
                or final_health.get("status") != "ok"
                or final_health.get("service") != "agent-bridge"
                or final_health.get("ready") is not True
                or final_health.get("draining") is not False
                or not isinstance(final_slot, dict)
                or final_slot.get("pid") != active_ep.pid
                or final_slot.get("role") != "active"
                or final_slot.get("active") != table.get("active")
            ):
                raise WriterReconcileError(
                    "active daemon failed final health verification; breadcrumb retained"
                )

            try:
                launch_state_before = read_launch_state(root)
            except ServingReconcileError as exc:
                raise WriterReconcileError(str(exc)) from exc
            rev_before = int(launch_state_before["revision"])
            fresh_receipts = _parse_launch_receipts(root)
            cleaned_receipts = _reconcile_launch_receipts(fresh_receipts, active_ep)
            new_port = record.get("new_port")

            def _verify_new_port_clear_outside_lock() -> None:
                if type(new_port) is int and new_port != active_ep.port:
                    _assert_no_pending_passive_process(new_port, active_pid=active_ep.pid)
                    if _port_is_listening(active_ep.client_host, new_port):
                        raise WriterReconcileError(
                            f"port {new_port} is still occupied by an unverified listener before "
                            "breadcrumb clearance; breadcrumb retained"
                        )

            _verify_new_port_clear_outside_lock()

            def _verify_locked_invariants() -> None:
                if routing.read_table(root, strict=True) != table:
                    raise WriterReconcileError(
                        "active routing changed during writer reconciliation; breadcrumb retained"
                    )
                if active_ref.wait(0):
                    raise WriterReconcileError(
                        "active daemon exited before breadcrumb clearance; breadcrumb retained"
                    )
                if breadcrumb.read_breadcrumb(root) != record:
                    raise WriterReconcileError(
                        "cutover breadcrumb changed during reconciliation; clearance refused"
                    )

            # Hold the short, deadline-bounded routing lock ONLY across O(1) operations
            # (never perform directory walks or network/process probes under routing_lock).
            # Always perform post-fence outside-lock verification before clearing cutover.json
            # so retries after a failed legacy reconciliation still catch late legacy receipts
            # and unverified TCP listeners on new_port.
            try:
                with routing.routing_lock(root, deadline=time.monotonic() + 5.0):
                    _verify_locked_invariants()
                    try:
                        mark_launches_reconciled_unlocked(root, rev_before)
                    except (ServingReconcileError, OSError) as exc:
                        raise WriterReconcileError(
                            f"failed to persist delayed-launch fence; breadcrumb retained: {exc}"
                        ) from exc

                late_receipts = _find_launch_receipt_names(root)
                if late_receipts:
                    raise WriterReconcileError(
                        f"late serving-launch receipt ({late_receipts[0]}) appeared before "
                        "breadcrumb clearance; breadcrumb retained"
                    )
                _verify_new_port_clear_outside_lock()

                with routing.routing_lock(root, deadline=time.monotonic() + 5.0):
                    _verify_locked_invariants()
                    try:
                        state_now = read_launch_state(root)
                    except ServingReconcileError as exc:
                        raise WriterReconcileError(str(exc)) from exc
                    if int(state_now["revision"]) != rev_before + 1:
                        raise WriterReconcileError(
                            "serving-launch state changed during reconciliation; breadcrumb retained"
                        )
                    if not breadcrumb.clear_breadcrumb(root) or breadcrumb.breadcrumb_path(root).exists():
                        raise WriterReconcileError(
                            "failed to clear retained cutover breadcrumb; file remains on disk"
                        )
                    cleared = True
            except routing.RoutingLockTimeout as exc:
                raise WriterReconcileError(
                    "routing lock unavailable during final breadcrumb clearance; breadcrumb retained"
                ) from exc
        finally:
            active_ref.close()

        return {
            "ok": True,
            "reconciled": True,
            "active": {
                "pid": active_ep.pid,
                "port": active_ep.port,
                "generation": active_ep.generation,
                "version": active_ep.version,
            },
            "undrained_active": undrained,
            "retired_passive": retired_passive,
            "cleaned_receipts": cleaned_receipts,
            "breadcrumb_cleared": cleared,
        }
    finally:
        if lock is not None:
            lock.release()


def reconcile_writer_cli(args: argparse.Namespace) -> None:
    core = _core()
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        result = reconcile_writer(Path(config_dir()), dry_run=dry_run)
        if getattr(args, "json", False):
            core._json_out(result)
        elif dry_run and not result.get("planned_clear_breadcrumb"):
            print(f"[DRY-RUN] Writer reconciliation: {result['reason']}.")
        elif dry_run:
            active = result["active"]
            passive = result.get("planned_retire_passive")
            extra = (
                f"; would retire passive pid={passive['pid']} port={passive['port']}"
                if isinstance(passive, dict)
                else ""
            )
            undrain_note = "; would undrain active survivor" if result.get("planned_undrain_active") else ""
            print(
                f"[DRY-RUN] Would reconcile retained cutover breadcrumb: active pid={active['pid']} "
                f"port={active['port']} gen={active['generation']}{undrain_note}{extra}."
            )
        elif not result["reconciled"]:
            print(f"[OK] Writer reconciliation: {result['reason']}.")
        else:
            active = result["active"]
            passive = result.get("retired_passive")
            extra = (
                f"; retired passive pid={passive['pid']} port={passive['port']} ({passive['method']})"
                if isinstance(passive, dict)
                else ""
            )
            print(
                f"[OK] Reconciled retained cutover breadcrumb: active pid={active['pid']} "
                f"port={active['port']} gen={active['generation']}{extra}."
            )
        sys.exit(0)
    except (WriterReconcileError, ServingReconcileError, OSError, ValueError) as exc:
        if getattr(args, "json", False):
            core._json_out({"ok": False, "error": str(exc)})
        else:
            print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(1)
