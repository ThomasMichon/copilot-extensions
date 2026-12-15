"""Launch-bound Session Host mutations under one serialization model.

A Session Host launch owns more than its index record: its target and lattice
locks, its launch-pending marker, the forward and relay handles keyed by its
session, and the recovery holds that block a duplicate relaunch. All of those
are keyed by session id, so a decision taken about an old launch must never
land on a replacement. Rather than re-checking after every await, the model
makes that interleaving impossible:

1. **Per-session serialization.** Every launch-bound operation -- stop and
   end, cold drain and its settlement, forward ensure/refresh, reattach,
   liveness reap, recovery outcomes and relaunch, claim release -- holds the
   session's :class:`~.session_launch_lock.SessionLaunchLock`
   (``session._lifecycle_lock``) for its whole duration, awaits included, and
   every path that indexes a launch for the session holds it too. In this
   process no replacement can be indexed during another operation's await.
   Lock order: turn start, session launch lock, CodeSpace ownership, then the
   index mutation lock. The index lock is synchronous and never held across
   an await. Its wait (up to the index lock timeout), fresh read and flush
   block, so an async operation runs that transaction on the index writer
   thread (:mod:`.session_host.index_writer`, via
   :meth:`_fence_launch_off_loop`) while its launch lock stays held, and
   settles it on the loop right after with no await between.
2. **One commit-time compare-and-set.** Another bridge replaces a launch only
   by adopting its claim from a proven-dead owner generation. Each operation
   commits its durable mutation once, through :meth:`_fence_launch` (or its
   off-loop form): under the index lock it re-reads the file and compares
   launch identity and owner generation with the record the operation
   captured. A fresh start indexes
   its first launch before it can hold the launch lock, so an operation that
   captured "no launch" is refused by that same compare-and-set.
3. **Fail closed on absence.** A missing index in an existing root, an
   unexpected envelope or an undecodable row for the session is unknown,
   never "no launch": the fence reports pending recovery. Only provisioning a
   first launch may create the index; an absent root proves no launch and a
   strict read never creates one. Every resume first admits its session's row
   by a strict fresh read (:meth:`_admit_relaunch`), before it may reattach or
   respawn.
4. **Side effects bound to captured identity.** A reap never removes the
   lattice bridge-lock: a stale lock is retained, readers prove its liveness
   by its pid and start time, and a later write replaces it, so no removal
   can race a replacement's lock. A local process is signalled only while
   its pid still carries the recorded start-time token, and a hosted
   transport's child only through its Host. A process whose
   identity cannot be observed is never signalled blind and never counted
   as exited: exit is proven only by an OS-level liveness check bound to the
   recorded token (a pidfd or Windows process handle, or ``kill(pid, 0)``
   elsewhere), so "cannot observe" means alive or unknown. A legacy pid
   without a token is signalled as before and must likewise be proven gone.
   The signal and exit wait block (at most 0.5 s; a hosted transport's Host
   stop at most its exit grace, plus its cleanup-ledger lease and disk
   flush). A launch-bound operation
   runs them in a worker thread through :meth:`_reap_launch` while it keeps
   holding the session's launch lock, so other sessions' work continues on
   the event loop; a cancelled operation keeps the lock until that worker
   finishes. The worker is a bare executor future, not a Task, so a shutdown
   that cancels every Task cannot report it finished early. A background
   pass (the startup reattach pass and the stranded-host sweep) instead
   reaps synchronously on the loop, so its busy-lock sample and its reap
   have no await between them -- except a hosted transport's stop, which is
   never run on the loop: the pass schedules it as a task that takes the
   session's launch lock, re-checks the record and reaps through
   :meth:`_reap_launch`; the session counts as busy until it finishes and a
   relaunch waits it out.
5. **Durable intent before irreversible effects.** A local reap first commits
   a ``retiring`` marker on the record -- or, for a record already marked,
   re-admits that decision against the fresh index -- then signals, and
   retires the record only once exit is confirmed. A failure before
   signalling changes nothing; a failure after it raises with ``signalled``
   set, and the marked record keeps the cleanup obligation. Nothing adopts a
   retiring record: the startup pass and the stranded-host sweep finish it
   when no operation holds the session's launch lock, and a resume -- with
   or without an ACP session id, on every reattach or skip path -- finishes
   it before it may respawn (pending while exit is unproven). A remote
   launch is marked ``retiring`` the same way and keeps its record until its
   far-side stop is confirmed (``session_host_retirement``), so a retained
   record blocks any replacement until then. The index refuses any removal
   of a ``retiring`` record that does not declare a verified stop
   (``confirmed_stop``) of that same launch (never by session id alone), so
   a writer that read the launch before it was marked -- a recovery finding
   its authority missing, a dead-host prune -- leaves the record and its
   target reservation to the retirement. That
   reservation holds while a durable row is ``retiring`` and its stop is
   unconfirmed: the fence takes a far-side launch's venue lock before it
   commits the marker and again when a ``retiring`` row refuses a commit
   (:func:`reserve_retiring_target`), and a refusal releases a lock only
   when it proves a different launch replaced the record
   (:attr:`LaunchFencePendingError.replaced`). A launch's target locks and
   launch-pending marker are otherwise released only by the fenced
   retirement of a confirmed-exited launch. The same admitted retirement of a local launch
   clears the session's recovery holds, which no remote recovery could clear.

Anything that cannot complete the fence raises
:class:`LaunchFencePendingError`, which never adopts the launch indexed now and
leaves the session, its record and its target ownership retained. Handles are
detached under the fence (an in-memory swap) and stopped after it.
"""

from __future__ import annotations

import asyncio
import functools
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, is_dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

from .committed_cleanup import CommitWatch
from .hosted_transport_launch import is_hosted_transport, retire_hosted_record
from .session_host.host_index import is_retiring
from .session_host.index_writer import IndexJob, held_wait, index_job_outcome, run_index_job
from .session_host_recovery_outcomes import capture_launch_handles, reserve_retiring_target
from .session_manager import RemoteHostRecoveryPendingError, log

if TYPE_CHECKING:
    from .session_manager import SessionManager

__all__ = ["LaunchFencePendingError", "is_retiring", "off_loop_outcome", "run_off_loop"]

Apply = Callable[[], object]
_T = TypeVar("_T")


async def _await_worker(fn: Callable[[], _T]) -> tuple[asyncio.Future[_T], bool]:
    """Run blocking ``fn`` in a default worker thread, holding any cancellation (:func:`held_wait`)."""
    return await held_wait(fn)


async def off_loop_outcome(fn: Callable[[], _T]) -> tuple[asyncio.Future[_T], bool]:
    """``fn()`` in a worker thread: its finished future and whether a cancellation was held.

    For a caller that must settle the outcome -- say, reap what a committed
    registration describes -- before it re-raises; :func:`run_off_loop`
    discards it.
    """
    return await _await_worker(fn)


async def run_off_loop(fn: Callable[[], _T], what: str) -> _T:
    """``fn()`` in a worker thread, for a blocking reap an async caller awaits.

    An index or ledger transaction goes through the index writer
    (:func:`~.session_host.index_writer.run_index_job`) instead.

    The event loop keeps serving other sessions while it blocks. A
    cancellation is held until ``fn`` returns, so a caller's launch lock is
    never released while it may still commit, and is re-raised then (a
    failure meanwhile is logged as ``what``).
    """
    work, interrupted = await _await_worker(fn)
    if interrupted:
        if not work.cancelled() and work.exception() is not None:
            log.warning("%s failed after cancellation: %s", what, work.exception())
        raise asyncio.CancelledError
    return work.result()


@dataclass(frozen=True)
class _OpenFence:
    """A fence ready to commit: the index's compare-and-set and the effective ``apply``."""

    index: Any
    fenced: Callable[..., None]
    apply: Apply | None
    reserved: bool


class LaunchFencePendingError(RemoteHostRecoveryPendingError):
    """A launch-bound mutation was not admitted; ownership is retained.

    ``reason`` is ``lock``, ``read``, ``flush``, ``superseded`` (the expected
    launch is no longer the indexed one), ``retiring`` (a removal without a
    confirmed stop, or a replacement that would clear the marker, met a
    committed ``retiring`` marker; :attr:`superseded` too, as that retirement
    now owns the launch), ``exit`` (signalled processes did not exit) or
    ``stop`` (a reattach could not write, or durably discharge, the cancel an
    unconfirmed stop owes).
    ``standing`` is the indexed record that refused the commit, when known.
    ``signalled`` means local processes were already signalled, so the
    failure is a pending cleanup obligation rather than "no effects".
    """

    def __init__(
        self, session_id: str, reason: str, *, signalled: bool = False, standing: Any = None,
    ) -> None:
        retained = (
            "signalled processes remain a cleanup obligation" if signalled
            else "retained session and target ownership"
        )
        super().__init__(
            f"Session Host launch fence for {session_id} not admitted ({reason}); {retained}"
        )
        self.session_id = session_id
        self.reason = reason
        self.signalled = signalled
        self.standing = standing

    @property
    def superseded(self) -> bool:
        return self.reason in {"superseded", "retiring"}

    @property
    def replaced(self) -> bool:
        """A different, non-retiring launch (or none) now stands for the session.

        Only this proves the session's venue reservation is no longer the
        captured launch's to keep: a refusal by a ``retiring`` row leaves a
        stop pending, and the fence keeps that row's reservation held.
        """
        return self.reason == "superseded" and not is_retiring(self.standing)


def _is_zombie(pid: int) -> bool | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    fields = stat.rsplit(b")", 1)[-1].split()
    return bool(fields) and fields[0] == b"Z"


def _exited(pid: int, token: str | None) -> bool:
    """Whether the process pinned by ``token`` is proven gone.

    Liveness is the OS's own answer (a pidfd wait, a Windows process handle,
    else ``kill(pid, 0)``), and a live pid whose identity cannot be read is
    still the pinned process: anything unobservable counts as alive. Without
    a token any live process at ``pid`` counts as alive.
    """
    from zdd.diagnostics import lock_data_is_live

    if _is_zombie(pid):
        return True
    data: dict[str, object] = {"pid": pid}
    if token is not None:
        data["start_time"] = token
    return not lock_data_is_live(data)


def _kill_pinned(
    pins: list[tuple[int, str | None]], group: tuple[int, str] | None = None,
) -> bool:
    """Force-kill each still-recorded process in order; whether all have exited.

    Blocking (a signal, then up to 0.5 s of exit polling), so a launch-bound
    reap runs it in a worker thread (:meth:`_reap_launch`). A pid whose
    start-time token no longer matches names another process and is left
    alone. A pid whose identity cannot be read is not signalled, yet must
    still be proven gone. Without a recorded token (a legacy record) the pid
    is killed unpinned, as before, and must then be proven gone by pid
    liveness alone -- a reused pid keeps the retirement pending rather than
    passing as exited. A pid can still be reused between the token check and
    the signal; that window is the same one ``kill(2)`` always has. A signal
    that fails (a refused ``taskkill`` or ``EPERM``) is caught by the exit
    check, never trusted.

    ``group`` -- the process group a pinned Host leads, as its pid and start
    token -- is force-killed first, while its leader still proves it, with
    any descendant that left it for its own group
    (:func:`~agent_bridge.procgroup.kill_pinned_group`); if that cannot be
    done, nothing is killed. The group must then be seen empty too: the
    child's tool and MCP descendants run there, and only Linux finds them by
    parentage (Windows kills them with the Host's kill-on-close job).
    Elsewhere a launch without a group is never confirmed gone.
    """
    from agent_remote_driver.session_host.osutil import kill_pid, reap_zombie
    from zdd.diagnostics import process_start_time

    from .hosted_cleanup_pending import group_gone
    from .hosted_transport_launch import _reap_original_host
    from .procgroup import kill_pinned_group

    if group is not None and not kill_pinned_group(*group):
        return False
    watched: list[tuple[int, str | None]] = []
    for pid, token in pins:
        if not pid:
            continue
        current = process_start_time(pid) if token is not None else None
        if current is not None and current != token:
            continue
        watched.append((pid, token))
        if token is not None and current is None:
            continue
        kill_pid(pid, force=True)
        # Clear the zombie a host we parented leaves behind.
        reap_zombie(pid)
    for _ in range(25):
        if group is not None:
            _reap_original_host(*group)  # a zombie leader keeps its group alive
        if all(_exited(pid, token) for pid, token in watched) and (
            group is None or group_gone(*group)
        ):
            return group is not None or sys.platform == "win32" or sys.platform == "linux"
        time.sleep(0.02)
    return False


class _SessionHostLaunchFenceMixin:
    """The fenced commit, reap and recovery-hold helpers."""

    def _fence_launch(
        self,
        session_id: str,
        expected: Any,
        *,
        retire: bool = False,
        replacement: Any = None,
        allow_absent: bool = False,
        apply: Apply | None = None,
        confirmed_stop: bool = False,
    ) -> None:
        """Commit one launch-bound mutation only while ``expected`` is indexed.

        ``expected`` is the record (``None``: no record) the caller captured.
        ``retire`` removes it and ``replacement`` overwrites it (keeping its
        durable ownership); either is flushed before ``apply`` runs. With
        ``allow_absent`` an already-retired launch is admitted too. A
        ``retire`` of a launch marked ``retiring`` is admitted only with
        ``confirmed_stop``: the caller verified that launch's stop. ``apply``
        runs under the index lock, so it must be synchronous, must not
        re-enter the index and must only detach handles, never stop them.
        An admitted retirement of a local launch also clears the session's
        recovery holds: that launch has exited, and remote recovery has
        nothing to inspect that could ever clear them. A commit or refusal
        that leaves a ``retiring`` row standing keeps that launch's venue
        reserved (module rule 5). Raises :class:`LaunchFencePendingError`
        with nothing else changed when the fence cannot be completed.
        """
        self = cast("SessionManager", self)
        fence = self._open_fence(
            session_id, expected, retire=retire, replacement=replacement, apply=apply,
        )
        if fence is None:
            self._record_retired_host(session_id, expected, retire=retire, confirmed_stop=confirmed_stop)
            return
        from .session_host.host_index import HostIndexFenceError

        try:
            fence.fenced(
                session_id, expected, retire=retire, replacement=replacement,
                allow_absent=allow_absent, apply=fence.apply,
                owner=getattr(self, "_generation_id", "") or None,
                confirmed_stop=confirmed_stop,
            )
        except HostIndexFenceError as exc:
            raise self._fence_refused(session_id, fence, exc) from None
        self._fence_settled(session_id, fence)
        self._record_retired_host(session_id, expected, retire=retire, confirmed_stop=confirmed_stop)

    async def _fence_launch_off_loop(
        self,
        session_id: str,
        expected: Any,
        *,
        retire: bool = False,
        replacement: Any = None,
        allow_absent: bool = False,
        apply: Apply | None = None,
        confirmed_stop: bool = False,
    ) -> None:
        """:meth:`_fence_launch` for an async operation holding the session's launch lock.

        Only the index transaction -- its cross-process lock wait, fresh read,
        compare-and-set and flush -- runs on the index writer thread, as a
        data-only :class:`~.session_host.index_writer.IndexJob`, so a
        contended index never stalls the event loop. The rest stays on the
        loop: the venue reservation before the commit, and ``apply`` with the
        refusal or settlement bookkeeping right after it, with no await
        between. ``apply`` thus runs just after the index lock is released
        rather than under it; the caller's launch lock still excludes every
        other operation on the session's launch (module rule 1). A
        cancellation withdraws a transaction that has not started, which then
        settles as a ``lock`` refusal (nothing committed); one arriving after
        it started is held until it finishes. Either way the outcome is
        settled exactly as without a cancellation (``apply`` runs if it
        committed), and only then is the cancellation re-raised.
        """
        self = cast("SessionManager", self)
        fence = self._open_fence(
            session_id, expected, retire=retire, replacement=replacement, apply=apply,
        )
        if fence is None:
            self._record_retired_host(session_id, expected, retire=retire, confirmed_stop=confirmed_stop)
            return
        from .session_host.host_index import HostIndexFenceError

        work, interrupted = await index_job_outcome(IndexJob(
            fence.index, "fenced_launch", (session_id, expected), {
                "retire": retire, "replacement": replacement, "allow_absent": allow_absent,
                "apply": None, "owner": getattr(self, "_generation_id", "") or None,
                "confirmed_stop": confirmed_stop,
            },
        ))
        failure = LaunchFencePendingError(session_id, "lock") if work.cancelled() else work.exception()
        try:
            if isinstance(failure, HostIndexFenceError):
                raise self._fence_refused(session_id, fence, failure) from None
            if failure is not None:
                raise failure
            if fence.apply is not None:
                fence.apply()
            self._fence_settled(session_id, fence)
            self._record_retired_host(session_id, expected, retire=retire, confirmed_stop=confirmed_stop)
        except Exception as exc:
            if not interrupted:
                raise
            log.warning("Session Host index commit for %s failed after cancellation: %s",
                        session_id, exc)
        if interrupted:
            raise asyncio.CancelledError

    def _open_fence(
        self, session_id: str, expected: Any, *, retire: bool, replacement: Any,
        apply: Apply | None,
    ) -> _OpenFence | None:
        """Prepare one fenced commit; ``None`` when there is no index (``apply`` ran).

        Takes the venue reservation a ``retiring`` commit needs (module rule 5).
        """
        self = cast("SessionManager", self)
        if retire and expected is not None and getattr(expected, "boundary", "local") == "local":
            apply = self._clearing_local_holds(session_id, apply)
        index = self._host_index
        if index is None:
            if apply is not None:
                apply()
            return None
        fenced = getattr(index, "fenced_launch", None)
        if not callable(fenced):
            raise LaunchFencePendingError(session_id, "read")
        # A row committed (or re-admitted) as ``retiring`` keeps its venue
        # reserved until its stop is confirmed, so the reservation is taken
        # before the marker can stand. TargetLock acquisition never blocks.
        marking = replacement if replacement is not None else expected
        reserved = False
        if not retire and is_retiring(marking):
            had = self._holds_venue_lock(session_id)
            reserved = bool(reserve_retiring_target(self, marking)) and not had
        return _OpenFence(index=index, fenced=fenced, apply=apply, reserved=reserved)

    def _fence_refused(
        self, session_id: str, fence: _OpenFence, exc: Any,
    ) -> LaunchFencePendingError:
        """Settle a refused commit's venue reservation; the error to raise."""
        self = cast("SessionManager", self)
        standing = getattr(exc, "current", None)
        if is_retiring(standing):
            # The refusing row's stop is unconfirmed: it keeps the venue.
            reserve_retiring_target(self, standing)
        elif fence.reserved and exc.reason == "superseded":
            self._release_venue_lock(session_id)  # a different launch stands
        return LaunchFencePendingError(session_id, exc.reason, standing=standing)

    def _record_retired_host(
        self, session_id: str, expected: Any, *, retire: bool, confirmed_stop: bool,
    ) -> None:
        """Journal a durable child-retirement boundary after a confirmed Host reap commits."""
        if not (retire and confirmed_stop):
            return
        self = cast("SessionManager", self)
        sess = self._sessions.get(session_id)
        ev_log = getattr(sess, "event_log", None) if sess is not None else None
        if ev_log is not None:
            from .session_activity import host_record_launch_key

            ev_log.append("host_child_retired", {"launch_id": host_record_launch_key(expected)})

    def _fence_settled(self, session_id: str, fence: _OpenFence) -> None:
        """Release a reservation the committed row no longer needs."""
        self = cast("SessionManager", self)
        if fence.reserved and not is_retiring(fence.index.get(session_id)):
            self._release_venue_lock(session_id)  # admitted as already retired

    def _holds_venue_lock(self, session_id: str) -> bool:
        self = cast("SessionManager", self)
        return (
            session_id in self._container_lock_sessions
            or session_id in self._codespace_lock_sessions
        )

    def _release_venue_lock(self, session_id: str) -> None:
        """Drop a venue lock this fence call took for a marker that never stood."""
        self = cast("SessionManager", self)
        self._release_container_lock(session_id)
        self._release_codespace_lock(session_id)

    def _clearing_local_holds(self, session_id: str, apply: Apply | None) -> Apply:
        """``apply``, then drop the recovery holds of a retired local launch."""
        self = cast("SessionManager", self)

        def settle() -> None:
            if apply is not None:
                apply()
            self._remote_recovery_inconclusive.discard(session_id)
            self._remote_recovery_skipped.discard(session_id)

        return settle

    def _hold_if_current(
        self, session_id: str, inspected: Any, mark: Apply, *, allow_absent: bool = False,
    ) -> bool:
        """Set a recovery hold only while ``inspected`` is still the indexed launch.

        A late answer about a retired or replaced launch marks nothing, so it
        never holds back a healthy replacement; ``allow_absent`` keeps the hold
        for a launch retired meanwhile (only a different indexed launch is
        exempt). An index that cannot complete the fence cannot prove a
        replacement either, so the conservative hold is kept. Returns whether
        the hold was set.
        """
        try:
            self._fence_launch(session_id, inspected, allow_absent=allow_absent, apply=mark)
        except LaunchFencePendingError as exc:
            if exc.superseded:
                log.info("Session Host record for %s changed before its recovery "
                         "hold applied; leaving the current launch alone", session_id)
                return False
            mark()
        return True

    def _hold_inspected(
        self, inspected: Any, session_id: str | None = None, *,
        discard_skipped: bool = True, allow_absent: bool = False,
    ) -> bool:
        """Hold the inspected launch's recovery as inconclusive (fenced, see above).

        A retired local launch has exited, so ``allow_absent`` holds only a
        remote launch: no recovery could ever clear a local launch's hold.
        """
        self = cast("SessionManager", self)
        sid = session_id if session_id is not None else inspected.session_id
        allow_absent = allow_absent and getattr(inspected, "boundary", "local") != "local"

        def mark() -> None:
            if discard_skipped:
                self._remote_recovery_skipped.discard(sid)
            self._remote_recovery_inconclusive.add(sid)

        return self._hold_if_current(sid, inspected, mark, allow_absent=allow_absent)

    def _release_launch_targets(self, session_id: str) -> None:
        """Release a retired launch's launch-pending marker and target locks."""
        self = cast("SessionManager", self)
        self._set_container_launch_pending(session_id, False)
        self._release_container_lock(session_id)
        # Admission/teardown still owns the claim after the host dies.
        self._release_unprotected_codespace_lock(session_id)

    def _retire_index_launch(
        self, rec: Any, *, apply: Apply | None = None, confirmed_stop: bool = False,
    ) -> bool:
        """Retire ``rec`` (or settle its already-retired launch) and run ``apply``.

        ``False``: another launch is indexed, or -- without ``confirmed_stop``
        -- ``rec``'s launch is marked ``retiring``; either keeps its record,
        locks and handles. Any other fence failure raises
        :class:`LaunchFencePendingError`.
        """
        try:
            self._fence_launch(
                rec.session_id, rec, retire=True, allow_absent=True, apply=apply,
                confirmed_stop=confirmed_stop,
            )
        except LaunchFencePendingError as exc:
            if exc.superseded:
                return False
            raise
        return True

    async def _retire_index_launch_off_loop(
        self, rec: Any, *, apply: Apply | None = None, confirmed_stop: bool = False,
    ) -> bool:
        """:meth:`_retire_index_launch` with its index transaction off the event loop."""
        try:
            await self._fence_launch_off_loop(
                rec.session_id, rec, retire=True, allow_absent=True, apply=apply,
                confirmed_stop=confirmed_stop,
            )
        except LaunchFencePendingError as exc:
            if exc.superseded:
                return False
            raise
        return True

    async def _admitted_record_off_loop(self, session_id: str) -> Any:
        """:meth:`_admitted_record`, its strict read (and lock wait) on the index writer."""
        self = cast("SessionManager", self)
        index = self._host_index
        if index is None:
            return None
        if not callable(getattr(index, "admit", None)):
            raise LaunchFencePendingError(session_id, "read")
        from .session_host.host_index import HostIndexFenceError

        try:
            return await run_index_job(
                IndexJob(index, "admit", (session_id,)), f"Session Host launch read for {session_id}",
            )
        except HostIndexFenceError as exc:
            raise LaunchFencePendingError(session_id, exc.reason) from None

    def _retire_reaped_record(self, rec: Any, also: Apply | None = None) -> None:
        """Retire exactly a confirmed-reaped record, then settle its launch state.

        Callers invoke it only after :meth:`_reap_remote_launch` confirmed the
        stop, so the retirement carries ``confirmed_stop``.

        The launch's targets (:meth:`_release_launch_targets`) and ``also``
        are released inside the admitted retirement, never before it. Raises
        :class:`LaunchFencePendingError` -- never a silent success -- when the
        retirement is not admitted, so callers keep the session and its target
        ownership instead of deleting them.
        """
        self = cast("SessionManager", self)
        sid = rec.session_id

        def settle() -> None:
            self._release_launch_targets(sid)
            if also is not None:
                also()

        try:
            self._fence_launch(
                sid, rec, retire=True, allow_absent=True, apply=settle, confirmed_stop=True,
            )
        except LaunchFencePendingError as exc:
            log.warning("Session Host record retirement for %s was not admitted (%s); "
                        "retaining the session", sid, exc.reason)
            raise

    def _reap_host_record(self, rec: Any, reason: str) -> None:
        """Reap a Session Host and its child and retire the durable record.

        A **local** launch follows the durable-intent order: commit a
        ``retiring`` marker -- or re-admit an already-marked record against
        the fresh index -- (a failure here changes nothing), stop the launch
        (:func:`_stop_local_launch`) and retire the record once every process
        is confirmed gone. A pinned kill waits at most 0.5 s for exit, a
        hosted transport's Host stop at most its exit grace. A hosted
        transport's stop also admits its cleanup ledger (lock, lease and disk
        flush), so it is refused on an event loop thread before any effect
        (``lock``): run it through :meth:`_reap_launch` or a background pass's
        :meth:`_schedule_hosted_reap`. An async launch-bound caller uses
        :meth:`_reap_launch` to keep the wait off the event loop. A failure after
        signalling raises with ``signalled`` set and leaves the marked record
        as the cleanup obligation. A **remote** launch's pids live on the far
        side: its record is marked ``retiring`` the same way, with the
        captured forward and relays detached under the fence; those are then
        killed, and the far-side Host is stopped in the background. The record
        is retired -- releasing the launch's targets -- only once that stop is
        confirmed (a launch with no endpoint has nothing to stop and is
        retired at once). Raises
        :class:`LaunchFencePendingError` when the launch is not admitted, so a
        caller (holding the session's launch lock) settles its session only
        after a successful return.
        """
        self = cast("SessionManager", self)
        sid = rec.session_id
        local = getattr(rec, "boundary", "local") == "local"
        log.info(
            "Reaping Session Host for session %s (host pid=%s, child pid=%s): %s",
            sid, rec.host_pid, rec.child_pid, reason,
        )
        handles = (None, ()) if local else capture_launch_handles(self, sid)

        def settle() -> None:
            if not local:
                self._detach_launch_handles(sid, *handles)
            self._disconnected_reattach_failures.pop(sid, None)

        marked = _marked_retiring(rec)
        if not local:
            if not (getattr(rec, "endpoint", None) or {}):
                self._fence_launch(sid, rec, retire=True, allow_absent=True, apply=settle)
                self._kill_launch_handles_sync(*handles)
                return
            self._fence_launch(
                sid, rec, replacement=None if marked is rec else marked,
                allow_absent=True, apply=settle,
            )
            self._kill_launch_handles_sync(*handles)
            self._schedule_remote_reap(marked, reason)
            return
        if is_hosted_transport(rec) and _on_event_loop():
            log.warning("Hosted Session Host reap for %s requested on the event loop; "
                        "not admitted (run it off-loop)", sid)
            raise LaunchFencePendingError(sid, "lock")
        # Commit the decision -- re-commit it for a record already marked
        # retiring, perhaps read from a stale snapshot -- against the freshly
        # read index before any signal. An absent launch was retired already
        # and is not rewritten; only its still-pinned processes are reaped.
        if marked is not rec:
            self._fence_launch(sid, rec, replacement=marked, allow_absent=True)
        else:
            self._fence_launch(sid, rec, allow_absent=True)
        if not _stop_local_launch(rec):
            log.warning("Session Host processes for %s did not exit; keeping the "
                        "retiring record as a cleanup obligation", sid)
            raise LaunchFencePendingError(sid, "exit", signalled=True)
        try:
            self._fence_launch(
                sid, rec, retire=True, allow_absent=True, apply=settle, confirmed_stop=True,
            )
        except LaunchFencePendingError as exc:
            raise LaunchFencePendingError(sid, exc.reason, signalled=True) from None

    async def _reap_launch(self, rec: Any, reason: str) -> None:
        """:meth:`_reap_host_record` for an async operation holding the launch lock.

        A local reap's signal and exit wait run in a worker thread, so the
        event loop keeps serving other sessions while the caller's launch lock
        stays held. Cancellation does not cut that short: the worker is
        awaited to completion, so the lock is never released while it may
        still signal or commit, and only then is the cancellation re-raised.
        The worker is a bare executor future rather than a Task, so even a
        shutdown that cancels every Task (``asyncio.run``) cannot mark it
        finished while its thread still runs.
        A remote reap only commits and schedules loop work, so it runs inline.
        """
        if getattr(rec, "boundary", "local") != "local":
            self._reap_host_record(rec, reason)
            return
        await run_off_loop(
            functools.partial(self._reap_host_record, rec, reason),
            f"Session Host reap for {rec.session_id}",
        )

    def _admitted_record(self, session_id: str) -> Any:
        """The session's indexed launch from a strict fresh read (``None``: none).

        Rule 3 before a relaunch: unknown storage, an undecodable row or an
        index without a strict read raises :class:`LaunchFencePendingError`
        (``read``/``lock``) rather than reading as "no launch". Synchronous;
        the index lock is released before it returns.
        """
        self = cast("SessionManager", self)
        index = self._host_index
        if index is None:
            return None
        admit = getattr(index, "admit", None)
        if not callable(admit):
            raise LaunchFencePendingError(session_id, "read")
        from .session_host.host_index import HostIndexFenceError

        try:
            return admit(session_id)
        except HostIndexFenceError as exc:
            raise LaunchFencePendingError(session_id, exc.reason) from None

    async def _admit_relaunch(self, session: Any) -> Any:
        """Admit a resume of ``session``; returns its still-indexed launch.

        Under the caller's launch lock: a strict fresh read
        (:meth:`_admitted_record`), then an interrupted retirement is finished
        (:meth:`_finish_retirement`, pending while exit is unproven) and
        ``None`` is returned. A live, non-retiring launch is returned for the
        caller to reattach or retire through its own fenced path. A background
        pass's off-loop hosted reap of this session
        (:meth:`_schedule_hosted_reap`) not serialized by this lock is waited
        out first.
        """
        self = cast("SessionManager", self)
        await self._await_hosted_reap(
            session.session_id, getattr(session, "_lifecycle_lock", None),
        )
        rec = await self._admitted_record_off_loop(session.session_id)
        if rec is not None and is_retiring(rec):
            await self._finish_retirement(rec, "finishing an interrupted retirement before relaunch")
            return None
        return rec

    async def _finish_retirement(self, rec: Any, reason: str) -> None:
        """Finish ``rec``'s committed reap now, for an operation about to relaunch.

        A local launch is reaped (:meth:`_reap_launch`). A remote one is
        retired only once its far-side stop is confirmed now
        (:meth:`_finish_remote_retirement`); until then, or when another launch
        was indexed during that stop, this raises
        :class:`LaunchFencePendingError` (``exit``), so nothing respawns beside
        a far-side Host that may still run or over a replacement launch.
        """
        self = cast("SessionManager", self)
        if getattr(rec, "boundary", "local") == "local":
            await self._reap_launch(rec, reason)
            return
        reserve_retiring_target(self, rec)  # held until the stop is confirmed
        if not await self._finish_remote_retirement(rec):
            raise LaunchFencePendingError(rec.session_id, "exit")

    async def _retire_before_owned_spawn(
        self, session: Any, spawn_target: Any = None, *,
        reason: str = "replaced by a bridge-owned relaunch",
    ) -> None:
        """Retire ``session``'s still-indexed launch before a relaunch.

        ``spawn_target`` (default ``session.target``) is what the relaunch will
        launch. Callers decide hosting under the lifecycle lock first; the
        CodeSpace launch policy :func:`~.transport.spawn` also asks is asked
        here before anything is retired, so a refused relaunch leaves the
        launch in place. A spawn failing after the retirement is a failed
        relaunch, not a refusal: nothing may spawn beside the old Host.

        A resume, recreate or resync that launches a new agent -- under a local
        Session Host (:mod:`~agent_bridge.hosted_relaunch`) or as a
        bridge-owned child (``core.spawn``) -- runs only once no Session Host
        launch for the session remains: a client shutdown merely detaches from
        a Host, and a failed reattach keeps a live one indexed. Under the
        caller's launch lock an unsettled earlier launch is settled first, or
        refuses; the record is then admitted (:meth:`_admit_relaunch`), stopped
        and retired -- a local launch through :meth:`_reap_launch`. A remote
        one follows the same durable-intent order: its ``retiring`` marker is
        committed (with this daemon's forward and relays detached under that
        fence and then killed) and its retirement noted for the heartbeat
        (:meth:`retry_remote_retirements`) *before* the far-side stop is asked
        for (:meth:`_finish_retirement`). An exit that is not confirmed -- a
        lost stop response included -- raises a pending error and keeps the
        marked record and that retry obligation, so nothing spawns beside it
        and a later resume or startup finishes the retirement rather than
        adopting the launch. A remote launch without an endpoint has nothing to
        stop and is retired at once (as :meth:`_reap_host_record` does).
        """
        self = cast("SessionManager", self)
        from .hosted_transport_prepare import _settle_unsettled
        await _settle_unsettled(self, session.session_id)
        rec = await self._admit_relaunch(session)
        if rec is None:
            return
        from .venue_launch_policy import gate_raw_codespace_spawn

        await gate_raw_codespace_spawn(spawn_target or session.target)
        if getattr(rec, "boundary", "local") == "local":
            await self._reap_launch(rec, reason)
            return
        sid = rec.session_id
        handles = capture_launch_handles(self, sid)
        if not (getattr(rec, "endpoint", None) or {}):
            def retire() -> None:
                self._detach_launch_handles(sid, *handles)
                self._release_launch_targets(sid)

            await self._commit_detach(
                sid, rec, handles, apply=retire, retire=True, allow_absent=True,
            )
            return
        marked = _marked_retiring(rec)
        await self._commit_detach(
            sid, rec, handles, noted=marked,
            replacement=None if marked is rec else marked, allow_absent=True,
            apply=lambda: self._detach_launch_handles(sid, *handles),
        )
        try:
            await self._finish_retirement(marked, reason)
        except LaunchFencePendingError:
            # This attempt counts: the heartbeat retries it with backoff.
            self._retirement_book().settle(marked, done=False, now=time.monotonic())
            raise

    async def _commit_detach(
        self, sid: str, rec: Any, handles: Any, *, apply: Apply,
        noted: Any = None, **fence: Any,
    ) -> None:
        """Commit a fence whose ``apply`` detaches ``handles``, then kill them.

        Once committed no map or indexed launch owns those handles, so they
        are killed -- and a remote retirement in ``noted`` handed to the
        heartbeat -- even when a cancellation (or an error) is re-raised from
        the transaction right after its commit.
        """
        self = cast("SessionManager", self)
        watch = CommitWatch(apply)
        try:
            await self._fence_launch_off_loop(sid, rec, apply=watch, **fence)
        finally:
            if watch.committed:
                self._kill_launch_handles_sync(*handles)
                if noted is not None:
                    self._note_remote_retirement(noted)

    async def _reap_if_current(self, rec: Any, reason: str) -> bool:
        """:meth:`_reap_launch` for callers that settle on success only.

        Returns whether the reap was admitted; an unadmitted reap is logged
        and leaves the session, record and handles as they are.
        """
        try:
            await self._reap_launch(rec, reason)
        except LaunchFencePendingError as exc:
            log.warning("Session Host reap for %s was not admitted (%s); retaining it",
                        rec.session_id, exc.reason)
            return False
        return True

    async def _reap_remote_launch(
        self, session: Any, rec: Any, *, kind: str = "Remote", contain_errors: bool = False,
    ) -> None:
        """Commit ``rec``'s retirement, tear down its handles, then await its verified stop.

        An explicit stop's or end's reap follows :meth:`_retire_before_owned_spawn`'s
        durable-intent order. The caller holds the session's launch lock, so
        the handles installed now are ``rec``'s: its ``retiring`` marker is
        committed (those handles detached under that fence, then killed) and
        its retirement noted for the heartbeat (:meth:`retry_remote_retirements`)
        *before* the far-side stop is asked for. A stop that is lost,
        interrupted or unconfirmed leaves that marked record and retry
        obligation, so a later resume or startup finishes the retirement
        rather than adopting the launch. An unverified reap also marks the
        session failed -- fenced to ``rec`` -- and raises
        :class:`RemoteHostRecoveryPendingError`; a confirmed one leaves
        retiring the record (with :meth:`_retire_reaped_record`) to the
        caller. A launch without an endpoint has nothing to stop and is left
        to the caller's retirement at once (as :meth:`_reap_host_record` does).
        """
        self = cast("SessionManager", self)
        sid = rec.session_id
        handles = capture_launch_handles(self, sid)
        endpoint = getattr(rec, "endpoint", None) or {}
        marked = _marked_retiring(rec) if endpoint else rec
        await self._commit_detach(
            sid, rec, handles, noted=marked if endpoint else None,
            replacement=None if marked is rec else marked, allow_absent=True,
            apply=lambda: self._detach_launch_handles(sid, *handles),
        )
        if not endpoint:
            return
        try:
            confirmed = await self._remote_reap(marked, endpoint)
        except Exception as exc:
            if not contain_errors:
                raise
            from .session_host.ssh_endpoint import is_mesh_ssh

            # A mesh error can carry the SSH destination and raw stderr.
            log.warning(
                "Remote stop retirement failed for %s (%s)", sid, type(exc).__name__,
                exc_info=not is_mesh_ssh(getattr(rec, "boundary", None), getattr(rec, "endpoint", None)),
            )
            confirmed = False
        if not confirmed:
            # This attempt counts: the heartbeat retries it with backoff.
            self._retirement_book().settle(marked, done=False, now=time.monotonic())
            await self._fence_launch_off_loop(
                sid, marked, allow_absent=True,
                apply=lambda: self._mark_session_failed(
                    session, trigger="remote_reap_inconclusive", stop_relays=False,
                ),
            )
            raise RemoteHostRecoveryPendingError(
                f"{kind} Session Host reap is inconclusive; "
                f"retained session {sid} and target ownership"
            )
        self._retirement_book().forget(marked)  # a background retry is no longer needed


def _marked_retiring(rec: Any) -> Any:
    """A copy of ``rec`` carrying its ``retiring`` intent (``rec`` if not a dataclass).

    A copy even for a record already marked, so the fence re-commits the
    marker against the fresh index.
    """
    if not is_dataclass(rec) or isinstance(rec, type):
        return rec
    return replace(rec, extra={**(getattr(rec, "extra", None) or {}), "retiring": True})


def _stop_local_launch(rec: Any) -> bool:
    """Stop a local launch; whether every one of its processes is confirmed gone.

    A hosted command transport is stopped through its Session Host: the
    one identity-bound SIGTERM :func:`retire_hosted_record` sends makes the
    Host stop the child tree it owns, which may run as another user (a sudo
    child the bridge cannot signal), and each member is confirmed by its
    creation pin; nothing is force-killed. A retry -- the record already
    marked ``retiring`` -- re-sends that signal, which a stopping Host
    ignores, and observes once without the exit grace, so a heartbeat that
    re-checks a slow stop does not wait on it. Always off the event loop
    (:meth:`_reap_host_record` refuses a hosted stop there). Any other
    local launch has its
    child then host force-killed, each only while its pid still carries the
    recorded start-time token.
    """
    if is_hosted_transport(rec):
        return retire_hosted_record(rec, grace=0.0 if is_retiring(rec) else None).gone
    return _kill_pinned(_pins(rec), _group(rec))


def _on_event_loop() -> bool:
    """Whether the caller runs on a thread with a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _pins(rec: Any) -> list[tuple[int, str | None]]:
    """Child first: a POSIX SIGKILL of the host does not run its cleanup."""
    extra = getattr(rec, "extra", None) or {}
    return [
        (rec.child_pid, extra.get("child_process_start")),
        (rec.host_pid, extra.get("host_process_start")),
    ]


def _group(rec: Any) -> tuple[int, str] | None:
    """The process group ``rec``'s Host leads, by its pid and start token.

    A record from before group leadership was recorded is taken as a leader:
    a Session Host leads its own group outside contained tests, and the
    group's identity is checked before it is signalled.
    """
    extra = getattr(rec, "extra", None) or {}
    start = extra.get("host_process_start")
    if sys.platform == "win32" or not start or extra.get("host_group_leader") is False:
        return None
    return int(rec.host_pid), str(start)
