"""Native-generation-fenced I/O for the supervisor's optional progress record."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import TimeoutError as _FUTURE_TIMEOUT
from contextlib import contextmanager
import json
import logging
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

from .windows_replace_retry import replace_with_retry

log = logging.getLogger("agent-dispatch.supervisor-daemon")

_STATUS_WRITE_LOCK = threading.Lock()
_STATUS_PROCESS_START_LOCK = threading.Lock()
_STATUS_PROCESS_START_PID: int | None = None
_STATUS_PROCESS_START_PROVIDER: Callable[[int], str | None] | None = None
_STATUS_PROCESS_START_TOKEN: str | None = None
_PENDING_HANDOFF_PHASE_CLEARS: set[tuple[str, int, str]] = set()
_STATUS_READ_ATTEMPTS = 3
_WITHDRAWING_PUBLISH_ATTEMPTS = 3
_STATUS_REPLACE_ATTEMPTS = 8
_STATUS_REPLACE_BACKOFF_SECONDS = 0.025


def _status_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _handoff_clear_key(
    path: Path, pid: int, start_token: str | None,
) -> tuple[str, int, str] | None:
    if not isinstance(start_token, str) or not start_token:
        return None
    return (_status_path_key(path), pid, start_token)


def _read_status_with_retry(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read status with bounded retry on transient Windows read contention."""
    previous: dict[str, Any] | None = None
    error: str | None = None
    for attempt in range(_STATUS_READ_ATTEMPTS):
        previous, error = read_status(path)
        if error != "status-read-unavailable":
            break
        if attempt < _STATUS_READ_ATTEMPTS - 1:
            time.sleep(_STATUS_REPLACE_BACKOFF_SECONDS)
    return previous, error


def _atomic_write_text(path: Path, text: str, *, pid: int) -> None:
    """Write ``text`` via a same-directory temp file and Windows-safe atomic replace."""
    temporary = path.with_suffix(f".{pid}.tmp")
    created = False
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            created = True
            stream.write(text)
        replace_with_retry(
            temporary,
            path,
            attempts=_STATUS_REPLACE_ATTEMPTS,
            backoff_seconds=_STATUS_REPLACE_BACKOFF_SECONDS,
        )
        created = False
    finally:
        if created:
            temporary.unlink(missing_ok=True)


@contextmanager
def serialized_status_write() -> Iterator[None]:
    """Serialize short, same-process status-file read/replace operations."""
    with _STATUS_WRITE_LOCK:
        yield


def publish_prepared_status(path: Path, document: dict[str, Any]) -> tuple[str, str]:
    from contextlib import suppress
    from tempfile import NamedTemporaryFile
    from agent_procutil._daemon_instance_identity import delete_owned_file, path_identity

    pending: Path | None = None
    identity: tuple[str, str] | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.stem + ".", suffix=".pending",
            delete=False,
        ) as stream:
            pending = Path(stream.name)
            identity = path_identity(pending)
            json.dump(document, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            raise RuntimeError("supervisor preparation already has a publisher")
        os.rename(pending, path)
        pending = None
        return identity
    finally:
        if pending is not None and identity is not None:
            with suppress(FileNotFoundError):
                delete_owned_file(pending, identity)


def write_runtime_status(
    scope: str, summary: Any, *, cycle_id: int | None = None,
    started_at: float | None = None,
) -> None:
    from . import __version__

    if (cycle_id is None) != (started_at is None):
        raise RuntimeError("supervisor completion cycle metadata is incomplete")
    path = runtime_status_path(scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    token = status_process_start_token(pid)
    clear_key = _handoff_clear_key(path, pid, token)
    with serialized_status_write():
        previous, error = _read_status_with_retry(path)
        if error is not None:
            raise RuntimeError("supervisor completion status is unavailable")
        prev_gen = (previous or {}).get("generation")
        if (
            previous is None
            or not isinstance(prev_gen, dict)
            or prev_gen.get("pid") != pid
        ):
            raise RuntimeError("supervisor completion status requires matching cycle-start")
        clear_pending = clear_key is not None and clear_key in _PENDING_HANDOFF_PHASE_CLEARS
        published_cycle_id = (
            cycle_id if cycle_id is not None else previous.get("cycle_id")
        )
        published_started_at = (
            started_at if started_at is not None else previous.get("cycle_started_at")
        )
        payload = {
            "runtime_version": __version__,
            "updated_at": getattr(summary, "completed_at", time.time()),
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "cycle_started_at": published_started_at,
            "cycle_id": published_cycle_id,
            "generation": prev_gen,
            "progress": getattr(summary, "progress", None),
            "running": summary.running,
            "backing_off": summary.backing_off,
            "dead": getattr(summary, "dead", []),
        }
        for key in ("owner", "lane_readiness", "profile_binding"):
            if key in previous:
                payload[key] = previous[key]
        if (
            not clear_pending
            and "handoff_phase" in previous
            and prev_gen.get("start_token") == token
        ):
            payload["handoff_phase"] = previous["handoff_phase"]
        payload["completed_cycle"] = {
            "cycle_id": published_cycle_id, "started_at": published_started_at,
            "completed_at": payload["updated_at"], "generation": payload["generation"],
            "runtime_version": __version__,
        }
        _atomic_write_text(path, json.dumps(payload), pid=pid)
        if clear_pending and clear_key is not None:
            _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)


def write_handoff_phase(scope: str, handoff_phase: str | None) -> bool:
    """Tag or clear ``handoff_phase`` on this process's own live status record.

    Returns ``True`` when the status record reflects ``handoff_phase`` (or when
    clearing and no live own-generation record exists), and ``False`` when the
    marker could not be published on this process's own live record.
    """
    path = runtime_status_path(scope)
    pid = os.getpid()
    token = status_process_start_token(pid)
    clear_key = _handoff_clear_key(path, pid, token)
    if clear_key is None:
        return False
    with serialized_status_write():
        if handoff_phase is None:
            _PENDING_HANDOFF_PHASE_CLEARS.add(clear_key)
        else:
            _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)
        previous, error = _read_status_with_retry(path)
        if error is not None:
            return False
        if not isinstance(previous, dict):
            if handoff_phase is None:
                _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)
                return True
            return False
        generation = previous.get("generation")
        if (
            not isinstance(generation, dict)
            or generation.get("pid") != pid
            or generation.get("start_token") != token
        ):
            if handoff_phase is None:
                _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)
                return True
            return False
        if handoff_phase is None:
            if "handoff_phase" not in previous:
                _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)
                return True
            payload = {k: v for k, v in previous.items() if k != "handoff_phase"}
        else:
            if previous.get("handoff_phase") == handoff_phase:
                return True
            payload = {**previous, "handoff_phase": handoff_phase}
        _atomic_write_text(path, json.dumps(payload), pid=pid)
        if handoff_phase is None:
            _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)
        return True


def publish_handoff_phase(daemon: Any, phase_value: str | None) -> None:
    """Queue a best-effort ``handoff_phase`` update off the master loop."""
    from .supervisor_registration import supervisor_lease_scope

    scope = supervisor_lease_scope(daemon.machine, daemon.env)
    queue_fn = getattr(daemon, "queue_handoff_phase", None)
    if callable(queue_fn):
        queue_fn(phase_value, lambda value: write_handoff_phase(scope, value))
        return
    try:
        write_handoff_phase(scope, phase_value)
    except (OSError, RuntimeError, ValueError):
        pass


def target_slot_version(root: Path, target: Any) -> str | None:
    """Return the slot version name if ``target`` lives under ``<root>/versions/<version>/...``."""
    if not isinstance(target, (str, Path)):
        return None
    try:
        versions_parts = Path(root).absolute().parts + ("versions",)
        target_parts = Path(target).absolute().parts
    except (OSError, ValueError):
        return None
    if len(target_parts) <= len(versions_parts):
        return None
    if tuple(os.path.normcase(p) for p in target_parts[: len(versions_parts)]) != tuple(
        os.path.normcase(p) for p in versions_parts
    ):
        return None
    return target_parts[len(versions_parts)]


def handoff_selection_current(
    daemon: Any, root: Path, expected_version: str | None, target: Any,
) -> bool:
    """True when the resolved target slot version and incoming profile still match disk."""
    from .self_update import read_current_version
    from .supervisor_source import _profile_current

    slot_version = target_slot_version(root, target)
    version_to_match = slot_version if slot_version is not None else expected_version
    if read_current_version(root) != version_to_match:
        return False
    binding = getattr(daemon, "_master_profile", None)
    if binding is not None and not _profile_current(binding.preparation(incoming=True)):
        return False
    return True


def settle_withdrawing_phase(
    daemon: Any, *, timeout: float, native_restart: bool,
) -> bool:
    """Publish ``handoff_phase='withdrawing'`` before non-profiled shutdown.

    For native/systemd restarts, queue non-blockingly so a stalled optional
    progress write holding the status lock cannot defer the bounded exit that
    triggers the service manager's restart. For detached successors, wait up to
    ``timeout`` for the status worker to settle (with bounded retry on read or
    replace failures); if the worker stalls past ``timeout``, queue a clear on
    the same worker and return ``False`` so the incumbent retains the singleton.
    """
    from .supervisor_lifecycle import daemon_audit
    from .supervisor_registration import supervisor_lease_scope

    if native_restart:
        publish_handoff_phase(daemon, "withdrawing")
        return True

    scope = supervisor_lease_scope(daemon.machine, daemon.env)
    queue_fn = getattr(daemon, "queue_handoff_phase", None)
    deadline = time.monotonic() + max(0.0, float(timeout))
    published = False

    for attempt in range(_WITHDRAWING_PUBLISH_ATTEMPTS):
        outcome: list[bool] = []

        def _write(value: str | None) -> None:
            try:
                ok = write_handoff_phase(scope, value)
            except (OSError, RuntimeError, ValueError):
                outcome.append(False)
                raise
            outcome.append(ok)

        if callable(queue_fn):
            queue_fn("withdrawing", _write)
            future = getattr(daemon, "_cycle_status_future", None)
            if future is not None:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    future.result(timeout=remaining)
                except (_FUTURE_TIMEOUT, Exception):
                    pass
                if not future.done():
                    publish_handoff_phase(daemon, None)
                    return False
        else:
            try:
                outcome.append(write_handoff_phase(scope, "withdrawing"))
            except (OSError, RuntimeError, ValueError):
                outcome.append(False)

        if outcome and outcome[-1]:
            published = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        if attempt < _WITHDRAWING_PUBLISH_ATTEMPTS - 1:
            time.sleep(min(_STATUS_REPLACE_BACKOFF_SECONDS, remaining))

    if not published:
        daemon_audit(
            daemon, "handoff", "withdrawing-publication-unconfirmed", outcome="warn",
        )
        log.warning(
            "supervisor self-update: withdrawing handoff_phase publication "
            "unconfirmed after %d attempts; proceeding with handoff",
            _WITHDRAWING_PUBLISH_ATTEMPTS,
        )
    return True


def prepare_non_profiled_handoff(
    daemon: Any,
    *,
    root: Path,
    selected: str | None,
    target: Any,
    timeout: float,
    native_restart: bool,
) -> bool:
    """Publish withdrawing and recheck inhibition/selection before non-profiled shutdown."""
    from .action_controls import action_inhibited
    from .supervisor_lifecycle import daemon_audit

    if not native_restart and not handoff_selection_current(daemon, root, selected, target):
        return False
    if not settle_withdrawing_phase(daemon, timeout=timeout, native_restart=native_restart):
        daemon_audit(daemon, "handoff", "status-publication-pending", outcome="deferred")
        log.warning(
            "supervisor self-update deferred: handoff phase publication "
            "still owns its generation; retaining singleton"
        )
        return False
    if action_inhibited("supervisor-self-update", logger=log, root=root, automatic=True):
        publish_handoff_phase(daemon, None)
        return False
    if not native_restart and not handoff_selection_current(daemon, root, selected, target):
        publish_handoff_phase(daemon, None)
        return False
    return True


def _observe_profiled_withdrawing_outcome(state: dict[str, Any]) -> bool:
    """Return True when a prior async withdrawing write is still in flight."""
    outcome = state.get("withdrawing_outcome")
    future = state.get("withdrawing_future")
    if isinstance(outcome, list) and outcome:
        if outcome[-1]:
            state["withdrawing_published"] = True
        state.pop("withdrawing_future", None)
        state.pop("withdrawing_outcome", None)
        return False
    if future is not None:
        if not future.done():
            return True
        state.pop("withdrawing_future", None)
        state.pop("withdrawing_outcome", None)
    return False


def queue_profiled_withdrawing_phase(daemon: Any, state: dict[str, Any]) -> None:
    """Queue and confirm ``handoff_phase='withdrawing'`` across non-blocking ticks."""
    from .supervisor_lifecycle import daemon_audit
    from .supervisor_registration import supervisor_lease_scope

    if state.get("withdrawing_published") or state.get("withdrawing_exhausted"):
        return
    if _observe_profiled_withdrawing_outcome(state) or state.get("withdrawing_published"):
        return
    attempts = int(state.get("withdrawing_attempts", 0))
    if attempts >= _WITHDRAWING_PUBLISH_ATTEMPTS:
        state["withdrawing_exhausted"] = True
        daemon_audit(
            daemon, "handoff", "withdrawing-publication-unconfirmed", outcome="warn",
        )
        log.warning(
            "supervisor self-update: withdrawing handoff_phase publication "
            "unconfirmed after %d attempts; proceeding with handoff",
            _WITHDRAWING_PUBLISH_ATTEMPTS,
        )
        return
    scope = supervisor_lease_scope(daemon.machine, daemon.env)
    next_outcome: list[bool] = []

    def _write(value: str | None) -> None:
        try:
            ok = write_handoff_phase(scope, value)
        except (OSError, RuntimeError, ValueError):
            next_outcome.append(False)
            raise
        next_outcome.append(ok)

    state["withdrawing_attempts"] = attempts + 1
    state["withdrawing_attempted"] = True
    state["withdrawing_outcome"] = next_outcome
    queue_fn = getattr(daemon, "queue_handoff_phase", None)
    if callable(queue_fn):
        queue_fn("withdrawing", _write)
        state["withdrawing_future"] = getattr(daemon, "_cycle_status_future", None)
        return
    try:
        next_outcome.append(write_handoff_phase(scope, "withdrawing"))
    except (OSError, RuntimeError, ValueError):
        next_outcome.append(False)
    if next_outcome and next_outcome[-1]:
        state["withdrawing_published"] = True
        state.pop("withdrawing_outcome", None)


def settle_profiled_withdrawing_phase(
    daemon: Any, state: dict[str, Any], *, timeout: float,
) -> bool:
    """Ensure ``handoff_phase='withdrawing'`` settled before profiled shutdown."""
    _observe_profiled_withdrawing_outcome(state)
    if state.get("withdrawing_published"):
        return True
    state["withdrawing_attempted"] = True
    if not settle_withdrawing_phase(daemon, timeout=timeout, native_restart=False):
        return False
    state["withdrawing_published"] = True
    state.pop("withdrawing_future", None)
    state.pop("withdrawing_outcome", None)
    return True


def clear_profiled_withdrawing_phase(daemon: Any, state: dict[str, Any]) -> None:
    """Clear any published or attempted profiled withdrawing marker on rollback."""
    published = state.pop("withdrawing_published", False)
    attempted = state.pop("withdrawing_attempted", False)
    state.pop("withdrawing_exhausted", None)
    state.pop("withdrawing_attempts", None)
    state.pop("withdrawing_future", None)
    state.pop("withdrawing_outcome", None)
    if published or attempted:
        publish_handoff_phase(daemon, None)


def unconfirmed_readiness_detail(
    *,
    elapsed: float,
    lock: Path,
    status: dict[str, Any] | None,
    child: Any,
    read_prepared_pid: Callable[[], int | None],
) -> str:
    from .single_instance import is_locked, read_holder_pid

    locked = is_locked(lock)
    holder_pid = read_holder_pid(lock) if locked else None
    status_version = status.get("runtime_version") if isinstance(status, dict) else None
    cycle_state = status.get("cycle_state") if isinstance(status, dict) else None
    try:
        prepared_pid = read_prepared_pid()
    except Exception:
        prepared_pid = None
    candidate_pid = getattr(child, "pid", None) if child is not None else None
    candidate_exit = child.poll() if child is not None else None
    handoff_phase = status.get("handoff_phase") if isinstance(status, dict) else None
    handoff_suffix = f", handoff_phase={handoff_phase}" if isinstance(handoff_phase, str) else ""
    return (
        f"elapsed={elapsed:.1f}s, locked={locked}, holder_pid={holder_pid}, "
        f"status_version={status_version}, cycle_state={cycle_state}, "
        f"prepared_pid={prepared_pid}, candidate_pid={candidate_pid}, "
        f"candidate_exit={candidate_exit}{handoff_suffix}"
    )


def status_process_start_token(pid: int) -> str | None:
    from .companion import process_start_token

    if pid != os.getpid():
        return process_start_token(pid)
    global _STATUS_PROCESS_START_PID, _STATUS_PROCESS_START_PROVIDER, _STATUS_PROCESS_START_TOKEN
    with _STATUS_PROCESS_START_LOCK:
        if (
            _STATUS_PROCESS_START_PID == pid
            and _STATUS_PROCESS_START_PROVIDER is process_start_token
            and _STATUS_PROCESS_START_TOKEN is not None
        ):
            return _STATUS_PROCESS_START_TOKEN
        token = process_start_token(pid)
        if isinstance(token, str) and token:
            _STATUS_PROCESS_START_PID = pid
            _STATUS_PROCESS_START_PROVIDER = process_start_token
            _STATUS_PROCESS_START_TOKEN = token
        else:
            _STATUS_PROCESS_START_PID = None
            _STATUS_PROCESS_START_PROVIDER = None
            _STATUS_PROCESS_START_TOKEN = None
        return token


def write_cycle_start(
    path: Path, cycle_id: int, started_at: float, *,
    runtime_version: str, pid: int, start_token: str | None,
    authority_target: str | None = None, readiness_identity: str | None = None,
    first_cycle_failed: bool = False, profile_binding: dict[str, str] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    generation = {"pid": pid, "start_token": start_token}
    clear_key = _handoff_clear_key(path, pid, start_token)
    with serialized_status_write():
        previous, err = _read_status_with_retry(path)
        if err == "status-read-unavailable":
            raise RuntimeError("supervisor cycle-start status is unavailable")
        clear_pending = clear_key is not None and clear_key in _PENDING_HANDOFF_PHASE_CLEARS
        payload = dict(previous or {})
        payload["cycle_started_at"] = started_at
        payload["cycle_id"] = cycle_id
        payload["cycle_state"] = "running"
        payload["runtime_version"] = runtime_version
        payload["generation"] = generation
        payload["progress"] = {"phase": "starting", "observed_at": started_at, "cycle_id": cycle_id}
        if authority_target is not None:
            payload["owner"] = {"pid": pid, "authority_target": authority_target}
        if readiness_identity is not None:
            from .supervisor_lane_status import CAPABILITY

            payload["lane_readiness"] = {
                "capability": CAPABILITY, "settings_identity": readiness_identity,
            }
        else:
            payload.pop("lane_readiness", None)
        if profile_binding is None:
            payload.pop("profile_binding", None)
        else:
            payload["profile_binding"] = dict(profile_binding)
        generation_changed = any((previous or {}).get(key) != payload.get(key) for key in (
            "generation", "runtime_version", "lane_readiness", "profile_binding",
        ))
        if generation_changed:
            payload["updated_at"] = None
            payload.pop("completed_cycle", None)
            payload.pop("handoff_phase", None)
            payload["first_cycle_failed"] = first_cycle_failed
        else:
            payload["updated_at"] = (previous or {}).get("updated_at")
            if clear_pending:
                payload.pop("handoff_phase", None)
            if first_cycle_failed:
                payload["first_cycle_failed"] = True
            elif type(payload.get("first_cycle_failed")) is not bool:
                payload["first_cycle_failed"] = "completed_cycle" not in payload
        _atomic_write_text(path, json.dumps(payload), pid=pid)
        if clear_pending and clear_key is not None:
            _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)


def completed_cycle_ready(payload: dict[str, Any]) -> bool:
    if "completed_cycle" not in payload and (
        payload.get("cycle_state") in {"running", "failed"}
        or payload.get("first_cycle_failed") is True
    ):
        return False
    cycle_value = payload.get("completed_cycle")
    if "completed_cycle" not in payload:
        cycle_data: dict[str, Any] = {
            "cycle_id": payload.get("cycle_id"), "started_at": payload.get("cycle_started_at"),
            "completed_at": payload.get("updated_at"),
        }
    elif not isinstance(cycle_value, dict):
        return False
    else:
        cycle_data = cast(dict[str, Any], cycle_value)
        if (
            cycle_data.get("generation") != payload.get("generation")
            or cycle_data.get("runtime_version") != payload.get("runtime_version")
        ):
            return False
    if "completed_cycle" in payload:
        current_cycle_id = payload.get("cycle_id")
        completed_cycle_id = cycle_data.get("cycle_id")
        updated_at = payload.get("updated_at")
        if (
            type(current_cycle_id) is not int or type(completed_cycle_id) is not int
            or current_cycle_id < completed_cycle_id
            or (
                updated_at is not None and (
                    not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool)
                    or not math.isfinite(updated_at)
                )
            )
        ):
            return False
    started, completed = cycle_data.get("started_at"), cycle_data.get("completed_at")
    return (
        type(cycle_data.get("cycle_id")) is int and cycle_data["cycle_id"] > 0
        and isinstance(started, (int, float)) and not isinstance(started, bool)
        and isinstance(completed, (int, float)) and not isinstance(completed, bool)
        and math.isfinite(started) and math.isfinite(completed)
        and started <= completed <= time.time()
    )


def first_cycle_pending(payload: dict[str, Any]) -> bool:
    if (
        "completed_cycle" in payload
        or payload.get("cycle_state") != "running"
        or payload.get("first_cycle_failed") is not False
        or "updated_at" not in payload
    ):
        return False
    cycle_id = payload.get("cycle_id")
    started = payload.get("cycle_started_at")
    progress = payload.get("progress")
    if (
        isinstance(progress, dict)
        and type(progress.get("cycle_id")) is int
        and progress.get("cycle_id") == cycle_id
        and progress.get("generation") == payload.get("generation")
        and progress.get("phase") == "failed"
    ):
        return False
    return (
        type(cycle_id) is int and cycle_id > 0
        and isinstance(started, (int, float)) and not isinstance(started, bool)
        and math.isfinite(started)
        and started <= time.time()
        and payload["updated_at"] is None
    )


def matches_requested_profile(
    status: dict[str, Any],
    expected_binding: dict[str, str] | None,
    expected_settings: dict[str, Any],
    pid: int,
    read_prepared_for_pid: Callable[[], dict[str, Any] | None],
) -> bool:
    """True when an observed lock-holding owner matches the requested profile/plan."""
    if expected_binding is None:
        return True
    status_binding = status.get("profile_binding")
    if status_binding is not None:
        return bool(status_binding == expected_binding)
    prepared = read_prepared_for_pid()
    if prepared is None:
        return False
    generation = prepared.get("generation")
    return bool(
        isinstance(generation, dict)
        and generation.get("pid") == pid
        and prepared.get("settings") == expected_settings
    )


def matches_lock_owner(
    status: dict[str, Any] | None,
    *,
    current_owner: bool,
    pid: int,
    start_token: str,
    expected_binding: dict[str, str] | None,
    expected_settings: dict[str, Any],
    read_prepared_for_pid: Callable[[], dict[str, Any] | None],
) -> bool:
    """True when a live lock-holding PID matches the requested supervisor plan."""
    if current_owner and isinstance(status, dict):
        return matches_requested_profile(
            status, expected_binding, expected_settings, pid, read_prepared_for_pid,
        )
    prepared = read_prepared_for_pid()
    if not isinstance(prepared, dict):
        return False
    generation = prepared.get("generation")
    if not isinstance(generation, dict) or generation.get("pid") != pid:
        return False
    recorded_token = generation.get("start_token")
    if recorded_token is not None and recorded_token != start_token:
        return False
    if prepared.get("settings") != expected_settings:
        return False
    if (
        expected_binding is not None
        and "profile_binding" in prepared
        and prepared["profile_binding"] != expected_binding
    ):
        return False
    return True


class OwnerSettleTracker:
    """Rate-limited, one-time settle-grace gate with separate pre-status and status caches."""

    def __init__(self, *, pre_status_probe_interval_s: float) -> None:
        self._interval_s = pre_status_probe_interval_s
        self.owner_observed_at: float | None = None
        self.withdrawing_predecessor_observed: bool = False
        self._checked_status_owner: tuple[int, str] | None = None
        self._checked_pre_status_owner: tuple[int, str] | None = None
        self._checked_pre_status_pid: int | None = None
        self._checked_withdrawing_predecessor: tuple[int, str] | None = None
        self._next_pre_status_probe: float = 0.0

    def observe_withdrawing_predecessor(
        self,
        *,
        holder_pid: int | None,
        status: dict[str, Any] | None,
        get_start_token: Callable[[int], str | None],
    ) -> bool:
        """One-time, identity-verified gate for an actively withdrawing lock holder."""
        if self.withdrawing_predecessor_observed:
            return True
        if (
            holder_pid is None
            or not isinstance(status, dict)
            or status.get("handoff_phase") != "withdrawing"
        ):
            return False
        generation = status.get("generation")
        if not isinstance(generation, dict) or generation.get("pid") != holder_pid:
            return False
        recorded_token = generation.get("start_token")
        if not isinstance(recorded_token, str) or not recorded_token:
            return False
        key = (holder_pid, recorded_token)
        if self._checked_withdrawing_predecessor == key:
            return False
        self._checked_withdrawing_predecessor = key
        if get_start_token(holder_pid) == recorded_token:
            self.withdrawing_predecessor_observed = True
            return True
        return False

    def apply_grace(
        self,
        *,
        deadline: float,
        started: float,
        observed_at: float | None,
        holder_pid: int | None,
        status: dict[str, Any] | None,
        get_start_token: Callable[[int], str | None],
        settle_grace_s: float,
        withdrawing_timeout_s: float,
    ) -> float:
        if observed_at is not None:
            return max(deadline, observed_at + settle_grace_s)
        if self.observe_withdrawing_predecessor(
            holder_pid=holder_pid, status=status, get_start_token=get_start_token,
        ):
            return max(deadline, started + withdrawing_timeout_s)
        return deadline

    def observe(
        self,
        *,
        now: float,
        holder_pid: int | None,
        status: dict[str, Any] | None,
        runtime_version: str,
        expected_binding: dict[str, str] | None,
        expected_settings: dict[str, Any],
        get_start_token: Callable[[int], str | None],
        read_prepared_for_pid: Callable[[int], dict[str, Any] | None],
    ) -> tuple[bool, float | None]:
        """Return ``(current_owner, newly_observed_at)`` while rate-limiting pre-status probes."""
        if type(holder_pid) is not int or holder_pid <= 0:
            return False, None
        generation = status.get("generation") if isinstance(status, dict) else None
        status_matches_holder = (
            isinstance(status, dict)
            and isinstance(generation, dict)
            and generation.get("pid") == holder_pid
            and status.get("runtime_version") == runtime_version
        )
        birth: str | None = None
        if status_matches_holder:
            assert isinstance(status, dict) and isinstance(generation, dict)
            birth = get_start_token(holder_pid)
            current_owner = bool(birth) and generation.get("start_token") == birth
            if current_owner:
                if (
                    self.owner_observed_at is None
                    and isinstance(birth, str)
                    and self._checked_status_owner != (holder_pid, birth)
                ):
                    self._checked_status_owner = (holder_pid, birth)
                    if matches_requested_profile(
                        status, expected_binding, expected_settings,
                        holder_pid, lambda: read_prepared_for_pid(holder_pid),
                    ):
                        self.owner_observed_at = now
                        return True, now
                return True, None
        if self.owner_observed_at is not None:
            return False, None
        if holder_pid == self._checked_pre_status_pid and now < self._next_pre_status_probe:
            return False, None
        if birth is None:
            birth = get_start_token(holder_pid)
        self._checked_pre_status_pid = holder_pid
        self._next_pre_status_probe = now + self._interval_s
        if not isinstance(birth, str) or not birth:
            return False, None
        if self._checked_pre_status_owner == (holder_pid, birth):
            return False, None
        self._checked_pre_status_owner = (holder_pid, birth)
        if matches_lock_owner(
            None, current_owner=False, pid=holder_pid, start_token=birth,
            expected_binding=expected_binding, expected_settings=expected_settings,
            read_prepared_for_pid=lambda: read_prepared_for_pid(holder_pid),
        ):
            self.owner_observed_at = now
            return False, now
        return False, None


def write_cycle_failure(
    scope: str, expected_cycle_id: int, *, start_token: str | None = None,
) -> None:
    path = runtime_status_path(scope)
    pid = os.getpid()
    if start_token is None:
        from .companion import process_start_token

        start_token = process_start_token(pid)
    clear_key = _handoff_clear_key(path, pid, start_token)
    with serialized_status_write():
        payload, error = _read_status_with_retry(path)
        if error is not None or payload is None:
            raise RuntimeError("supervisor failure status is unavailable")
        generation = payload.get("generation")
        if (
            not isinstance(generation, dict)
            or generation.get("pid") != pid
            or not isinstance(start_token, str) or not start_token
            or generation.get("start_token") != start_token
        ):
            raise RuntimeError("supervisor progress generation is superseded")
        cycle_id = payload.get("cycle_id")
        if type(cycle_id) is not int or cycle_id <= 0:
            raise RuntimeError("supervisor progress cycle is unavailable")
        if type(expected_cycle_id) is not int or cycle_id != expected_cycle_id:
            raise RuntimeError("supervisor progress cycle is superseded")
        clear_pending = clear_key is not None and clear_key in _PENDING_HANDOFF_PHASE_CLEARS
        if clear_pending:
            payload.pop("handoff_phase", None)
        payload["cycle_state"] = "failed"
        payload["first_cycle_failed"] = "completed_cycle" not in payload
        _atomic_write_text(path, json.dumps(payload, allow_nan=False), pid=pid)
        if clear_pending and clear_key is not None:
            _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)


def runtime_status_path(scope: str, *, directory: Path | None = None) -> Path:
    from .config import run_dir
    from .single_instance import lock_path_for

    return lock_path_for(run_dir() if directory is None else directory, scope).with_suffix(".status.json")


def _read_text_shared(path: Path) -> str:
    """Read UTF-8 text while permitting concurrent Windows atomic replacement."""
    if sys.platform != "win32":
        return path.read_text(encoding="utf-8")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # GENERIC_READ (0x80000000), FILE_SHARE_READ|WRITE|DELETE (7), OPEN_EXISTING (3), NORMAL (0x80)
    handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    invalid = ctypes.c_void_p(-1).value
    if handle is None or handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        return stream.read().decode("utf-8")


def read_status(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(_read_text_shared(path))
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "status-read-unavailable"
    except ValueError:
        return None, "status-json-invalid"
    if not isinstance(payload, dict):
        return None, "status-object-required"
    return cast(dict[str, Any], payload), None


def write_progress(
    path: Path, progress: dict[str, Any], *, pid: int, start_token: str | None,
) -> None:
    clear_key = _handoff_clear_key(path, pid, start_token)
    with serialized_status_write():
        payload, error = _read_status_with_retry(path)
        if error is not None or payload is None:
            raise RuntimeError("supervisor progress snapshot is unavailable")
        if payload.get("cycle_id") != progress.get("cycle_id"):
            raise RuntimeError("supervisor progress cycle is superseded")
        generation = payload.get("generation")
        if (
            not isinstance(generation, dict) or generation.get("pid") != pid
            or not isinstance(start_token, str) or not start_token
            or generation.get("start_token") != start_token
        ):
            raise RuntimeError("supervisor progress generation is superseded")
        clear_pending = clear_key is not None and clear_key in _PENDING_HANDOFF_PHASE_CLEARS
        if clear_pending:
            payload.pop("handoff_phase", None)
        payload["progress"] = {**progress, "generation": generation}
        _atomic_write_text(path, json.dumps(payload), pid=pid)
        if clear_pending and clear_key is not None:
            _PENDING_HANDOFF_PHASE_CLEARS.discard(clear_key)
