"""Installed-runtime resolution and authenticated liveness for maintenance."""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, TypedDict, cast

from agent_procutil import DaemonSpawnError, no_window_kwargs, spawn_daemon
from agent_procutil._daemon_instance_identity import created_process_identity, identity_state
from agent_procutil.daemon_broker import WindowsDaemonProcess
from agent_procutil.daemon_instances import DaemonInstanceReceipt, DaemonInstanceSpec, cleanup_instance
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from .automatic_updates_policy import PolicyError, atomic_json, state_dir

STATUS_NAME = "worker.json"
RESTART_EXIT = 75
LAUNCH_CUSTODY_NAME = "launch-custody.json"
_LAUNCH_SCHEMA = "worktree-manager.automatic-update-launch-custody"
_LaunchProcess = subprocess.Popen[bytes] | WindowsDaemonProcess
_LaunchHolder = _LaunchProcess | DaemonSpawnError
_launches: dict[str, tuple[str, _LaunchHolder]] = {}
log = logging.getLogger(__name__)


class ChildOptions(TypedDict, total=False):
    creationflags: int


def selected_slot(root: Path) -> Path:
    from .automatic_updates_startup import completed_slot

    try:
        return completed_slot(root)
    except (OSError, ValueError) as exc:
        raise PolicyError(f"selected Manager installation is unavailable: {exc}") from exc


def selected_command(root: Path, args: list[str]) -> list[str]:
    """Resolve today's installed selection, not this resident's original code."""
    from .automatic_updates_startup import retained_command

    try:
        return retained_command(root, args, windows=os.name == "nt")
    except (OSError, ValueError) as exc:
        raise PolicyError(f"selected Manager installation is unavailable: {exc}") from exc


def runtime_identity() -> str:
    from .runtime_identity import running_payload_dir, running_slot

    slot = running_slot()
    if slot is not None:
        return str(slot)
    return str(running_payload_dir().resolve())


def update_environment(root: Path) -> dict[str, str]:
    """No session credentials or interactive authentication in a resident."""
    from .engine_client import _engine_environment
    from .mux_daemon_process import scrub_session_credentials

    env = {
        key: value
        for key, value in _engine_environment(scrub_session_credentials(dict(os.environ))).items()
        if not key.upper().startswith("GIT_")
    }
    for key in (
        "UV_PROJECT", "UV_PROJECT_ENVIRONMENT",
        "COPILOT_EXTENSIONS_UPDATE_RUN_ID", "COPILOT_EXTENSIONS_UPDATE_EVENTS",
        "COPILOT_EXTENSIONS_UPDATE_OWNER", "SSH_ASKPASS", "GIT_ASKPASS", "SUDO_ASKPASS",
        "WORKTREE_MANAGER_ENGINE_CMD", "WORKTREE_MANAGER_ENGINE_ARGV",
        "WORKTREE_MANAGER_AGENT_WORKTREES_SRC", "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_HOME",
        "COPILOT_PLUGIN_ROOT", "CE_UPDATE_AUTH",
        "AGENT_WORKTREES_UPDATE_CONTEXT", "AGENT_WORKTREES_PAYLOAD_ROOT",
    ):
        env.pop(key, None)
    env.update({
        "WORKTREE_MANAGER_ROOT": str(root),
        "GIT_TERMINAL_PROMPT": "0",
        "SSH_ASKPASS_REQUIRE": "never",
        "GCM_INTERACTIVE": "never",
        "GH_PROMPT_DISABLED": "1",
        "UV_NO_PROGRESS": "1",
        "PYTHONUTF8": "1",
        "CE_UPDATE_UNATTENDED": "1",
    })
    return env


def read_snapshot(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError) as exc:
        raise PolicyError(f"cannot read maintenance status {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PolicyError(f"maintenance status is not an object: {path}")
    return value


def probe(snapshot: dict[str, Any] | None, *, timeout: float = 1.0) -> dict[str, Any] | None:
    """A live challenge/response, not a PID or heartbeat-file existence test."""
    if snapshot is None:
        return None
    port, cookie, worker_id = (
        snapshot.get("port"), snapshot.get("cookie"), snapshot.get("worker_id")
    )
    if (
        type(port) is not int or not 0 < port < 65536 or not isinstance(cookie, str)
        or len(cookie) != 64 or not isinstance(worker_id, str)
    ):
        raise PolicyError("maintenance status has an invalid liveness endpoint")
    challenge = secrets.token_hex(16)
    request = json.dumps({"cookie": cookie, "challenge": challenge}).encode() + b"\n"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            connection.sendall(request)
            data = bytearray()
            while not data.endswith(b"\n") and len(data) < 16384:
                chunk = connection.recv(min(4096, 16384 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
    except (OSError, TimeoutError):
        return None
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError):
        return None
    if (
        not isinstance(result, dict) or result.get("challenge") != challenge
        or result.get("worker_id") != worker_id
    ):
        return None
    return result


def worker_status(root: Path) -> dict[str, Any]:
    snapshot = read_snapshot(state_dir(root) / STATUS_NAME)
    live = probe(snapshot)
    if live is None:
        previous = (
            {key: value for key, value in snapshot.items() if key != "cookie"}
            if snapshot is not None else None
        )
        return {"running": False, "state": "not-running", "last_observed": previous}
    return {"running": True, **live}


def failed_launch_custody(failure: DaemonSpawnError) -> dict[str, Any]:
    """Keep resumable native and instance references from an uncertain launch."""
    receipt = getattr(failure, "instance_receipt", None)
    identity = failure.process_identity
    return {
        "instance_id": receipt.instance_id if isinstance(receipt, DaemonInstanceReceipt) else None,
        "registry_root": str(receipt.registry_root) if isinstance(receipt, DaemonInstanceReceipt) else None,
        "pid": identity[0] if identity is not None else None,
        "birth": identity[1] if identity is not None else None,
    }


def launch_custody_settled(
    root: Path, pending: dict[str, Any] | None, failure: _LaunchHolder | None = None,
) -> bool:
    """Require native exit and exact-instance settlement, never a PID alone."""
    if pending is None:
        return True
    try:
        child = getattr(failure, "process", None) if isinstance(failure, DaemonSpawnError) else failure
        if child is not None and child.poll() is None:
            return False
        pid, birth = pending.get("pid"), pending.get("birth")
        instance, registry = pending.get("instance_id"), pending.get("registry_root")
        if (
            type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth
            or not isinstance(instance, str) or not isinstance(registry, str)
            or identity_state(pid, birth) != "dead"
        ):
            return False
        result = cleanup_instance(
            DaemonInstanceReceipt(instance, Path(registry)),
            terminate=False, runtime_root=root, deadline=time.monotonic() + 1,
        )
        return result.status == "settled"
    except (OSError, ValueError, TypeError, KeyError):
        log.warning("failed-launch custody remains unconfirmed", exc_info=True)
        return False


def _launch_key(root: Path) -> str:
    return os.path.normcase(str(root.absolute()))


def _remove_launch_custody(path: Path, expected: dict[str, Any]) -> None:
    if read_snapshot(path) != expected:
        raise PolicyError("maintenance launch custody changed; inspect before retry")
    path.unlink()


def _validate_launch_record(root: Path, record: dict[str, Any]) -> str:
    attempt = record.get("attempt")
    state = record.get("state")
    if (
        record.get("schema") != _LAUNCH_SCHEMA
        or type(record.get("version")) is not int or record["version"] != 1
        or record.get("root") != _launch_key(root)
        or not isinstance(state, str) or state not in {"starting", "pending", "unsettled"}
        or not isinstance(attempt, str) or len(attempt) != 32
        or any(character not in "0123456789abcdef" for character in attempt)
    ):
        raise PolicyError("invalid maintenance launch custody; inspect before retry")
    if state == "pending":
        pid, birth = record.get("pid"), record.get("birth")
        instance, registry = record.get("instance_id"), record.get("registry_root")
        if (
            type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth
            or not isinstance(instance, str) or not isinstance(registry, str)
        ):
            raise PolicyError("incomplete pending maintenance launch custody")
        try:
            DaemonInstanceReceipt(instance, Path(registry))
        except ValueError as exc:
            raise PolicyError("invalid pending maintenance instance receipt") from exc
    return attempt


def _held_launch(root: Path, attempt: str) -> _LaunchHolder | None:
    held = _launches.get(_launch_key(root))
    if held is not None and held[0] != attempt:
        raise PolicyError("maintenance launch identity changed; original custody is retained")
    return held[1] if held is not None else None


def _launch_acknowledgment(root: Path, attempt: str) -> dict[str, Any] | None:
    record = read_snapshot(state_dir(root) / "launch-acknowledgments" / f"{attempt}.json")
    if record is not None and (
        _validate_launch_record(root, record) != attempt
        or not isinstance(record.get("outcome"), str)
        or record.get("outcome") not in {"ready", "settled"}
    ):
        raise PolicyError("invalid maintenance launch acknowledgment")
    return record


def _acknowledge_launch(root: Path, record: dict[str, Any], outcome: str) -> None:
    atomic_json(
        state_dir(root) / "launch-acknowledgments" / f"{record['attempt']}.json",
        {**record, "outcome": outcome},
    )


def _acknowledged_outcome(root: Path, record: dict[str, Any]) -> str | None:
    acknowledgment = _launch_acknowledgment(root, record["attempt"])
    if acknowledgment is None:
        return None
    if {key: value for key, value in acknowledgment.items() if key != "outcome"} != record:
        raise PolicyError("maintenance launch acknowledgment does not match retained custody")
    return cast(str, acknowledgment["outcome"])


def _reconcile_held_launch(root: Path, record: dict[str, Any] | None) -> None:
    held = _launches.get(_launch_key(root))
    if held is not None and _launch_acknowledgment(root, held[0]) is not None:
        if record is not None and record.get("attempt") == held[0]:
            _acknowledged_outcome(root, record)
        _launches.pop(_launch_key(root), None)


def _settle_launch_custody(
    root: Path, pending: dict[str, Any] | None, failure: DaemonSpawnError | None,
) -> bool:
    path = state_dir(root) / LAUNCH_CUSTODY_NAME
    record = read_snapshot(path)
    _reconcile_held_launch(root, record)
    if record is None:
        return _launch_key(root) not in _launches and launch_custody_settled(root, pending, failure)
    attempt = _validate_launch_record(root, record)
    held = _held_launch(root, attempt)
    if pending is not None and any(
        pending.get(key) != record.get(key)
        for key in ("instance_id", "registry_root", "pid", "birth")
    ):
        return False
    if _acknowledged_outcome(root, record) is None:
        if not launch_custody_settled(root, record, held if held is not None else failure):
            return False
        _acknowledge_launch(root, record, "settled")
    _remove_launch_custody(path, record)
    _launches.pop(_launch_key(root), None)
    return True


def settle_launch_custody(
    root: Path, pending: dict[str, Any] | None, failure: DaemonSpawnError | None,
) -> bool:
    """Settle once under the installation's dedicated launch-admission lease."""
    try:
        with CutoverLock(state_dir(root) / "launch-transaction"):
            return _settle_launch_custody(root, pending, failure)
    except (OSError, ValueError, PolicyError, CutoverLockedError):
        log.warning("maintenance launch custody remains held", exc_info=True)
        return False


def pending_worker(root: Path) -> tuple[bool, _LaunchProcess | None]:
    """Resume readiness observation without reconstructing a process from its PID."""
    try:
        with CutoverLock(state_dir(root) / "launch-transaction"):
            if _settle_launch_custody(root, None, None):
                return False, None
            record = read_snapshot(state_dir(root) / LAUNCH_CUSTODY_NAME)
            if record is None:
                raise PolicyError("maintenance launch custody remains unsettled")
            attempt = _validate_launch_record(root, record)
            if record["state"] != "pending":
                raise PolicyError("maintenance launch cleanup remains unsettled; inspect original custody")
            held = _held_launch(root, attempt)
            child = getattr(held, "process", None) if isinstance(held, DaemonSpawnError) else held
            return True, cast(_LaunchProcess | None, child)
    except CutoverLockedError as exc:
        raise PolicyError("maintenance launch custody is busy") from exc


def confirm_launch_ready(
    root: Path, readiness: dict[str, Any], child: _LaunchProcess | None = None,
) -> bool:
    """Transfer pending custody only to the same authenticated ready process."""
    try:
        with CutoverLock(state_dir(root) / "launch-transaction"):
            path = state_dir(root) / LAUNCH_CUSTODY_NAME
            record = read_snapshot(path)
            _reconcile_held_launch(root, record)
            expected = getattr(child, "_maintenance_launch_attempt", None)
            if record is None:
                if expected is not None:
                    acknowledgment = _launch_acknowledgment(root, expected)
                    return (
                        acknowledgment is not None and acknowledgment["outcome"] == "ready"
                        and readiness.get("pid") == acknowledgment["pid"]
                        and readiness.get("birth") == acknowledgment["birth"]
                        and child is not None and child.pid == acknowledgment["pid"]
                    )
                return expected is None and _launch_key(root) not in _launches
            attempt = _validate_launch_record(root, record)
            _held_launch(root, attempt)
            outcome = _acknowledged_outcome(root, record)
            if (
                outcome == "settled" or record["state"] != "pending"
                or expected is not None and expected != attempt
                or readiness.get("pid") != record["pid"] or readiness.get("birth") != record["birth"]
                or child is None and readiness.get("running") is not True
                or child is not None and child.pid != record["pid"]
            ):
                return False
            if outcome is None:
                _acknowledge_launch(root, record, "ready")
            _remove_launch_custody(path, record)
            _launches.pop(_launch_key(root), None)
            return True
    except (OSError, ValueError, PolicyError, CutoverLockedError):
        log.warning("maintenance readiness did not settle launch custody", exc_info=True)
        return False


def _retain_launch_failure(
    root: Path, reservation: dict[str, Any], failure: DaemonSpawnError,
    published: dict[str, Any] | None = None,
) -> None:
    setattr(failure, "_maintenance_launch_attempt", reservation["attempt"])
    _launches[_launch_key(root)] = (reservation["attempt"], failure)
    path = state_dir(root) / LAUNCH_CUSTODY_NAME
    try:
        actual = read_snapshot(path)
        if actual != reservation and (published is None or actual != published):
            raise PolicyError("maintenance launch custody changed during launch")
        atomic_json(path, {**reservation, **failed_launch_custody(failure), "state": "unsettled"})
    except (OSError, PolicyError) as exc:
        failure.args = (*failure.args, f"original launch reservation retained: {exc}")


def spawn_worker(
    root: Path, *, standby: str | None = None,
) -> subprocess.Popen[bytes] | WindowsDaemonProcess:
    args = ["automatic-updates", "run", "--root", str(root)]
    if standby is not None:
        args += ["--standby", standby]
    argv = selected_command(root, args)
    environment = update_environment(root)
    path = state_dir(root) / LAUNCH_CUSTODY_NAME
    try:
        with CutoverLock(state_dir(root) / "launch-transaction"):
            if not _settle_launch_custody(root, None, None):
                raise PolicyError("maintenance launch cleanup remains unsettled; inspect original custody")
            reservation: dict[str, Any] = {
                "schema": _LAUNCH_SCHEMA, "version": 1, "root": _launch_key(root),
                "attempt": secrets.token_hex(16), "state": "starting",
                "instance_id": None, "registry_root": None, "pid": None, "birth": None,
            }
            # Incomplete failure reporting must still leave a durable launch fence.
            atomic_json(path, reservation)
            try:
                child = spawn_daemon(
                    argv, cwd=root, log_path=state_dir(root) / "worker.log",
                    env=environment, console_children=True,
                    breakaway=True, contained_fallback=False,
                    display="Manager automatic maintenance",
                    instance=DaemonInstanceSpec(
                        "worktree-manager-automatic-updates", root.absolute(), Path(__file__).resolve(),
                    ),
                )
            except BaseException as exc:
                refused = (
                    getattr(exc, "process_created", None) is False
                    and getattr(exc, "cleanup_confirmed", None) is True
                )
                if refused:
                    _acknowledge_launch(root, reservation, "settled")
                    _remove_launch_custody(path, reservation)
                elif isinstance(exc, DaemonSpawnError):
                    _retain_launch_failure(root, reservation, exc)
                raise
            identity = None
            published = None
            try:
                identity = created_process_identity(child)
                receipt = getattr(child, "instance_receipt", None)
                if identity is None or not isinstance(receipt, DaemonInstanceReceipt):
                    raise PolicyError("maintenance launch has incomplete native or instance identity")
                published = {
                    **reservation, "state": "pending", "pid": identity[0], "birth": identity[1],
                    "instance_id": receipt.instance_id, "registry_root": str(receipt.registry_root),
                }
                setattr(child, "_maintenance_launch_attempt", reservation["attempt"])
                _launches[_launch_key(root)] = (reservation["attempt"], child)
                atomic_json(path, published)
            except (OSError, ValueError, PolicyError) as exc:
                failure = DaemonSpawnError(
                    "maintenance launch returned but pending custody publication is unconfirmed",
                    cleanup_confirmed=False, process_created=True, process_identity=identity,
                )
                setattr(failure, "process", child)
                setattr(failure, "instance_receipt", getattr(child, "instance_receipt", None))
                _retain_launch_failure(root, reservation, failure, published)
                raise failure from exc
            return child
    except CutoverLockedError as exc:
        raise PolicyError("maintenance launch custody is busy") from exc


def ensure_worker(root: Path, *, timeout: float = 15.0) -> dict[str, Any]:
    from .automatic_updates_autostart import activate_autostart, inspect_autostart
    from .automatic_updates_policy import load_policy

    owner = load_policy(root).owner
    if owner != "manager":
        return {"running": False, "state": owner}
    registration = inspect_autostart(root)
    status = worker_status(root)
    if registration.get("activation") == "blocked":
        return {
            **status, "activation": "blocked", "state": "blocked",
            "reason": registration.get("blockers"),
        }
    if status["running"]:
        if (
            os.name != "nt" and registration.get("registered") is True
            and registration.get("service_active") is not True
        ):
            return {
                **status, "activation": "blocked",
                "reason": "live worker is outside the registered native unit; drain/handover is required",
            }
        if not confirm_launch_ready(root, status):
            return {**status, "activation": "blocked", "reason": "maintenance launch custody remains unsettled"}
        return status
    pending, launcher = pending_worker(root)
    if not pending and os.name != "nt" and registration.get("registered") is True:
        activation = activate_autostart(root)
        if activation.get("activation") == "blocked":
            return {"running": False, "state": "blocked", "reason": activation.get("blockers")}
    elif not pending:
        launcher = spawn_worker(root)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = worker_status(root)
        if status["running"]:
            if not confirm_launch_ready(root, status, launcher):
                return {**status, "activation": "blocked", "reason": "maintenance launch custody remains unsettled"}
            return status
        if launcher is not None and launcher.poll() is not None:
            raise PolicyError(f"maintenance launcher exited {launcher.returncode}; see worker.log")
        time.sleep(0.1)
    return {
        "running": False, "state": "activation-pending",
        "reason": "worker readiness was not observed; inspect startup state and worker.log",
    }


def child_kwargs() -> ChildOptions:
    return cast(ChildOptions, no_window_kwargs())
