"""Cold-body resume execution, failure rollback, and stranded-resume self-repair.

Extracted out of :mod:`agent_dispatch.supervisor` (module-size discipline) as
its own coherent responsibility, mirroring :mod:`agent_dispatch.spawn_cold_recovery`
and :mod:`agent_dispatch.idle_confirm`.

Closes the permanent-deadlock window where :meth:`Supervisor.release_resumed_cold_tasks`
marked a ``COLD`` reservation ``SPAWNED (startup_complete=False)`` before calling
``local_resume_fn`` and then left it stranded in ``SPAWNED (startup_complete=False)``
forever whenever ``local_resume_fn`` failed, raised, or the supervisor restarted
mid-resume. Both immediate rollback (when the local body is confirmed ``GONE``
after a failed resume) and stale stranded-resume self-repair (after
``reserving_timeout``, never interfering with an active in-flight resume) are
handled here while preserving all startup-completion and cooling guards.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .admission_holds import supervisor_resume_inhibited
from .client_errors import DispatchError
from .config import default_db_path
from .queue_records import SpawnState, Status
from .spawn_factories import _parse_local_body_handle, _target_directory_missing
from .windows_replace_retry import replace_with_retry

log = logging.getLogger("agent-dispatch.supervisor")

_CONCLUSION_COMPLETE = "complete"
_COLD_RESUME_RETRY_SECONDS = 300
_MAX_STRANDED_REPAIRS_PER_CYCLE = 10
_MAX_STRANDED_INSPECTIONS_PER_CYCLE = 25
_MAX_STRANDED_SWEEP_SECONDS = 10.0
_COLD_RESUME_KEY_RETENTION_SECONDS = 7 * 86_400


def _cold_resume_prompt(task_id: str) -> str:
    return (
        f"Task {task_id} has new durable steering. Resume this same "
        "task and ACP conversation, run `agent-dispatch steer take "
        f"{task_id} --all`, and continue from the recorded progress. "
        "Do not create a replacement task or worktree."
    )


def _cold_resume_idempotency_key(reservation_key: str, task: dict[str, Any]) -> str:
    """Deterministic key scoped to this reservation and ``(generation, suspended_at)`` cycle."""
    basis = json.dumps(
        [reservation_key, task.get("generation"), task.get("suspended_at")],
        separators=(",", ":"),
    )
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    return f"cold-resume:{digest}"


def _cold_resume_keys_dir(supervisor: Any) -> Path:
    queue_obj = getattr(supervisor.client, "_q", None)
    db_path = getattr(queue_obj, "db_path", None)
    base = Path(db_path).parent if db_path is not None else default_db_path().parent
    return base / "cold-resume-keys"


def _cold_resume_key_path(supervisor: Any, reservation_key: str, revision: int) -> Path:
    digest = hashlib.sha256(f"{reservation_key}:{revision}".encode("utf-8")).hexdigest()[:32]
    return _cold_resume_keys_dir(supervisor) / f"{digest}.json"


def _verify_cold_resume_keys_writable(supervisor: Any) -> bool:
    """Verify marker directory writability via a private per-PID probe without touching revision files."""
    keys_dir = _cold_resume_keys_dir(supervisor)
    probe = keys_dir / f".write-probe.{os.getpid()}.{time.monotonic_ns()}.tmp"
    try:
        keys_dir.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError:
        log.exception("cold-resume delivery marker directory %s is not writable", keys_dir)
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def _record_cold_resume_key(
    supervisor: Any,
    reservation_key: str,
    revision: int | None,
    idempotency_key: str,
    *,
    published_at: float | None = None,
) -> bool:
    """Persist the exact keyed delivery mode bound to a successful publication before wake/send."""
    if type(revision) is not int or revision < 1:
        return False
    path = _cold_resume_key_path(supervisor, reservation_key, revision)
    tmp = path.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.tmp")
    payload = json.dumps(
        {
            "key": reservation_key,
            "revision": revision,
            "updated_at": published_at,
            "idempotency_key": idempotency_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(payload, encoding="utf-8")
        replace_with_retry(tmp, path)
    except OSError:
        log.exception("failed to persist cold-resume delivery key for %s (rev %s)", reservation_key, revision)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def _read_cold_resume_key(
    supervisor: Any,
    reservation_key: str,
    revision: int | None,
    *,
    expected_updated_at: float | None = None,
) -> tuple[str, str | None]:
    """Read the persisted keyed-delivery marker bound to ``(reservation_key, revision, updated_at)``.

    Returns ``("key", idempotency_key)`` when present, valid, and matching the
    published reservation timestamp, ``("absent", None)`` when no marker file
    exists (pre-upgrade attempt or crash/write-failure before marker write), and
    ``("invalid", None)`` on unreadable/corrupt/mismatched storage. Both
    ``"absent"`` and ``"invalid"`` cause keyed LIVE repair to fail closed with
    backoff rather than clearing ``resume_requested`` or resending blindly.
    """
    if type(revision) is not int or revision < 1:
        return ("invalid", None)
    path = _cold_resume_key_path(supervisor, reservation_key, revision)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ("absent", None)
    except (OSError, UnicodeDecodeError):
        log.exception("unreadable cold-resume delivery marker for %s (rev %s)", reservation_key, revision)
        return ("invalid", None)
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("corrupt cold-resume delivery marker for %s (rev %s)", reservation_key, revision)
        return ("invalid", None)
    if (
        isinstance(data, dict)
        and data.get("key") == reservation_key
        and data.get("revision") == revision
        and isinstance(data.get("idempotency_key"), str)
        and data["idempotency_key"]
        and (
            expected_updated_at is None
            or data.get("updated_at") == expected_updated_at
        )
    ):
        return ("key", str(data["idempotency_key"]))
    log.warning("invalid or mismatched cold-resume delivery marker for %s (rev %s)", reservation_key, revision)
    return ("invalid", None)


def _clear_cold_resume_key(supervisor: Any, reservation_key: str, revision: int | None) -> None:
    if type(revision) is not int or revision < 1:
        return
    try:
        _cold_resume_key_path(supervisor, reservation_key, revision).unlink(missing_ok=True)
    except OSError:
        pass


def _supports_idempotency_key(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "idempotency_key" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _invoke_local_resume(
    local_resume_fn: Any,
    session_id: str,
    prompt: str,
    *,
    idempotency_key: str,
) -> bool:
    if _supports_idempotency_key(local_resume_fn):
        return bool(local_resume_fn(session_id, prompt, idempotency_key=idempotency_key))
    return bool(local_resume_fn(session_id, prompt))


def _coordinator_supports_guarded_cold_rollback(supervisor: Any) -> bool:
    """Confirm the running coordinator enforces ``record_cold(require_suspended=True)``."""
    health_fn = getattr(supervisor.client, "health", None)
    if not callable(health_fn):
        return False
    try:
        health = health_fn()
    except (DispatchError, OSError, RuntimeError):
        return False
    return isinstance(health, dict) and health.get("cold_rollback_require_suspended") is True


def _cool_confirmed_gone_startup(
    supervisor: Any,
    *,
    key: str,
    session_handle: str,
    worktree: str | None,
    revision: int | None,
    release_exclusive: bool,
) -> bool:
    """Close startup and publish ``COLD`` atomically if the task is still ``SUSPENDED``.

    Requires the running coordinator to advertise ``cold_rollback_require_suspended``
    on ``/health`` and passes ``require_suspended=True`` directly (works through
    ``ResolvingDispatchClient``). Fails closed and retains the reservation when
    an older coordinator cannot enforce the suspension guard atomically.
    """
    if not _coordinator_supports_guarded_cold_rollback(supervisor):
        log.warning(
            "coordinator does not advertise guarded cold rollback; retaining reservation %s",
            key,
        )
        return False
    supervisor.client.record_spawn(
        key,
        session_handle=session_handle,
        worktree=worktree,
        startup_complete=True,
        startup_revision=revision,
    )
    try:
        supervisor.client.record_cold(
            key,
            release_exclusive=release_exclusive,
            startup_revision=revision,
            require_suspended=True,
        )
    except (DispatchError, TypeError):
        log.info(
            "skipping cold transition for %s after closing startup; task is no longer suspended",
            key,
        )
        return False
    return True


def _is_pool_bound_with_assignment(reservation: dict[str, Any]) -> bool:
    return reservation.get("reservation_pool_bound") is True and (
        reservation.get("reservation_pool_assignment") is not None
        or "reservation_pool_assignment" not in reservation
    )


def _eligible_for_cold_resume(
    supervisor: Any,
    task: dict[str, Any],
    reservation: dict[str, Any],
) -> bool:
    """Return True if this supervisor lane may resume or repair ``reservation``.

    ``_matches_pool`` stays ownership-preserving for accounting and cleanup when
    a lane gains a reject filter. Cold-resume and stranded-resume sweeps reject
    tasks carrying a rejected label unless this exact supervisor created the
    reservation (``reserved_by == supervisor_id``), preventing sibling catch-all
    lanes from touching another lane's cold body while keeping owned tasks intact.
    """
    if not supervisor._matches_pool(task):
        return False
    rejected = getattr(supervisor, "reject_labels", None)
    if rejected and (rejected & set(task.get("labels") or [])):
        sup_id = getattr(supervisor, "supervisor_id", None)
        if not sup_id or reservation.get("reserved_by") != sup_id:
            return False
    return True


def _rollback_failed_cold_resume(
    supervisor: Any,
    key: str,
    res: dict[str, Any],
    task: dict[str, Any],
    local_sid: str,
    pending_revision: int | None,
) -> bool:
    """Return a failed cold-resume reservation to ``COLD`` if the body is confirmed gone.

    Never acts on an ``UNKNOWN`` or ``LIVE`` verdict, and never alters a
    non-``SUSPENDED`` (e.g. concurrently abandoned) task. When a concurrent
    release moved the reservation to ``RELEASING``, closes the startup revision
    so the release sweep can finish.
    """
    from . import tracking

    try:
        current = supervisor.client.get_reservation(key)
        fresh_task = supervisor.client.get(task["id"])
    except DispatchError:
        return False
    if current.get("state") == SpawnState.RELEASING:
        try:
            supervisor.client.record_spawn(
                key,
                session_handle=res.get("session_handle"),
                worktree=res.get("worktree"),
                startup_complete=True,
                startup_revision=pending_revision,
            )
            return True
        except DispatchError:
            log.exception("failed to close releasing startup after cold-resume failure for %s", key)
            return False
    if (
        current.get("state") != SpawnState.SPAWNED
        or current.get("startup_complete") is not False
        or current.get("cooling_token") is not None
        or current.get("startup_fenced")
        or fresh_task.get("status") != Status.SUSPENDED
    ):
        return False
    try:
        verdict = supervisor.local_body_verdict_fn(local_sid)
    except Exception:
        log.exception("failed to probe local body %s after cold-resume failure", local_sid)
        return False
    if verdict != tracking.GONE:
        return False
    revision = current.get("startup_revision") if pending_revision is None else pending_revision
    session_handle = str(current.get("session_handle") or res.get("session_handle") or "")
    try:
        cooled = _cool_confirmed_gone_startup(
            supervisor,
            key=key,
            session_handle=session_handle,
            worktree=current.get("worktree") or res.get("worktree"),
            revision=revision,
            release_exclusive=bool(fresh_task.get("awaiting_steer")),
        )
    except DispatchError:
        log.exception("failed to roll back cold-resume reservation %s to COLD", key)
        return False
    if not cooled:
        return False
    supervisor._cooled_reservations.add(key)
    log.warning(
        "rolled back failed cold-resume reservation %s for suspended task %s to COLD "
        "(local body %s confirmed gone)",
        key,
        task.get("id"),
        local_sid,
    )
    return True


def _repair_stranded_incomplete_cold_resumes(supervisor: Any, *, now: float) -> int:
    """Self-repair stale ``SPAWNED (startup_complete=False)`` reservations on
    ``SUSPENDED`` tasks with ``resume_requested=True``.

    Gated on ``now - updated_at >= supervisor.reserving_timeout`` so an
    in-flight ``local_resume_fn`` call in another thread or process is never
    interfered with. If the local body is confirmed ``LIVE``, finalizes the
    interrupted resume; if confirmed ``GONE``, closes the stranded startup
    revision and returns the reservation to ``COLD`` so the subsequent ``COLD``
    pass immediately retries or releases it without hogging a pool slot.
    """
    from . import tracking

    repaired = 0
    probed = 0
    inspected = 0
    sweep_started = time.monotonic()
    stale_after = float(getattr(supervisor, "reserving_timeout", 600.0))
    candidates = [
        res
        for res in supervisor._pool_reservations(state=SpawnState.SPAWNED)
        if res.get("startup_complete") is False
    ]
    if not candidates:
        return 0
    cursor = int(getattr(supervisor, "_stranded_repair_cursor", 0)) % len(candidates)
    ordered = candidates[cursor:] + candidates[:cursor]
    for res in ordered:
        if (
            probed >= _MAX_STRANDED_REPAIRS_PER_CYCLE
            or inspected >= _MAX_STRANDED_INSPECTIONS_PER_CYCLE
            or (time.monotonic() - sweep_started) >= _MAX_STRANDED_SWEEP_SECONDS
        ):
            break
        inspected += 1
        key = str(res.get("key") or "")
        if not key or now < supervisor._resume_retry_after.get(key, 0.0):
            continue
        if res.get("startup_complete") is not False:
            continue
        if (
            res.get("cooling_token") is not None
            or res.get("startup_fenced")
            or res.get("release_requested")
        ):
            continue
        listed_revision = res.get("startup_revision")
        updated_at = float(res.get("updated_at") or 0.0)
        if (now - updated_at) < stale_after:
            continue
        try:
            task = supervisor.client.get(res["task_id"])
        except DispatchError:
            continue
        owner = task.get("owner")
        status = task.get("status")
        is_suspended_resume = status == Status.SUSPENDED and bool(task.get("resume_requested"))
        is_started_unfinalized = status == Status.STARTED
        if not _eligible_for_cold_resume(supervisor, task, res) or not owner or not (
            is_suspended_resume or is_started_unfinalized
        ):
            continue
        try:
            current = supervisor.client.get_reservation(key)
        except DispatchError:
            continue
        current_updated_at = float(current.get("updated_at") or 0.0)
        if (
            current.get("state") != SpawnState.SPAWNED
            or current.get("startup_complete") is not False
            or current.get("startup_revision") != listed_revision
            or (now - current_updated_at) < stale_after
            or current.get("cooling_token") is not None
            or current.get("startup_fenced")
            or current.get("release_requested")
            or _is_pool_bound_with_assignment(current)
            or (is_suspended_resume and supervisor_resume_inhibited(supervisor, task, current))
        ):
            continue
        local_sid = _parse_local_body_handle(current.get("session_handle"))
        if local_sid is None:
            continue
        probed += 1
        try:
            verdict = supervisor.local_body_verdict_fn(local_sid)
        except Exception:
            supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
            log.exception("failed to probe stranded cold-resume body %s", local_sid)
            continue
        revision = current.get("startup_revision")
        if is_started_unfinalized:
            if verdict in {tracking.LIVE, tracking.GONE}:
                try:
                    supervisor.client.record_spawn(
                        key,
                        session_handle=current.get("session_handle"),
                        worktree=current.get("worktree"),
                        startup_complete=True,
                        startup_revision=revision,
                    )
                except DispatchError:
                    supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    log.exception(
                        "failed to finalize interrupted startup_complete for started task %s (%s)",
                        task.get("id"),
                        key,
                    )
                    continue
                supervisor._resume_retry_after.pop(key, None)
                repaired += 1
                log.info(
                    "finalized interrupted cold-resume startup_complete for started task %s (%s, verdict=%s)",
                    task.get("id"),
                    key,
                    verdict,
                )
            else:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
            continue
        if verdict == tracking.LIVE:
            if _supports_idempotency_key(supervisor.local_resume_fn):
                expected_key = _cold_resume_idempotency_key(key, task)
                marker_status, recorded_key = _read_cold_resume_key(
                    supervisor,
                    key,
                    revision,
                    expected_updated_at=current.get("updated_at"),
                )
                if marker_status != "key" or recorded_key is None:
                    supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    log.warning(
                        "deferring stranded live cold-resume repair for %s (task %s, rev %s): "
                        "keyed delivery marker %s; continuation delivery is unproven",
                        key,
                        task.get("id"),
                        revision,
                        marker_status,
                    )
                    continue
                if recorded_key != expected_key:
                    try:
                        supervisor.client.record_spawn(
                            key,
                            session_handle=current.get("session_handle"),
                            worktree=current.get("worktree"),
                            startup_complete=True,
                            startup_revision=revision,
                        )
                    except DispatchError:
                        supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                        log.exception(
                            "failed to close stale startup_complete for advanced suspension cycle %s (task %s)",
                            key,
                            task.get("id"),
                        )
                        continue
                    _clear_cold_resume_key(supervisor, key, revision)
                    supervisor._resume_retry_after.pop(key, None)
                    repaired += 1
                    log.info(
                        "closed stale startup_complete for %s (task %s) after suspension cycle changed; "
                        "preserved new resume_requested",
                        key,
                        task.get("id"),
                    )
                    continue
                try:
                    delivered = _invoke_local_resume(
                        supervisor.local_resume_fn,
                        local_sid,
                        _cold_resume_prompt(task["id"]),
                        idempotency_key=recorded_key,
                    )
                except Exception:
                    delivered = False
                    log.exception(
                        "failed to confirm keyed continuation delivery for live body %s (task %s)",
                        local_sid,
                        task.get("id"),
                    )
                if not delivered:
                    supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    continue
            try:
                supervisor.client.resume(
                    task["id"],
                    owner,
                    wake=False,
                    reuse_session=True,
                    expected_owner_session_id=task.get("owner_session_id"),
                    expected_generation=task.get("generation"),
                )
                supervisor.client.record_spawn(
                    key,
                    session_handle=current.get("session_handle"),
                    worktree=current.get("worktree"),
                    startup_complete=True,
                    startup_revision=revision,
                )
            except DispatchError:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                log.exception("failed to finalize live stranded cold-resume %s", key)
                continue
            _clear_cold_resume_key(supervisor, key, revision)
            supervisor._resume_retry_after.pop(key, None)
            repaired += 1
            log.info(
                "finalized stranded live cold-resume reservation %s for task %s (session %s)",
                key,
                task.get("id"),
                local_sid,
            )
        elif verdict == tracking.GONE:
            try:
                cooled = _cool_confirmed_gone_startup(
                    supervisor,
                    key=key,
                    session_handle=str(current.get("session_handle") or ""),
                    worktree=current.get("worktree"),
                    revision=revision,
                    release_exclusive=bool(task.get("awaiting_steer")),
                )
            except DispatchError:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                log.exception("failed to return stranded cold-resume %s to COLD", key)
                continue
            if not cooled:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                continue
            _clear_cold_resume_key(supervisor, key, revision)
            supervisor._cooled_reservations.add(key)
            supervisor._cold_retry_after.pop(key, None)
            supervisor._resume_retry_after.pop(key, None)
            log.warning(
                "repaired stranded incomplete cold-resume reservation %s for suspended "
                "task %s back to COLD (body %s confirmed gone)",
                key,
                task.get("id"),
                local_sid,
            )
        else:
            supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
    supervisor._stranded_repair_cursor = (cursor + inspected) % len(candidates)
    return repaired


def release_resumed_cold_tasks(supervisor: Any, *, now: float | None = None) -> int:
    """Resume viable cold bodies, self-repair stranded resumes, or release vanished worktrees."""
    now = time.time() if now is None else now
    handled = _repair_stranded_incomplete_cold_resumes(supervisor, now=now)
    for res in supervisor._pool_reservations(state=SpawnState.COLD, resume_requested=True):
        key = str(res.get("key") or "")
        if not key or now < supervisor._resume_retry_after.get(key, 0.0):
            continue
        if res.get("startup_complete") is not True:
            continue
        try:
            task = supervisor.client.get(res["task_id"])
        except DispatchError:
            continue
        owner = task.get("owner")
        if (
            not _eligible_for_cold_resume(supervisor, task, res)
            or task.get("status") != Status.SUSPENDED
            or not owner
        ):
            continue
        try:
            current = supervisor.client.get_reservation(key)
        except DispatchError:
            continue
        if _is_pool_bound_with_assignment(current):
            continue
        local_sid = _parse_local_body_handle(res.get("session_handle"))
        if local_sid is None:
            continue
        try:
            target_dir = supervisor.local_body_target_dir_fn(local_sid)
        except Exception:
            log.exception(
                "failed to resolve target directory for cold session %s",
                local_sid,
            )
            target_dir = None
        target_missing = (
            _target_directory_missing(target_dir) if target_dir is not None else None
        )
        if target_missing is True:
            try:
                supervisor._conclusion_client.record_spawn_conclusion(
                    key,
                    conclusion_state=_CONCLUSION_COMPLETE,
                    conclusion_detail=json.dumps(
                        {
                            "action": "already-removed",
                            "reason": "recorded-target-directory-missing",
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                )
                supervisor.client.release(
                    task["id"],
                    owner,
                    reason=("recorded worktree is missing; released for fresh re-embodiment"),
                )
            except DispatchError:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                log.exception(
                    "failed to release missing-worktree cold task %s",
                    task["id"],
                )
                continue
            supervisor._cooled_reservations.discard(key)
            supervisor._cold_retry_after.pop(key, None)
            supervisor._resume_retry_after.pop(key, None)
            handled += 1
            log.warning(
                "released suspended task %s after its recorded worktree "
                "disappeared (%s); durable task state retained for fresh "
                "re-embodiment",
                task["id"],
                target_dir,
            )
            continue
        if supervisor_resume_inhibited(supervisor, task, current):
            continue
        prompt = _cold_resume_prompt(task["id"])
        idempotency_key = _cold_resume_idempotency_key(key, task)
        keyed = _supports_idempotency_key(supervisor.local_resume_fn)
        if keyed and not _verify_cold_resume_keys_writable(supervisor):
            supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
            continue
        pending: dict[str, Any] | None = None
        try:
            pending = supervisor.client.record_spawn(
                res["key"],
                session_handle=res.get("session_handle"),
                worktree=res.get("worktree"),
                startup_complete=False,
                startup_revision=res.get("startup_revision"),
            )
            supervisor._cooled_reservations.discard(str(res["key"]))
            supervisor._cold_retry_after.pop(str(res["key"]), None)
            pending_rev = pending.get("startup_revision")
            if keyed:
                if not _record_cold_resume_key(
                    supervisor,
                    key,
                    pending_rev,
                    idempotency_key,
                    published_at=pending.get("updated_at"),
                ):
                    supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    _rollback_failed_cold_resume(
                        supervisor, key, res, task, local_sid, pending_rev,
                    )
                    continue
            try:
                process_resumed = _invoke_local_resume(
                    supervisor.local_resume_fn,
                    local_sid,
                    prompt,
                    idempotency_key=idempotency_key,
                )
            except Exception:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                log.exception(
                    "failed to resume cold local body %s for task %s",
                    local_sid,
                    task.get("id"),
                )
                if _rollback_failed_cold_resume(
                    supervisor, key, res, task, local_sid, pending_rev,
                ):
                    _clear_cold_resume_key(supervisor, key, pending_rev)
                continue
            if not process_resumed:
                supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                if _rollback_failed_cold_resume(
                    supervisor, key, res, task, local_sid, pending_rev,
                ):
                    _clear_cold_resume_key(supervisor, key, pending_rev)
                continue
            current = supervisor.client.get_reservation(key)
            if current.get("state") == SpawnState.RELEASING:
                supervisor.client.record_spawn(
                    key,
                    session_handle=res.get("session_handle"),
                    worktree=res.get("worktree"),
                    startup_complete=True,
                    startup_revision=pending_rev,
                )
                _clear_cold_resume_key(supervisor, key, pending_rev)
                supervisor._resume_retry_after.pop(key, None)
                continue
            supervisor.client.resume(
                task["id"],
                owner,
                wake=False,
                reuse_session=True,
                expected_owner_session_id=task.get("owner_session_id"),
                expected_generation=task.get("generation"),
            )
            supervisor.client.record_spawn(
                res["key"],
                session_handle=res.get("session_handle"),
                worktree=res.get("worktree"),
                startup_complete=True,
                startup_revision=pending_rev,
            )
            _clear_cold_resume_key(supervisor, key, pending_rev)
            supervisor._resume_retry_after.pop(key, None)
            handled += 1
            log.info(
                "resumed cold task %s in existing ACP session %s",
                task.get("id"),
                local_sid,
            )
        except DispatchError as exc:
            supervisor._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
            if pending is not None:
                if _rollback_failed_cold_resume(
                    supervisor, key, res, task, local_sid, pending.get("startup_revision"),
                ):
                    _clear_cold_resume_key(supervisor, key, pending.get("startup_revision"))
            if "cannot reacquire its exclusive_key" in str(exc):
                log.info(
                    "deferring resume of cold task %s: exclusive_key "
                    "still held by another active reservation",
                    task.get("id"),
                )
            elif "waiting for a free lane" in str(exc):
                log.info("deferring resume of cold task %s: pool is full", task.get("id"))
            else:
                log.exception(
                    "failed to finalize cold-task resume for %s",
                    task.get("id"),
                )
    return handled
