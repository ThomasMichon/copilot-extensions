"""Best-effort embodiment tracking: overlay a leased task's live CLI-session
status from the agent-bridge live-session registry.

The join key already exists -- a claimed task's ``owner`` is
``"<machine>/<worktree>"`` (see :func:`queue.worker_id_for`), and agent-bridge's
live-session registry is keyed by ``worktree_id``. So we resolve the worktree
handle to its live session and surface a **read-only** liveness overlay, making a
CLI-embodied task as trackable as a headless one (closes
``visions/agent-fabric`` behavior *lifetime-decides-embodiment*: a durable CLI
body is "trackable by task coordination").

Derived on read -- agent-dispatch persists no session state and gains no
heartbeat writer. Purely best-effort: if ``agent-bridge`` is absent or
unreachable, tracking is simply unavailable (the *discover-and-degrade*
behavior), and ``show``/``list`` render exactly as before.

**Cross-machine (Phase 8 Slice 8b).** The overlay resolves against the *owner's*
machine, not just the local one. An SSH-pushed dispatch (8a) lives on the
target's coordinator and embodies on the target's bridge, so its ``owner`` names
a *remote* machine. When that machine is not the local one, the live-session
resolve runs on it over the SSH mesh (``ssh <machine> agent-bridge ...``
-- the machine name **is** its SSH alias, per the SSH-alias discipline
discipline), making a remote-dispatched task as observable as a local one. Still
best-effort: no ``ssh`` on PATH, an unreachable host, or a missing remote
``agent-bridge`` collapses to "no overlay", exactly like the local miss.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import time
from http.client import HTTPException
from typing import Any

from . import bridge_remote, remote_dispatch
from .bridge_owner import LocalOwnerSessionClient
from .bridge_listing import managed_rows
from .procutil import (
    agent_bridge_launch_prefix,
    run_agent_worktrees_capture,
    run_background_capture,
    run_ssh_capture,
)

#: Sentinel distinguishing "local machine not yet computed" from a resolved
#: ``None`` (an unresolvable local identity is a valid, meaningful value).
_UNSET: Any = object()

#: Task states a worker actively holds -- only these have a live embodiment.
_LEASED = frozenset({"claimed", "started"})

#: Total wall-clock budget (seconds) for a `list`'s embodiment enrichment across
#: a whole batch. The overlay is display-only, so exceeding it degrades to
#: unenriched output rather than hanging (dotfiles #1704). Overridable via
#: ``$AGENT_DISPATCH_ENRICH_BUDGET_S``.
_ENRICH_BUDGET_S = 4.0


def _enrich_budget() -> float:
    """The embodiment-enrichment total budget (env-overridable, positive)."""
    raw = os.environ.get("AGENT_DISPATCH_ENRICH_BUDGET_S")
    if raw:
        try:
            v = float(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    return _ENRICH_BUDGET_S

#: Fields carried into the compact read-only overlay.
_OVERLAY_KEYS = (
    "session_id",
    "worktree_id",
    "driven_by",
    "status",
    "turn_state",
    "liveness",
    "updated_at",
)


def bridge_available() -> bool:
    """Compatibility gate; actual availability is established by the passive read."""
    return True


def _resolve_local_owner(worktree: str, *, timeout: float) -> dict[str, Any] | None:
    try:
        return LocalOwnerSessionClient().resolve(worktree, timeout=timeout)
    except (
        bridge_remote.RemoteBridgeUnavailable,
        bridge_remote.RemoteBridgeOperationError,
        OSError,
        HTTPException,
        ValueError,
        OverflowError,
    ) as exc:
        logging.getLogger(__name__).warning(
            "Local Bridge owner-session read unavailable (%s); liveness unknown",
            type(exc).__name__,
        )
        return None


def worktree_from_owner(owner: str | None) -> str | None:
    """Extract the worktree handle from a ``"<machine>/<worktree>"`` owner.

    Mirrors :func:`queue.worker_id_for`. Returns None when the owner is unset or
    not in ``machine/worktree`` form.
    """
    if not owner or "/" not in owner:
        return None
    _machine, _sep, worktree = owner.partition("/")
    return worktree or None


def machine_from_owner(owner: str | None) -> str | None:
    """Extract the machine (its SSH alias) from a
    ``"<machine>/<worktree>"`` owner.

    Mirrors :func:`worktree_from_owner`. Returns None when the owner is unset or
    not in ``machine/worktree`` form. The machine name is the target's
    SSH alias (8a's SSH-push invariant), so it doubles as the mesh address for a
    cross-machine live-session resolve.
    """
    if not owner or "/" not in owner:
        return None
    machine, _sep, _worktree = owner.partition("/")
    return machine or None


def _bridge_resolve_argv(worktree: str, *, machine: str | None) -> list[str] | None:
    """Build the argv that resolves a worktree handle to its live session.

    Local (``machine`` None): the installed ``agent-bridge`` module directly. Remote:
    ``ssh <machine> agent-bridge ...`` over the SSH mesh -- the machine
    name is its alias. Returns None when the required client (``agent-bridge``
    locally, or ``ssh`` for a remote) is not on PATH, so the caller degrades.
    """
    remote_argv = ["agent-bridge", "--json", "live-sessions", "resolve",
                   "--handle", worktree]
    if machine is None:
        prefix = agent_bridge_launch_prefix()
        if prefix is None:
            return None
        return [*prefix, *remote_argv[1:]]
    ssh = shutil.which("ssh")
    if ssh is None:
        return None
    machine = bridge_remote.normalize_host(machine)
    remote_cmd = " ".join(shlex.quote(a) for a in remote_argv)
    # `machine` is the SSH alias (never a raw IP). BatchMode + a short
    # ConnectTimeout so an unreachable peer fails fast instead of hanging.
    return [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", machine, remote_cmd]


def _run_capture(
    argv: list[str], *, timeout: float, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    """Run a passive probe without allocating a headed Windows console."""
    if os.path.basename(argv[0]).casefold() in {"ssh", "ssh.exe"}:
        return run_ssh_capture(argv, timeout=timeout)
    return run_background_capture(argv, timeout=timeout, env=env)


#: How long a fetched satellite roster is trusted before re-fetching (seconds).
#: A `list`/`show` enrichment batch can resolve many owners in one call; without
#: this cache each one would separately hit the shared coordinator's directory
#: endpoint even though the satellite roster cannot change mid-batch.
_SATELLITE_CACHE_TTL_S = 5.0
_satellite_cache: dict[str, dict[str, Any]] | None = None
_satellite_cache_at: float = 0.0


def _satellite_roster() -> dict[str, dict[str, Any]]:
    """Normalized-machine -> live directory entry, for every ``role=satellite``
    entry on the shared/hosted federation directory (see the
    ``satellite-agent-exposure`` effort's Design item D).

    Best-effort and cheap to call repeatedly: no ``AGENT_DISPATCH_SHARED_URL``
    configured, or the directory unreachable, degrades to ``{}`` -- exactly the
    signal a caller needs to fall through to its existing SSH-back path (the
    pre-existing behavior, for a machine this cannot confirm is a satellite).
    Cached briefly (:data:`_SATELLITE_CACHE_TTL_S`) so a whole enrichment batch
    pays for at most one directory round-trip.
    """
    global _satellite_cache, _satellite_cache_at
    now = time.time()
    if _satellite_cache is not None and (now - _satellite_cache_at) < _SATELLITE_CACHE_TTL_S:
        return _satellite_cache
    roster: dict[str, dict[str, Any]] = {}
    try:
        from . import config
        from .federation_runner import hosted_rendezvous
        from .satellites import ROLE_SATELLITE

        if config.shared_url():
            rv = hosted_rendezvous()
            if rv is not None:
                for entry in rv.discover_peers(role=ROLE_SATELLITE):
                    candidate = entry.get("machine") or entry.get("instance")
                    if candidate:
                        roster[bridge_remote.normalize_host(str(candidate))] = entry
    except Exception:
        roster = {}
    _satellite_cache = roster
    _satellite_cache_at = now
    return roster


def _satellite_entry_for(machine: str) -> dict[str, Any] | None:
    """The live directory entry for ``machine`` if it is currently registered
    as ``role=satellite``, else ``None``."""
    return _satellite_roster().get(bridge_remote.normalize_host(machine))


def resolve_live_session(
    worktree: str, *, machine: str | None = None, timeout: float | None = None
) -> dict[str, Any] | None:
    """Resolve a worktree handle through Agent Bridge.

    A registered ``role=satellite`` owner opens **no** inbound listener, so an
    SSH-back (or any dial-in) would only ever time out -- resolve straight from
    its own **pushed** status instead (see
    :func:`satellite_status_snapshot`/the ``satellite-agent-exposure`` effort's
    Design item D). Every other remote owner is unaffected: this check is a
    no-op (fast cache hit or a quick ``{}``) for a machine that isn't a live
    satellite, and falls through to the pre-existing behavior below.

    Remote owners use the local Bridge carrier first and shell the remote
    ``agent-bridge`` binstub over SSH only when that optional capability is
    absent. Local owners use the passive local HTTP reader. All failures collapse
    to ``None`` so display-only enrichment degrades cleanly.
    """
    if not worktree:
        return None
    if machine is None:
        data = _resolve_local_owner(worktree, timeout=timeout if timeout is not None else 3.0)
        return data or None
    if machine is not None:
        satellite_entry = _satellite_entry_for(machine)
        if satellite_entry is not None:
            data = satellite_entry.get("status") or {}
            return data.get(worktree)
        machine = bridge_remote.normalize_host(machine)
        effective_timeout = timeout if timeout is not None else 6.0
        try:
            data = bridge_remote.LocalBridgeRemoteClient().resolve_live_session(
                machine,
                worktree,
                timeout=effective_timeout,
            )
            if not isinstance(data, dict) or not data:
                return None
            return data
        except bridge_remote.RemoteBridgeUnavailable:
            pass
        except bridge_remote.RemoteBridgeOperationError:
            return None
    argv = _bridge_resolve_argv(worktree, machine=machine)
    if argv is None:
        return None
    if timeout is None:
        # A remote resolve adds an SSH round-trip, so allow a little more headroom.
        timeout = 6.0 if machine else 3.0
    proc = _run_capture(argv, timeout=timeout)
    if proc is None:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not data:
        return None
    return data


def list_local_body_sessions(
    *, timeout: float = 3.0, ensure_daemon: bool = True
) -> list[dict[str, Any]]:
    """List local headless sessions; observation failures degrade to no rows.

    ``ensure_daemon`` (default ``True``, preserving prior behavior): the
    underlying managed-only session CLI command boots the local
    daemon on demand if it isn't already running (its own ``_get_client()``
    default). Pass ``ensure_daemon=False`` for a genuinely passive,
    unattended probe (e.g. a periodic background tick) that must never start
    a daemon merely by checking whether anything is running -- this sets
    ``AGENT_BRIDGE_NO_ENSURE=1`` for the subprocess only, degrading cleanly
    to no rows when the daemon isn't already up rather than booting one.
    """
    prefix = agent_bridge_launch_prefix()
    if prefix is None:
        return []
    env = None
    if not ensure_daemon:
        env = dict(os.environ)
        env["AGENT_BRIDGE_NO_ENSURE"] = "1"
    proc = _run_capture([*prefix, "--json", "sessions"], timeout=timeout, env=env)
    if proc is None:
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = managed_rows(json.loads(proc.stdout))
    except ValueError:
        return []
    return [row for row in data if isinstance(row, dict)]


def embodiment_overlay(session: dict[str, Any] | None) -> dict[str, Any] | None:
    """Build a compact read-only overlay from a live-session dict, or None."""
    if not session:
        return None
    overlay = {k: session[k] for k in _OVERLAY_KEYS if session.get(k) is not None}
    return overlay or None


#: Session lifecycle states that still *occupy* a worktree (resumable) but are
#: not currently doing live work -- a satellite must not advertise these as an
#: active/embodied worktree (a stopped session is retired-but-resumable, not
#: "the agent is here right now").
_TERMINAL_SESSION_STATUSES = frozenset({"stopped", "ended", "failed"})


def satellite_status_snapshot(
    *, timeout: float = 3.0
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """The (``worktrees``, ``status``) pair a ``role=satellite`` federation node
    pushes on register/heartbeat (see the ``satellite-agent-exposure`` effort's
    Phase 1 item C -- "pushing each live worktree's embodiment status").

    Reads **only this machine's own** local headless sessions via
    :func:`list_local_body_sessions` (the same local ``agent-bridge --json
    sessions`` call the embodiment overlay already uses) -- no SSH, no new
    outbound reach, and nothing opened for anyone to reach *in*.
    ``ensure_daemon=False``: a periodic federation tick is a passive
    background probe, not an interactive request for accurate status, so it
    must never *boot* a local agent-bridge daemon merely to check whether
    anything is running -- it degrades to ``([], {})`` when the daemon isn't
    already up, exactly as if ``agent-bridge`` itself were absent.

    Two things the raw session list requires filtering for before it's fit to
    publish as "what's live right now": it can carry **resumable-but-stopped**
    sessions (``status`` in :data:`_TERMINAL_SESSION_STATUSES`) alongside truly
    active ones -- those are skipped, not advertised as active worktrees. And a
    worktree can appear **more than once** after a session roll (a retired
    predecessor plus its successor); since the bridge's list is newest-first,
    only the *first* row seen per ``worktree_id`` is kept so an older row can
    never silently overwrite the newer one's status. A session missing a
    resolvable ``worktree_id`` or whose overlay is empty is also skipped; an
    unreachable/absent ``agent-bridge`` degrades to ``([], {})`` exactly like
    the rest of this module's best-effort tracking.
    """
    worktrees: list[str] = []
    status: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for session in list_local_body_sessions(timeout=timeout, ensure_daemon=False):
        worktree_id = session.get("worktree_id")
        if not isinstance(worktree_id, str) or not worktree_id:
            continue
        if worktree_id in seen:
            continue
        # Mark seen BEFORE the terminal-status filter: the newest row for a
        # worktree is authoritative regardless of whether it passes the
        # live-status filter -- if the newest row is stopped/ended/failed, an
        # OLDER (and possibly still "live"-looking) row for the same worktree
        # must not be resurrected from further down the list.
        seen.add(worktree_id)
        session_status = str(session.get("status") or "").lower()
        if session_status in _TERMINAL_SESSION_STATUSES:
            continue
        overlay = embodiment_overlay(session)
        if overlay is None:
            continue
        entry = dict(overlay)
        activity = session_activity(session)
        if activity is not None:
            entry["activity"] = activity
        worktrees.append(worktree_id)
        status[worktree_id] = entry
    return worktrees, status


def session_activity(session: dict[str, Any] | None) -> str | None:
    """Map an agent-bridge session snapshot to the task activity vocabulary."""
    if not session:
        return None
    liveness = str(session.get("liveness") or "").lower()
    status = str(session.get("status") or "").lower()
    turn_state = str(session.get("turn_state") or "").lower()
    if liveness == "stalled":
        return "STALLED"
    if status == "running" and session.get("at_rest") is False and liveness != "disconnected":
        return "ACTIVE"
    # "disconnected" (agent-bridge __main__.py's own vocabulary: "DISCONNECTED
    # - transport down") must never be reported ACTIVE, however stale/live-
    # looking the rest of the snapshot's fields are -- a dead transport can
    # still carry a lingering turn_state=="running" from before it dropped,
    # particularly now that satellite_status_snapshot() can publish this
    # fleet-wide. Guarded on every ACTIVE-producing branch below, not just
    # the last one.
    if liveness != "disconnected" and (liveness == "active" or turn_state == "running"):
        return "ACTIVE"
    if status == "idle" or liveness == "idle" or turn_state == "idle":
        return "IDLE"
    if status in {"starting", "running"} and liveness not in {
        "idle",
        "stalled",
        "disconnected",
    }:
        return "ACTIVE"
    return None


def enrich_local_body_tasks(tasks: Any, reservations: Any) -> Any:
    """Overlay local headless ACP sessions using spawned reservation handles.

    Headless bodies register in ``agent-bridge sessions``, not the interactive
    ``live-sessions`` registry used by :func:`enrich_tasks`. The coordinator's
    spawned reservation is the authoritative task -> ``local-body:<session-id>``
    join. One bridge list call enriches the whole board batch.
    """
    if not isinstance(tasks, list) or not isinstance(reservations, list):
        return tasks
    task_to_session: dict[str, str] = {}
    for res in reservations:
        if not isinstance(res, dict) or res.get("state") != "spawned":
            continue
        handle = str(res.get("session_handle") or "")
        if not handle.startswith("local-body:"):
            continue
        session_id = handle.removeprefix("local-body:")
        task_id = str(res.get("task_id") or "")
        if task_id and session_id:
            task_to_session[task_id] = session_id
    if not task_to_session:
        return tasks
    sessions = list_local_body_sessions()
    by_id = {
        str(row.get("session_id")): row
        for row in sessions
        if row.get("session_id")
    }
    out = []
    for task in tasks:
        if not isinstance(task, dict) or task.get("embodiment"):
            out.append(task)
            continue
        session = by_id.get(task_to_session.get(str(task.get("id")), ""))
        overlay = embodiment_overlay(session)
        out.append({**task, "embodiment": overlay} if overlay else task)
    return out


#: The three liveness verdicts a GC reconcile acts on. ``LIVE`` and ``GONE`` are
#: *positive* answers from a working resolver; ``UNKNOWN`` means the resolver
#: could not answer (no CLI/ssh, unreachable bridge, timeout, error) -- the
#: caller must treat it as "can't tell", never as "gone".
LIVE = "live"
GONE = "gone"
UNKNOWN = "unknown"


def liveness_verdict(
    worktree: str | None,
    *,
    machine: str | None = None,
    owner_session_id: str | None = None,
    timeout: float | None = None,
) -> str:
    """Resolve a task owner's liveness to a **tri-state, identity-keyed** verdict.

    The safety crux GC depends on. It is keyed on the owner's **session
    identity**, not mere worktree occupancy -- because a worktree is reused across
    sessions, so "a session occupies the worktree" does not mean "*this task's*
    owner is alive." Two failure modes this closes: a reused worktree hiding a
    gone owner (false ``live``), and a claim-before-registration race requeuing a
    live owner (false ``gone``).

    Given the task's captured ``owner_session_id``:

    - :data:`LIVE` -- the resolver answered and the worktree's **current** live
      session **is** ``owner_session_id`` (the same owner is still there).
    - :data:`GONE` -- the resolver answered authoritatively and the worktree is
      **empty** (``{}``) or holds a **different** session id than
      ``owner_session_id`` (a new session reused the worktree; our owner is gone).
    - :data:`UNKNOWN` -- the resolver could not answer (no CLI/ssh, non-zero exit,
      timeout, unparseable/non-object output -- a possibly restarting/partial
      registry), **or** ``owner_session_id`` is not captured yet (the claim ->
      register window). GC leaves the task alone (degrade safe; never requeue on
      ignorance or an unattributable snapshot).

    This function is the shared resolver for *every* claimed/started task's
    liveness GC (:meth:`agent_dispatch.queue.TaskQueue.reconcile_liveness`), not
    only spawn-reservation-owned worktrees -- a generically claimed task's
    ``worktree`` may be an arbitrary handle with no agent-worktrees record at
    all, and an uncaptured ``owner_session_id`` can legitimately mean "claim
    not yet registered" for a still-live worker. It therefore never escalates
    an uncaptured ``owner_session_id`` to :data:`GONE` by itself, no matter
    what the bridge or the local agent-worktrees registry reports. A caller
    that positively knows a specific worktree is exclusively owned by its own
    spawn reservation (so the local agent-worktrees registry is authoritative
    for that worktree's existence) may layer an additional, narrowly-scoped
    absent-worktree check of its own on top of this result -- see
    :func:`worktree_directory_present` and its caller in
    ``supervisor.release_requested_bodies``.

    Never raises. Mirrors :func:`resolve_live_session`'s transport (passive local
    HTTP; a remote owner over ``ssh <machine> agent-bridge``; a
    registered ``role=satellite`` owner over its own pushed status instead of
    an SSH-back that would only ever time out -- see that function's matching
    branch).
    """
    if not worktree:
        return UNKNOWN
    # An owner's ``machine`` is populated from the stored ``"<machine>/<worktree>"``
    # owner string, which is non-empty for *every* claimed/started task -- local or
    # remote. Without this gate, every local task's liveness probe would shell an
    # unnecessary self-SSH loopback (visible OpenSSH window flash) instead of the
    # direct local ``agent-bridge`` call every other caller in this module already
    # takes.
    if machine is not None and not remote_dispatch.is_peer_machine(machine):
        machine = None
    if machine is None:
        data = _resolve_local_owner(worktree, timeout=timeout if timeout is not None else 3.0)
        return (
            UNKNOWN if data is None
            else _verdict_from_resolved_data(data, owner_session_id)
        )
    if machine is not None:
        satellite_entry = _satellite_entry_for(machine)
        if satellite_entry is not None:
            # A registered satellite opens no inbound listener, so an SSH-back
            # probe would only ever time out -- read its own pushed status
            # instead (see `resolve_live_session`'s matching branch and the
            # `satellite-agent-exposure` effort's Design item D). A worktree
            # absent from the pushed status is "not embodied there right now",
            # the same as the CLI's `{}` empty-registry answer below.
            data = (satellite_entry.get("status") or {}).get(worktree) or {}
            return _verdict_from_resolved_data(data, owner_session_id)
    argv = _bridge_resolve_argv(worktree, machine=machine)
    if argv is None:
        return UNKNOWN
    if timeout is None:
        timeout = 6.0 if machine else 3.0
    proc = _run_capture(argv, timeout=timeout)
    if proc is None:
        return UNKNOWN
    if proc.returncode != 0:
        return UNKNOWN  # bridge/ssh errored -- can't tell, not "gone"
    out = proc.stdout.strip()
    if not out:
        return UNKNOWN  # exit 0 but silent -- ambiguous, treat as can't-tell
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return UNKNOWN
    if not isinstance(data, dict):
        return UNKNOWN
    # The resolver answered. Without a captured owner identity we cannot safely
    # attribute the worktree's state to this task's owner -> can't-tell. This
    # holds regardless of what the resolver answered (empty or occupied): a
    # generically claimed task's worktree may have no agent-worktrees record
    # at all, and an uncaptured owner_session_id can legitimately mean "claim
    # not yet registered" for a still-live worker. A caller that knows better
    # (its own spawn-reservation-owned worktree) layers its own additional
    # check on top of this result instead -- see `worktree_directory_present`.
    return _verdict_from_resolved_data(data, owner_session_id)


def local_worktree_occupancy(worktree: str, *, timeout: float = 3.0) -> str:
    """Whether any session occupies a local worktree, as a tri-state verdict.

    Unlike :func:`liveness_verdict` this needs no captured owner identity, so it
    also covers an acquisition that never recorded a native session: :data:`LIVE`
    when Bridge reports any session, :data:`GONE` only when Bridge answered that
    the worktree is empty, and :data:`UNKNOWN` when the read failed.
    """
    data = _resolve_local_owner(worktree, timeout=timeout) if worktree else None
    if not isinstance(data, dict):
        return UNKNOWN
    return LIVE if data else GONE


def _verdict_from_resolved_data(
    data: dict[str, Any], owner_session_id: str | None
) -> str:
    """Shared tail of :func:`liveness_verdict`: turn an already-resolved
    ``{session_id: ...}``-shaped answer (or ``{}`` for "worktree empty") into
    the tri-state verdict. Shared by both the SSH-back path and the satellite
    pushed-status path so they apply identical identity-attribution rules."""
    if owner_session_id is None:
        return UNKNOWN
    if not data:
        return GONE  # empty registry: the worktree is empty -> our owner is gone
    current = data.get("session_id") or data.get("id")
    if current is None:
        return UNKNOWN  # answered but unattributable
    return LIVE if current == owner_session_id else GONE


def live_worktrees(*, timeout: float = 5.0) -> set[str] | None:
    """The set of worktree ids currently **live** on this machine.

    Shells ``agent-worktrees list --json --tracking-status active`` -- the
    active-tracking, directory-present worktrees (a pruned/finalized/orphaned
    worktree is excluded). Used by the liveness GC to reap **unowned**
    proposed/queued tasks pinned to a worktree that no longer exists (see
    :meth:`agent_dispatch.queue.TaskQueue.reap_orphaned_targets`).

    Returns ``None`` on **any** failure (no CLI, non-zero exit, timeout, empty or
    unparseable output) so the caller degrades safe -- an unresolved probe reaps
    nothing, never on ignorance. Never raises.
    """
    proc = run_agent_worktrees_capture(
        "list", "--json", "--tracking-status", "active", timeout=timeout
    )
    if proc is None:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    if not out:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    wts = data.get("worktrees", data) if isinstance(data, dict) else data
    if not isinstance(wts, list):
        return None
    return {
        str(w["id"]) for w in wts
        if isinstance(w, dict) and w.get("id")
    }


def worktree_directory_present(
    worktree: str, *, project: str | None = None, timeout: float = 5.0
) -> bool | None:
    """Whether ``worktree`` still exists on disk, per the local agent-worktrees
    registry, in **any** tracking status.

    Unlike :func:`live_worktrees` (deliberately ACTIVE-only, for orphan
    reaping), this checks presence across ``active``/``complete``/
    ``finalized``/``orphaned`` alike: a ``finalized`` worktree is explicitly
    allowed to remain fully present on disk, so an ACTIVE-only scope would
    misreport it as absent. The registry's own default listing (no ``--all``)
    already excludes rows whose directory no longer exists on disk, so a
    present row for this exact id is authoritative directory-presence
    evidence; an empty result means the directory is genuinely gone.

    ``project`` names the target project explicitly (``agent-worktrees``'
    global ``--project`` option, preceding the subcommand) -- required in
    practice for a CWD-neutral caller (a supervisor daemon's working
    directory is a service runtime dir, not necessarily the repo whose
    reservation this worktree belongs to), exactly like
    :func:`agent_dispatch.embody.project_for_task`'s callers. Omitting it
    falls back to ``agent-worktrees``' own CWD-based project discovery,
    which is only correct when the caller's CWD happens to match.

    Always passes ``--include-other-platforms``: the registry's default
    ``list`` filters to the host's *current* detected local platform, so a
    reservation created on this same host under a different local platform
    (e.g. Windows vs. WSL) would otherwise be silently omitted -- this
    function answers presence, not per-platform enumeration.

    Returns ``None`` on **any** resolver failure (no CLI, non-zero exit,
    timeout, empty or unparseable output) so the caller degrades safe --
    an unresolved probe never counts as "gone". Never raises.

    **Known residual risk (shared with** :func:`live_worktrees` **, not new
    here):** agent-worktrees' own registry reader silently skips a tracking
    record that fails to load (corrupt/partially-written YAML) rather than
    reporting it, so an empty result cannot be perfectly distinguished from
    "this exact record is transiently unreadable." This is an existing,
    platform-wide characteristic of every caller of that registry today, not
    a regression introduced by this function; closing it fully needs an
    agent-worktrees-side signal (e.g. a skipped-record count or an exact-ID
    lookup that reports "unreadable" distinctly from "absent"), which is out
    of scope for this caller to invent unilaterally.
    """
    args: list[str] = []
    if project:
        args += ["--project", project]
    args += [
        "list",
        "--json",
        "--tracking-status",
        "all",
        # A queue-recorded reservation may have been created on the same
        # host but a different local platform (e.g. Windows vs. WSL); the
        # registry's default platform filter would otherwise omit that row
        # and make a live worktree look absent. Presence, not per-platform
        # enumeration, is what this probe answers.
        "--include-other-platforms",
        "--worktree-id",
        worktree,
    ]
    proc = run_agent_worktrees_capture(*args, timeout=timeout)
    if proc is None:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    if not out:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        availability = data.get("availability")
        if isinstance(availability, dict):
            avail_status = availability.get("status")
            if isinstance(avail_status, str) and avail_status.strip().casefold() in {
                "advisory",
                "stale",
            }:
                return None
    wts = data.get("worktrees", data) if isinstance(data, dict) else data
    if not isinstance(wts, list):
        return None
    return len(wts) > 0


def enrich_task(
    task: Any,
    *,
    bridge_ok: bool | None = None,
    local: Any = _UNSET,
    _sessions: dict[tuple[str | None, str], dict[str, Any] | None] | None = None,
) -> Any:
    """Return ``task`` with an ``embodiment`` overlay when it is leased and its
    worktree resolves to a live session; otherwise return it unchanged.

    The overlay resolves against the *owner's* machine (Phase 8 Slice 8b): a
    local owner uses the passive local HTTP reader; a remote owner first uses the
    local Bridge carrier
    and resolves SSH only if that optional capability is absent. A batch caller
    (``list``) hoists machine identity and deduplicates local owner reads within that wave.
    """
    if not isinstance(task, dict) or task.get("status") not in _LEASED:
        return task
    owner = task.get("owner")
    worktree = worktree_from_owner(owner)
    if not worktree:
        return task
    machine = machine_from_owner(owner)
    if local is _UNSET:
        is_remote = remote_dispatch.is_peer_machine(machine)
    else:
        is_remote = bool(
            machine
            and local
            and machine.strip().casefold() != str(local).strip().casefold()
        )
    if is_remote:
        _sessions = None  # Keep the existing remote transport path unchanged.
    key = (machine if is_remote else None, worktree)
    if _sessions is not None and key in _sessions:
        session = _sessions[key]
    elif is_remote:
        session = resolve_live_session(worktree, machine=machine)
    else:
        if bridge_ok is None:
            bridge_ok = bridge_available()
        if not bridge_ok:
            return task
        session = resolve_live_session(worktree)
    if _sessions is not None:
        _sessions[key] = session
    overlay = embodiment_overlay(session)
    if overlay is None:
        return task
    return {**task, "embodiment": overlay}


def enrich_tasks(tasks: Any) -> Any:
    """Best-effort embodiment enrichment over a task or a list of tasks.

    Bounded by a **total** wall-clock budget (:func:`_enrich_budget`): the
    embodiment overlay is display-only, so once a batch has spent the budget
    resolving live sessions we stop probing and return the remaining leased tasks
    **unenriched** rather than let one slow/hanging bridge-or-ssh resolve wedge
    the whole ``list`` (dotfiles #1704). Each individual resolve is already
    per-call bounded (see :func:`resolve_live_session`); this caps the *aggregate*
    so total time is ~budget + at most one per-call timeout, independent of how
    many (esp. stale) leased tasks are in the lane.
    """
    if isinstance(tasks, list):
        if not any(
            isinstance(t, dict) and t.get("status") in _LEASED for t in tasks
        ):
            return tasks
        # Hoist the local Bridge and machine-identity probes once for the batch.
        bridge_ok = bridge_available()
        local = remote_dispatch.local_machine()
        deadline = time.monotonic() + _enrich_budget()
        out = []
        sessions: dict[tuple[str | None, str], dict[str, Any] | None] = {}
        for t in tasks:
            # Only leased tasks incur a (bounded) resolve; a non-leased task passes
            # through enrich_task cheaply. Skip the probe for a leased task once
            # the batch budget is spent -> leave it unenriched (display-only).
            if (
                isinstance(t, dict)
                and t.get("status") in _LEASED
                and time.monotonic() >= deadline
            ):
                out.append(t)
                continue
            out.append(
                enrich_task(t, bridge_ok=bridge_ok, local=local, _sessions=sessions)
            )
        return out
    return enrich_task(tasks)
