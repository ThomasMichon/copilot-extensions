"""Default spawn/liveness/conclusion callables and embody-backend factories.

Split out of :mod:`agent_dispatch.supervisor` (see that module's own docstring
for the invariant these functions serve). This module is deliberately
**stateless**: every function here is a pure default or a factory that closes
over only its own arguments -- none of it touches :class:`Supervisor` instance
state. That is what makes it a safe, low-risk extraction: nothing here is
monkeypatched via ``self``, and every name is re-exported unchanged from
``supervisor.py`` so existing call sites and tests (which patch
``agent_dispatch.supervisor.<name>``) are unaffected.
"""

from __future__ import annotations

import json
import re
import stat
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from .spawn_script_body import (  # noqa: F401 -- re-exported for existing call sites/tests
    ScriptBodyVerdictFn,
    _SCRIPT_BODY_PREFIX,
    _cleanup_script_task_file,
    _default_script_body_verdict,
    _encode_script_body_handle,
    _load_script_spec,
    _parse_script_body_handle,
    _tracking,
    make_script_spawn,
)


class SpawnPreparationRetained(RuntimeError):
    """Workspace provenance is unproven or incompatible; retain the reservation fence."""

class SpawnPreparationPending(SpawnPreparationRetained):
    """The ground owner requires replay of the same pending creation identity."""


#: A spawn function: given a task snapshot, launch a worker and report
#: ``(ok, handle)`` where ``handle`` carries ``session``/``worktree`` (on
#: success) or ``error`` (on failure).
Record = dict[str, Any]
SpawnFn = Callable[[Record], tuple[bool, Record]]

#: A liveness probe: ``(worktree, machine) -> session dict`` when the embodied
#: session is **confirmed alive**, else ``None`` (dead *or* unresolvable).
LivenessFn = Callable[[str, "str | None"], "Record | None"]

#: A liveness **verdict** resolver: ``(worktree, machine, owner_session_id) ->
#: 'live' | 'gone' | 'unknown'`` (identity-keyed; ``unknown`` is never treated as
#: death). Injectable so tests drive verdicts deterministically.
VerdictFn = Callable[[str, "str | None", "str | None"], str]

#: A local agent-worktrees directory-presence probe:
#: ``(worktree, project) -> True`` (still on disk, any tracking status),
#: ``False`` (confirmed absent), or ``None`` (resolver failure -- never
#: treated as absence). ``project`` names the target project explicitly (a
#: CWD-neutral supervisor cannot rely on CWD-based project discovery). Used
#: only to retire an unleased, worktree-only spawn reservation whose task
#: never captured an ``owner_session_id`` -- see
#: :meth:`Supervisor.release_requested_bodies`.
WorktreeDirectoryPresentFn = Callable[[str, "str | None"], "bool | None"]

#: A nudge sender: ``(worktree, machine, task) -> sent?``. Delivers a non-blocking
#: steering message to a stalled-but-live embodied session. Injectable for tests.
NudgeFn = Callable[[str, "str | None", Record], bool]

#: A re-drive sender for a spawned-but-unclaimed embodied worker. The session is
#: known live, but the task is still queued/unowned, so the supervisor re-sends
#: the idempotent autopilot seed instead of spawning a duplicate.
RedriveFn = Callable[[str, "str | None", Record, Record, Record], bool]

#: Prime a terminal CLI worker for ground-layer managed GC:
#: ``(worktree, session) -> structured outcome``.
ConclusionFn = Callable[[str, "str | None"], Record]
AttemptConclusionFn = Callable[[str, str | None, str, str], Record]

#: Stop a local headless bridge session while preserving its durable record.
LocalColdFn = Callable[[str], bool]

#: Stop a remote fleet bridge session while preserving it for later resume.
FleetColdFn = Callable[[str, str], bool]


def _default_liveness(worktree: str, machine: str | None) -> Record | None:
    """Resolve an embodied session's liveness via the agent-bridge registry.

    Delegates to :func:`agent_dispatch.tracking.resolve_live_session` (shells the
    ``agent-bridge`` CLI, cross-machine over SSH when the owner is remote). All
    failure modes collapse to ``None`` -- so ``None`` means "not confirmed alive",
    which is why the supervisor only *heartbeats* on a positive result and never
    treats ``None`` as proof-of-death.
    """
    from . import remote_dispatch, tracking

    peer = machine if remote_dispatch.is_peer_machine(machine) else None
    return tracking.resolve_live_session(worktree, machine=peer)


def _reservation_made_progress(reservation: Record, task: Record) -> bool:
    """Whether this spawned body durably advanced the task after reservation.

    A headless body commonly ends its one turn after posting a card/progress beat.
    That is a successful embodiment round, not a failed spawn attempt. Compare the
    durable activity timestamps to this reservation so stale progress from an
    earlier body cannot mask a newly crashing replacement.
    """
    try:
        reserved_at = float(reservation.get("reserved_at") or 0)
    except (TypeError, ValueError):
        reserved_at = 0.0
    timestamps: list[object] = []
    card = task.get("card")
    if isinstance(card, dict):
        timestamps.append(card.get("ts"))
    progress = task.get("latest_progress")
    if isinstance(progress, str):
        try:
            progress = json.loads(progress)
        except json.JSONDecodeError:
            progress = None
    if isinstance(progress, dict):
        timestamps.append(progress.get("ts"))
    for value in timestamps:
        try:
            if isinstance(value, (str, int, float)) and float(value) > reserved_at:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _default_verdict(worktree: str, machine: str | None, owner_session_id: str | None) -> str:
    """Resolve an embodied session's liveness to a **tri-state verdict** via the
    agent-bridge registry (shells the CLI, cross-machine over SSH). Delegates to
    :func:`agent_dispatch.tracking.liveness_verdict`; every probe failure collapses
    to ``unknown`` (never ``gone``), so recovery never fires on ignorance."""
    from . import tracking

    return tracking.liveness_verdict(worktree, machine=machine, owner_session_id=owner_session_id)


def _default_worktree_directory_present(
    worktree: str, project: str | None = None
) -> bool | None:
    """Whether ``worktree`` still exists on disk, per the local agent-worktrees
    registry (any tracking status). ``project`` is threaded through to name the
    target project explicitly, since this runs from a CWD-neutral supervisor.
    Delegates to :func:`agent_dispatch.tracking.worktree_directory_present`;
    ``None`` on any resolver failure, never a guess."""
    from . import tracking

    return tracking.worktree_directory_present(worktree, project=project)


def _default_nudge(worktree: str, machine: str | None, task: Record) -> bool:
    """Deliver a non-blocking nudge to a stalled-but-live embodied session.

    Builds a terse *notify*-kind steering message pointing the worker back at its
    goal (or at recording a blocker) and shells it via
    :func:`agent_dispatch.bridge.send_nudge`. Best-effort -- a failed send is not
    fatal (recovery, not the nudge, handles a genuinely-gone worker)."""
    from . import bridge

    tid = task.get("id")
    goal = task.get("goal") or task.get("title") or "your dispatched task"
    message = (
        f"[agent-dispatch] Task {tid} has not recorded progress recently while "
        f"your session is still live. Goal: {goal}. Re-read it, continue if it "
        f"is still active, record a progress beat or blocker, complete it only "
        f"if it is already done, or yield it if it is no longer yours."
    )
    return bridge.send_nudge(worktree, message)


def make_redrive_sender(route: str = "") -> RedriveFn:
    """Build a re-drive sender that uses the same coordinator route as spawn.

    A re-drive targets a **live** embodied session that never claimed its
    spawned task -- the same worktree/session the supervisor originally
    embodied with the full autopilot seed. That worker already had a chance to
    read the charter (``agent-dispatch charter show autopilot``) the first
    time it embodied, so the re-drive seed is built ``concise=True``: a short
    reminder of the task-specific mechanics that points back at the charter
    command instead of re-inlining the whole behavioral essay a second time.
    """

    def redrive(
        worktree: str,
        machine: str | None,
        task: Record,
        session: Record,
        reservation: Record,
    ) -> bool:
        from . import bridge, embody

        task_id = str(task.get("id") or "")
        if not task_id:
            return False
        if reservation.get("driver") == "ordinary-bridge":
            from .bridge_command_delivery import native_prompt
            from .procutil import run_ssh_command

            captured = reservation.get("ordinary_redrive")
            if not isinstance(captured, dict) or captured != session or (
                type(captured.get("version")) is not int or captured["version"] != 2
                or captured.get("task_id") != task_id
                or captured.get("task_generation") != task.get("generation")
                or captured.get("reservation_key") != reservation.get("key")
                or captured.get("worktree_id") != worktree
                or captured.get("machine") != machine
            ):
                raise ValueError("retained native redrive lacks its current reservation snapshot")
            invocation = captured["invocation"]
            return native_prompt(
                captured["session_id"], captured["native_session_id"], invocation["prompt"],
                machine=machine, idempotency_key=invocation["idempotency_key"],
                launch_prefix=bridge._agent_bridge_launch_prefix,
                run_ssh=run_ssh_command,
            )
        worker_id = f"redrive-{uuid.uuid4().hex[:8]}"
        prompt = embody.autopilot_worker_prompt(
            task_id, worker_id=worker_id, route=route, concise=True
        )
        session_id = session.get("session_id")
        expected_session_id = session_id if isinstance(session_id, str) else None
        return bridge.redrive_embodied_worker(
            worktree,
            prompt,
            machine=machine,
            expected_session_id=expected_session_id,
            idempotency_key=f"{reservation.get('key')}:redrive",
        )

    return redrive


def _default_redrive(
    worktree: str,
    machine: str | None,
    task: Record,
    session: Record,
    reservation: Record,
) -> bool:
    """Re-send the autopilot seed to a live worker that never claimed its task."""
    return make_redrive_sender()(worktree, machine, task, session, reservation)


def _default_conclusion(worktree: str, session: str | None) -> Record:
    from . import embody

    return embody.conclude_disposable_worker(worktree, session)


def _default_attempt_conclusion(
    worktree: str,
    session: str | None,
    reservation_key: str,
    driver: str,
    *, project: str | None = None, worktree_path: str | None = None,
    creation_nonce: str | None = None,
) -> Record:
    from . import embody

    return embody.conclude_dispatch_attempt(
        worktree,
        session,
        reservation_key,
        owner=driver,
        project=project, worktree_path=worktree_path, creation_nonce=creation_nonce,
    )


def _worktree_from_owner(owner: str | None) -> str | None:
    from . import tracking

    return tracking.worktree_from_owner(owner)


def _worktree_from_reservation(reservation: Record, owner: str | None = None) -> str | None:
    """Best-effort worktree handle for a spawn reservation.

    Newer reservations persist ``worktree`` directly. Older rows sometimes only
    have the mux session handle (``wt-<worktree>``); decode that enough to
    reconcile and re-drive rather than leaving the worker invisible forever.
    """
    worktree = reservation.get("worktree")
    if isinstance(worktree, str) and worktree:
        return worktree
    handle = reservation.get("session_handle")
    if isinstance(handle, str) and handle.startswith("wt-") and len(handle) > 3:
        return handle[3:]
    return _worktree_from_owner(owner)


def _machine_from_owner(owner: str | None) -> str | None:
    from . import tracking

    return tracking.machine_from_owner(owner)


#: A **fleet-body** liveness verdict resolver: ``(host, bridge_session_id) ->
#: 'live' | 'gone' | 'unknown'``. Probes a headless fleet body's agent-bridge
#: session on its pool host over SSH; ``unknown`` is never treated as death.
#: Injectable so tests drive verdicts deterministically.
FleetVerdictFn = Callable[[str, str], str]
FleetActivityFn = Callable[[str, str], str | None]
FleetEndFn = Callable[[str, str], bool]

#: A **local-body** liveness verdict resolver: ``(bridge_session_id) ->
#: 'live' | 'gone' | 'unknown'``. Probes a *local* headless body's agent-bridge
#: session on this host (no SSH); ``unknown`` is never treated as death.
#: Injectable so tests drive verdicts deterministically.
LocalBodyVerdictFn = Callable[[str], str]
LocalBodyActivityFn = Callable[[str], str | None]
LocalAcpSessionFn = Callable[[str], str | None]
LocalBodyTargetDirFn = Callable[[str], str | None]
LocalEndFn = Callable[[str], bool]
LocalResumeFn = Callable[[str, str], bool]

#: Prefix stamped on the reservation ``session_handle`` of a headless fleet body,
#: encoding its recovery handle as ``fleet-body:<host>:<bridge-session-id>`` (see
#: :meth:`agent_dispatch.fleet.FleetSpawner.__call__`).
_FLEET_BODY_PREFIX = "fleet-body:"

#: Prefix stamped on the reservation ``session_handle`` of a **local** headless
#: body, encoding its recovery handle as ``local-body:<bridge-session-id>`` (see
#: :func:`make_headless_spawn`). Unlike a fleet body there is no host component --
#: the session lives on *this* machine's agent-bridge daemon.
_LOCAL_BODY_PREFIX = "local-body:"

_TERMINAL_BRIDGE_SESSION = re.compile(
    r"\bSession\s+([A-Za-z0-9][A-Za-z0-9._-]*)\s+"
    r"entered\s+(?:failed|ended|stopped)\b"
)
_TIMED_OUT_BRIDGE_SESSION = re.compile(
    r"\bTimed out waiting for session\s+"
    r"([A-Za-z0-9][A-Za-z0-9._-]*)\s+to become idle\b"
)


def _failed_bridge_session(result: object) -> str | None:
    text = "\n".join(
        str(getattr(result, name, "") or "")
        for name in ("stdout", "stderr")
    )
    for pattern in (_TERMINAL_BRIDGE_SESSION, _TIMED_OUT_BRIDGE_SESSION):
        if match := pattern.search(text):
            return match.group(1)
    return None


class _SpawnReleaseClient(Protocol):
    """The narrow slice of :class:`DispatchClient` this module depends on.

    A structural ``Protocol`` (not an import of ``DispatchClient`` itself)
    keeps this module free of a dependency back on ``client.py``, while still
    giving callers real static checking in place of a bare ``object``.
    """

    def request_spawn_release(
        self,
        key: str,
        *,
        detail: str | None = None,
        disposition: str = "failed",
        session_handle: str | None = None,
        worktree: str | None = None,
        finished_startup_revision: int | None = None,
    ) -> object: ...


def request_failed_created_spawn_release(
    client: _SpawnReleaseClient,
    key: str,
    handle: Record,
    spawn_task: Record,
    detail: str,
) -> None:
    """Fence a failed headless spawn, retaining its body identity if known.

    Companion to :func:`_failed_bridge_session` above: a headless spawn that
    already created its own worktree must retain any bridge session identity
    it managed to capture *before* fencing the reservation for release, so
    the supervisor's exact-absence liveness/cleanup path (not a permanent
    fence with no recovery handle) resolves the attempt.
    """
    failed_session = handle.get("session")
    client.request_spawn_release(
        key,
        detail=detail,
        disposition="failed",
        session_handle=(
            failed_session
            if isinstance(failed_session, str) and failed_session
            else None
        ),
        worktree=handle.get("worktree") or spawn_task.get("spawn_worktree"),
        finished_startup_revision=(
            spawn_task.get("spawn_startup_revision") if handle.get("not_started") is True else None
        ),
    )


def _parse_fleet_body_handle(session_handle: str | None) -> tuple[str, str] | None:
    """Decode a ``fleet-body:<host>:<bridge-session-id>`` reservation handle.

    Returns ``(host, bridge_session_id)`` for a headless fleet body whose recovery
    handle was captured at spawn, else ``None`` (a worktree-backed embody, a
    fleet body whose session id could not be captured, or any other handle).
    """
    if not session_handle or not session_handle.startswith(_FLEET_BODY_PREFIX):
        return None
    rest = session_handle[len(_FLEET_BODY_PREFIX) :]
    host, _sep, sid = rest.partition(":")
    if not host or not sid:
        return None
    return host, sid


def _default_fleet_verdict(host: str, bridge_session_id: str) -> str:
    """Resolve a headless fleet body's liveness to a tri-state verdict by probing
    its agent-bridge session on the pool ``host`` over SSH. Delegates to
    :func:`agent_dispatch.embody.fleet_body_verdict`; every probe failure collapses
    to ``unknown`` (never ``gone``), so recovery never fires on ignorance."""
    from . import embody

    return embody.fleet_body_verdict(host, bridge_session_id)


def _default_fleet_activity(host: str, bridge_session_id: str) -> str | None:
    from . import embody

    return embody.fleet_body_activity(host, bridge_session_id)


def _parse_local_body_handle(session_handle: str | None) -> str | None:
    """Decode a ``local-body:<bridge-session-id>`` reservation handle.

    Returns the local agent-bridge ``session_id`` for a headless body embodied on
    *this* machine whose recovery handle was captured at spawn, else ``None`` (a
    worktree-backed embody, a fleet body, a headless body whose session id could
    not be captured, or any other handle).
    """
    if not session_handle or not session_handle.startswith(_LOCAL_BODY_PREFIX):
        return None
    sid = session_handle[len(_LOCAL_BODY_PREFIX) :]
    return sid or None


def _default_local_body_verdict(bridge_session_id: str) -> str:
    """Resolve a *local* headless body's liveness to a tri-state verdict by
    probing its agent-bridge session on this host (no SSH). Delegates to
    :func:`agent_dispatch.embody.local_body_verdict`; every probe failure collapses
    to ``unknown`` (never ``gone``), so recovery never fires on ignorance."""
    from . import embody

    return embody.local_body_verdict(bridge_session_id)


def _default_local_body_activity(bridge_session_id: str) -> str | None:
    from . import tracking

    for session in tracking.list_local_body_sessions():
        if str(session.get("session_id") or "") == bridge_session_id:
            return tracking.session_activity(session)
    return None


def _default_local_acp_session(bridge_session_id: str) -> str | None:
    from . import tracking

    for session in tracking.list_local_body_sessions():
        if str(session.get("session_id") or "") != bridge_session_id:
            continue
        acp_session_id = session.get("acp_session_id")
        return str(acp_session_id) if acp_session_id else None
    return None


def _default_local_body_target_dir(bridge_session_id: str) -> str | None:
    """Return an absolute target directory from a local body snapshot."""
    from . import tracking

    for session in tracking.list_local_body_sessions():
        if str(session.get("session_id") or "") != bridge_session_id:
            continue
        target_dir = session.get("target_dir")
        if not isinstance(target_dir, str) or not target_dir:
            return None
        path = Path(target_dir)
        return str(path) if path.is_absolute() else None
    return None


def _target_directory_missing(target_dir: str) -> bool | None:
    """Classify an absolute target directory without treating stat errors as loss."""
    path = Path(target_dir)
    if not path.is_absolute():
        return None
    try:
        target_stat = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return None
    return not stat.S_ISDIR(target_stat.st_mode)


def _default_local_cold(bridge_session_id: str) -> bool:
    from . import bridge

    return bridge.stop_worker(bridge_session_id)


def _default_local_end(bridge_session_id: str) -> bool:
    from . import bridge

    return bridge.end_worker(bridge_session_id)


def _default_local_resume(
    bridge_session_id: str,
    prompt: str,
    *,
    idempotency_key: str | None = None,
) -> bool:
    from . import bridge

    return bridge.resume_worker(
        bridge_session_id, prompt, idempotency_key=idempotency_key,
    )


def make_local_resume(
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> Any:
    """Build a ``local_resume_fn`` forwarding lane ``model``/``reasoning_effort`` overrides."""
    if not model and not reasoning_effort:
        return _default_local_resume

    def _resume(
        bridge_session_id: str,
        prompt: str,
        *,
        idempotency_key: str | None = None,
    ) -> bool:
        from . import bridge

        return bridge.resume_worker(
            bridge_session_id, prompt, idempotency_key=idempotency_key,
            model=model, reasoning_effort=reasoning_effort,
        )

    return _resume


def _default_fleet_cold(host: str, bridge_session_id: str) -> bool:
    from . import embody

    return embody.stop_fleet_body(host, bridge_session_id)


def _default_fleet_end(host: str, bridge_session_id: str) -> bool:
    from . import embody

    return embody.stop_fleet_body(host, bridge_session_id)


def make_embody_spawn(
    *,
    driver: str = "agent-dispatch",
    verify_timeout: int = 0,
    route: str = "",
    all_repos: bool = False,
    no_pair: bool = False,
    charter: str | None = None,
) -> SpawnFn:
    """Build a :data:`SpawnFn` that embodies a worker via ``agent-worktrees``.

    Degrades cleanly: if the ``agent-worktrees`` CLI is absent, the spawn reports
    failure (the supervisor fails the reservation, leaving the task queued).

    The supervisor runs CWD-neutral (a service whose working directory is its own
    runtime dir, not any repo), so the spawn **names the target project
    explicitly** -- retained from allocation owner facts -- via acquisition's project
    global, rather than relying on git-like CWD discovery (which would fail with
    "Could not resolve a project for 'embody'"). See the
    ``project-scoped-invocation`` pattern.

    ``route`` is the coordinator routing intent handed to the worker's
    ``agent-dispatch`` commands (``""`` for local discovery, ``" --shared"`` for
    the shared moniker); never a raw ``--url`` (the caller rejects that).
    ``charter`` is accepted for parity but ``spawn_embodied_worker`` raises.
    """
    from . import embody

    def spawn(task: Record) -> tuple[bool, Record]:
        from . import bridge, session_acquisition
        worker_id = f"embody-{task.get('spawn_reservation_key')}"
        try:
            prompt = embody.autopilot_worker_prompt(
                task["id"], worker_id=worker_id, route=route,
                repo=None if all_repos else task.get("repo"), all_repos=all_repos,
            )
            if "_spawn_client" in task:
                from .ordinary_invocation import startup_seed
                prompt = startup_seed(
                    task, task["_spawn_client"], route=route, all_repos=all_repos, driver="cli",
                )
            result = session_acquisition.acquire(
                task, mode="cli",
                prompt=prompt,
                driver=driver,
                project=task.get("spawn_allocation_project") or embody.project_for_task(task),
                charter=charter,
                verify_timeout=verify_timeout,
            )
        except bridge.BridgeCarriedSessionBusy as exc:
            return False, {
                "error": str(exc),
                "retained" if task.get("spawn_pool_bound") is True else "deferred": True,
            }
        except bridge.BridgeUnavailable as exc:
            return False, {"error": str(exc), "preserve_workspace": True}
        if result.returncode != 0:
            return False, {"error": (result.stderr or "").strip()[:200] or "nonzero exit", "preserve_workspace": True}
        handle = session_acquisition.handle(result)
        if not handle.get("session"):
            # A zero exit with no recognizable session id is not a usable
            # success: record_spawn would persist a SPAWNED reservation with
            # session_handle=None, indistinguishable from a reservation that
            # never reached spawning anything at all -- an ambiguity that
            # would let a later release_requested_bodies() cleanup pass
            # wrongly treat a genuinely-launched (but unidentifiable) body as
            # confirmed absent. Fail loudly instead so this attempt is
            # retried rather than silently spawning an untrackable body.
            return False, {
                "error": "embody reported success but returned no session id"
            }
        return True, handle

    spawn.__dict__.update(requires_reusable_worktree=True, allocation_driver=driver,
                          allocation_interface="cli", pool_placement_driver="cli", allocation_no_pair=no_pair)
    return spawn


def resume_worktree_eligible(task: Record) -> bool:
    """Whether a worker spawn for ``task`` should pass ``resume_worktree=True``
    (the bridge's worktree-directory-level recovery fallback) alongside its
    own carried ``spawn_session_handle`` recovery.

    A retained worktree allocation (``spawn_worktree_ownership == "reused"``)
    is eligible UNLESS its carried conversation was deliberately retired (an
    operator rearm, ``spawn_conversation_retired``): the worktree-resume
    fallback resumes whatever session is latest in the worktree DIRECTORY,
    independent of the task's own (correctly-dropped) session handle, so
    letting it proceed would silently resurrect the exact conversation the
    rearm retired instead of starting a genuinely fresh one. Shared by every
    spawn entry point (CLI one-shot ``create --spawn`` and the supervisor's
    headless factory) so this decision is made exactly once.

    ``spawn_conversation_retired`` must be explicitly ``False`` to proceed --
    a MISSING marker (``None``, from an older coordinator whose reservation
    response predates this field) is treated as unknown and fails closed
    (not eligible), the same as an explicit ``True``. Coercing a missing
    marker to "not retired" would silently re-open the exact resurrection
    bug this contract exists to close during a coordinator/client version
    skew window."""
    return (
        task.get("spawn_worktree_ownership") == "reused"
        and task.get("spawn_conversation_retired") is False
    )


def make_headless_spawn(
    *,
    agent: str = "task-worker",
    charter: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    route: str = "",
    all_repos: bool = False,
    no_pair: bool = False,
) -> SpawnFn:
    """Build a :data:`SpawnFn` that embodies a worker as a **headless
    agent-bridge ACP** session -- no mux, no CLI-start-prompt.

    This is the embodiment for **self-contained, bounded** tasks that need no
    human attach: a scheduled/reactive sweep that claims a task, runs it to a
    deliberate completion, and is torn down. It sidesteps the CLI-start-prompt
    delivery path entirely (a seeded CLI session can race the input caret and
    never deliver its seed), so a headless-marked task never deadlocks on that
    path. ``charter`` optionally overlays a ``.agent.md`` persona.

    It reuses the **same autopilot seed** as the CLI backend
    (:func:`agent_dispatch.embody.autopilot_worker_prompt` -- claim-under-identity,
    contract-net evaluation, deferred completion), so a headless-embodied task is
    driven identically to a CLI-embodied one; only the *body* differs. Degrades
    cleanly: if the ``agent-bridge`` CLI is absent, the spawn reports failure (the
    supervisor fails the reservation, leaving the task queued).

    Bridge creates the worktree and agent without a prompt. The coordinator
    records readiness and the ``local-body:<bridge-session-id>`` handle before
    ordinary send delivers the assigned task. A
    body that ends before completing (crash, or an explicit ``agent-bridge end``
    after a run cancel) is **liveness-recovered**: the supervisor probes the
    session locally and, on a confirmed-gone verdict, settles the orphaned
    ``spawned`` reservation -- freeing the label's concurrency slot instead of
    starving it. Reconciliation still settles the reservation when the task
    reaches a terminal state.

    ``route`` is the coordinator routing intent handed to the worker's
    ``agent-dispatch`` commands (``""`` for local discovery, ``" --shared"`` for
    the shared moniker); never a raw ``--url`` (the caller rejects that).
    """
    from . import bridge, embody, ordinary_bridge, session_acquisition

    def spawn(task: Record) -> tuple[bool, Record]:
        client = task.get("_spawn_client")
        if client is None or not callable(getattr(client, "get_reservation", None)):
            return False, {"error": "ordinary coordinator reservation read-back is unavailable"}
        from .ordinary_invocation import startup_seed
        try:
            seed = startup_seed(task, client, route=route, all_repos=all_repos)
            reservation = client.get_reservation(task["spawn_reservation_key"])
            if (
                reservation.get("conversation_retired") is True
                and reservation.get("worktree")
            ):
                acquired = session_acquisition.spawn_snapshot(
                    task,
                    reservation,
                    reservation["worktree"],
                    {
                        "path": reservation.get("worktree_path"),
                        "project": reservation.get("allocation_project"),
                    },
                    reservation.get("worktree_ownership"),
                    True,
                )
                result = session_acquisition.acquire(
                    acquired,
                    mode="acp",
                    agent=agent,
                    prompt=seed,
                    charter=charter,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    project=reservation.get("allocation_project"),
                    driver="agent-dispatch",
                )
                if result.returncode:
                    return False, {
                        "error": (result.stderr or "").strip()[:200] or "nonzero exit",
                        "preserve_workspace": True,
                    }
                handle = session_acquisition.handle(result)
            else:
                handle = ordinary_bridge.start(
                    task, client=client,
                    agent=agent,
                    charter=charter,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    prompt=seed,
                    project=task.get("spawn_allocation_project") or embody.project_for_task(task),
                    no_pair=no_pair,
                )
        except ordinary_bridge.CreatedAgentUnrecorded as exc:
            return False, {"error": str(exc), "retained": True}
        except bridge.BridgeCarriedSessionBusy as exc:
            return False, {"error": str(exc), "deferred": True}
        except bridge.BridgeUnavailable as exc:
            return False, {"error": str(exc)}
        return True, handle

    spawn.__dict__.update(
        requires_reusable_worktree=False, ordinary_bridge_for=lambda _task: True,
        allocation_driver="agent-dispatch", allocation_interface="acp", allocation_agent=charter or agent,
        admission_agent=agent, allocation_no_pair=no_pair,
        allocation_project_for=lambda _task: bridge.registered_agent_project(agent, strict=True) or "",
    )
    return spawn


def make_label_routed_spawn(default: SpawnFn, *, overrides: Mapping[str, SpawnFn]) -> SpawnFn:
    """Return a :data:`SpawnFn` that routes a task to an **override** backend when
    any of its labels has one, else to the ``default`` backend.

    This lets a *single* supervisor embody different task classes with different
    bodies -- e.g. self-contained sweep labels headless (bridge) while
    interactive/standalone worktree work stays CLI-first (embody) -- without
    splitting into multiple services. When a task carries several overridden
    labels, the first match in the task's own label order wins. With no overrides,
    the ``default`` is returned unwrapped (no behavior change).
    """
    if not overrides:
        return default

    def spawn(task: Record) -> tuple[bool, Record]:
        for label in task.get("labels") or []:
            fn = overrides.get(label)
            if fn is not None:
                return fn(task)
        return default(task)

    def requires_reusable_worktree(task: Record) -> bool:
        selected = default
        for label in task.get("labels") or []:
            if label in overrides:
                selected = overrides[label]
                break
        return bool(getattr(selected, "requires_reusable_worktree", False))

    def selected_attribute(task: Record, name: str, fallback: str) -> str:
        selected = default
        for label in task.get("labels") or []:
            if label in overrides:
                selected = overrides[label]
                break
        selector = getattr(selected, f"{name}_for", None)
        value = selector(task) if callable(selector) else getattr(selected, name, fallback)
        return value if isinstance(value, str) and value else fallback

    def selected_bool_attribute(task: Record, name: str, fallback: bool) -> bool:
        selected = default
        for label in task.get("labels") or []:
            if label in overrides:
                selected = overrides[label]
                break
        selector = getattr(selected, f"{name}_for", None)
        value = selector(task) if callable(selector) else getattr(selected, name, fallback)
        return bool(value)

    spawn.__dict__.update(
        requires_reusable_worktree_for=requires_reusable_worktree,
        allocation_driver_for=lambda task: selected_attribute(task, "allocation_driver", "agent-dispatch"),
        allocation_interface_for=lambda task: selected_attribute(task, "allocation_interface", "cli"),
        admission_agent_for=lambda task: selected_attribute(task, "admission_agent", ""),
        allocation_project_for=lambda task: selected_attribute(task, "allocation_project", ""),
        pool_placement_driver_for=lambda task: selected_attribute(task, "pool_placement_driver", ""),
        allocation_no_pair_for=lambda task: selected_bool_attribute(task, "allocation_no_pair", False),
    )
    setattr(spawn, "ordinary_bridge_for", lambda task: selected_bool_attribute(task, "ordinary_bridge", False))
    return spawn
