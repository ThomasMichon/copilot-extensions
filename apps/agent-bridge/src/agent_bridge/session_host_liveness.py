"""Boundary-aware Session Host liveness for ``SessionManager``.

Split out of ``session_manager.py`` (module-size guard) to keep the
local-vs-remote pid-alive checks, the Phase 2 (#6744) dead-session settle,
and the live-host record queries in one small, focused unit. A mixin, not
a standalone service -- it reads ``SessionManager``'s own ``_host_index``/
``_db`` state and calls its other methods (``_reap_host_record``).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any, cast

from . import queued_recovery
from .session_state import publish
from .session_status import SessionStatus

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager


class _HostLivenessMixin:
    """Boundary-aware Session Host liveness checks and settle."""

    async def _settle_exited_host_client(self, session: Session, rec: Any, client: Any) -> None:
        """Settle an observed exit without clearing a concurrently recovered host."""
        self = cast("SessionManager", self)
        async with session._lifecycle_lock:
            if self._db.retained_recovery_held(session.session_id):
                return
            def still_current() -> bool:
                return (
                    self._sessions.get(session.session_id) is session
                    and session.client is client
                    and self._host_index is not None
                    and self._host_index.get(session.session_id) == rec
                    and client.host_child_exit_code is not None
                )

            if not still_current():
                return
            with contextlib.suppress(Exception):
                await client.shutdown()
            if not still_current():
                return

            def settle() -> None:
                publish(session, client=None, status=SessionStatus.STOPPED)
                self._db.update_session_status(
                    session.session_id, SessionStatus.STOPPED.value, time.time(),
                )
                if session.event_log:
                    session.event_log.append("session_state_changed", {
                        "status": SessionStatus.STOPPED.value,
                        "host_child_exited": True,
                        "exit_code": client.host_child_exit_code,
                    })
                self._clear_disconnected_reattach_retry_state(session.session_id)

            # The session settles only once this exact launch's retirement is
            # admitted; the reap (and its exit wait) runs under the launch lock.
            if await self._reap_if_current(
                rec, "Session Host child exit observed by attached client",
            ):
                settle()

    def _rec_host_alive(self, rec: Any) -> bool:
        """Is a Session Host still alive? Boundary-aware.

        A **local** host is a local process, so ``pid_alive`` is authoritative.
        A **remote** host's ``host_pid`` is a *far-side* pid -- checking it
        against local processes is meaningless (and would randomly match an
        unrelated local pid). A remote host is instead treated as *presumed
        alive* here and **verified** by the actual forward + ATTACH probe in
        ``_reattach_one`` (which prunes on failure), so a truly-dead remote host
        is dropped when the reattach fails rather than by a bogus local pid check.
        """
        from agent_remote_driver.session_host.osutil import pid_alive
        if getattr(rec, "boundary", "local") == "local":
            return bool(pid_alive(rec.host_pid))
        return True

    def _rec_child_alive(self, rec: Any) -> bool:
        """Is the copilot child alive? Local: ``pid_alive``; remote: presumed
        (a dead remote child surfaces as the host closing on ATTACH)."""
        from agent_remote_driver.session_host.osutil import pid_alive
        if getattr(rec, "boundary", "local") == "local":
            return bool(pid_alive(rec.child_pid))
        return True

    async def settle_dead_local_session(self, session: "Session") -> bool:
        """Phase 2 (#6744): settle a session whose local host child is
        confirmed dead -- guarded by the session's own lifecycle lock (a
        concurrent resume/prompt must never observe the stale status mid-
        settle, or race the client/DB/host-record mutation, review #3142).

        Re-verifies liveness AFTER acquiring the lock, not just before: a
        concurrent resume racing to acquire the same lock first could
        already have reattached/replaced the host, so blindly reaping
        whatever record now exists would kill a freshly-live one instead of
        the stale one this caller observed (review #3142). Returns True if
        it actually settled the session (still confirmed dead under the
        lock); False if a concurrent caller already made it live again, in
        which case nothing here is touched.

        On confirmed-dead: cancels any in-flight prompt task FIRST (its own
        exception handler would otherwise unconditionally write IDLE back
        over our STOPPED -- the dead child means there is no one to signal,
        so this skips the ACP cancel and just cancels the local task,
        mirroring ``_quiesce_session``'s ``cancel_turn=False`` path), then
        clears the client (``mark_host_child_exited`` avoids hanging on a
        dead transport, mirrors ``_settle_dead_child``'s reattach-path
        settle), reaps the stale host record, persists STOPPED, and appends
        a ``session_state_changed`` event so subscribers stop seeing a
        stale RUNNING/IDLE (matching ``_settle_dead_child``'s own event)."""
        self = cast("SessionManager", self)
        async with session._lifecycle_lock:
            if self._db.retained_recovery_held(session.session_id):
                return False
            rec = self._host_index.get(session.session_id) if self._host_index else None
            if rec is None or getattr(rec, "boundary", "local") != "local":
                return False  # no longer a stale local record to settle
            if self._rec_host_alive(rec) and self._rec_child_alive(rec):
                return False  # a concurrent resume already made it live again
            from .hosted_transport_launch import hosted_reap_authorized, is_hosted_transport

            if is_hosted_transport(rec) and not await asyncio.to_thread(hosted_reap_authorized, rec):
                return False  # an unqueryable hosted launch is unknown, not dead
            task = session._prompt_task
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            client = session.client

            def settle() -> None:
                if client is not None:
                    client.mark_host_child_exited(-1)
                if session.client is client:
                    publish(session, client=None)
                publish(session, status=SessionStatus.STOPPED)
                self._db.update_session_status(
                    session.session_id, SessionStatus.STOPPED.value, time.time()
                )
                if session.event_log:
                    session.event_log.append("session_state_changed", {
                        "status": SessionStatus.STOPPED.value,
                        "local_host_child_dead": True,
                    })

            # The client and status settle only once this launch's retirement
            # is admitted; the reap (and its exit wait) runs under the launch lock.
            if not await self._reap_if_current(rec, "resume_worktree: local host child dead"):
                return False
            settle()
            return True

    def _live_host_records(self) -> list[Any]:
        """Records whose host is (boundary-appropriately) alive."""
        self = cast("SessionManager", self)
        if self._host_index is None:
            return []
        from .session_host_launch_fence import is_retiring

        return [
            r for r in self._host_index.all()
            if not is_retiring(r) and self._rec_host_alive(r)
        ]

    def _live_remote_host_sessions(self) -> set[str]:
        """Session ids backed by a live **remote** (ssh/codespace) Session Host.

        A remote host fronts a child whose turn / tool-call activity runs across
        the boundary and is **not** reflected by the local session status: a
        ``--reply-timeout`` detach, a resume-into-``[starting]``, a host reap, or
        a tunnel flap can leave the local status ``IDLE``/``STARTING`` while the
        far-side child is mid-work. So these sessions must not be judged
        idle/not-busy from local state alone (dotfiles#1633) -- the drain must
        count them and the idle reaper must not free their child. Local-boundary
        hosts are excluded (their pid + status are locally authoritative)."""
        out: set[str] = set()
        for rec in self._live_host_records():
            if getattr(rec, "boundary", "local") == "local":
                continue
            sid = getattr(rec, "session_id", None)
            if sid:
                out.add(sid)
        return out

    def heartbeat_work_pending(self) -> bool:
        """Whether any heartbeat maintenance step could act this tick.

        A conservative, in-memory superset of the sessions that
        ``note_heartbeats``, ``recover_disconnected_hosts``,
        ``refresh_host_reapable`` (including the managed-message drain
        backstop), ``retry_remote_retirements`` and ``reconcile_wedged_running``
        would touch: a RUNNING session, any session holding a client, a due
        far-side retirement, a non-terminal session with a Session Host
        record, or a due queue recovery (:mod:`queued_recovery`). A failed
        recovery can leave its session STOPPED with neither a client nor a
        Host record, and only ``refresh_host_reapable`` retries it. When this
        is False every one of those steps is a no-op, so the heartbeat skips
        them (and their host probes) safely.
        """
        self = cast("SessionManager", self)
        if self._remote_retirement_due():
            return True
        recoverable = (SessionStatus.IDLE, SessionStatus.STOPPED)
        for session in list(self._sessions.values()):
            if session.status == SessionStatus.RUNNING or session.client is not None:
                return True
            if (queued_recovery.due(session) and session.background_recovery_enabled
                    and session.status in recoverable):
                return True
        if self._host_index is None:
            return False
        terminal = {SessionStatus.FAILED, SessionStatus.ENDED}
        for rec in self._host_index.all():
            owner = self._sessions.get(rec.session_id)
            if owner is not None and owner.status not in terminal:
                return True
        return False

    def _prune_dead_hosts(self) -> None:
        """Drop records whose host is dead (local only -- remote is verified by
        the reattach probe, never by a local pid check). A session whose launch
        operation is in flight is left to it; a retiring record is left to
        :meth:`_finish_interrupted_retirements`. Runs on the event loop: the
        busy sample and the fenced retirement have no await between them.

        A hosted transport's record is never dropped on its Host's death
        alone: its child (or a sudo-wrapped tree) may survive the Host, and
        the record is its only durable custody. It is reaped through its
        custody instead (:meth:`_schedule_hosted_reap`, off the loop), which
        holds every pinned member and retires the record only once each is
        confirmed gone. ``_rec_host_alive`` reads an unqueryable process as
        dead, so that reap first requires positive, pinned exit evidence
        (:func:`hosted_reap_authorized`, off the loop); an unknown Host keeps
        its launch, unmarked and unsignalled."""
        self = cast("SessionManager", self)
        if self._host_index is None:
            return
        from .hosted_transport_launch import is_hosted_transport
        from .session_host_launch_fence import is_retiring

        for r in list(self._host_index.all()):
            if is_retiring(r) or self._rec_host_alive(r):
                continue
            if self._db.retained_recovery_held(r.session_id) or self._launch_lock_busy(r.session_id):
                continue
            if is_hosted_transport(r):
                if self._current_background_reap(r) is not None:
                    self._schedule_hosted_reap(r, "Session Host exited")
                continue
            with contextlib.suppress(Exception):
                self._fence_launch(r.session_id, r, retire=True)

    def _reserve_retiring_targets(self) -> int:
        """Restore the target lock of every retiring remote launch.

        Runs before admission opens on a claiming start, so a restarted daemon
        holds each retiring far-side launch's container/CodeSpace reservation
        (:func:`reserve_retiring_target`) before another session or a local
        CLI can take that venue. A retained or acquisition-held launch keeps
        its own custody. Returns how many reservations are held.
        """
        self = cast("SessionManager", self)
        if self._host_index is None:
            return 0
        from .session_host.host_index import is_retiring
        from .session_host_recovery_outcomes import reserve_retiring_target

        held = 0
        for r in list(self._host_index.all()):
            if is_retiring(r) and getattr(r, "boundary", "local") != "local":
                held += bool(reserve_retiring_target(self, r))
        return held

    async def _finish_interrupted_retirements(self) -> int:
        """Finish each reap interrupted after committing its ``retiring`` intent.

        A local one is reaped now (:meth:`_reap_unless_busy`). A remote one is
        noted for the heartbeat's verified far-side stop, which keeps the
        record until that stop is confirmed and honours its retry backoff; its
        target lock is reserved first (:func:`reserve_retiring_target`) and
        held until that confirmed stop releases it. Returns how many local
        retirements finished.
        """
        self = cast("SessionManager", self)
        if self._host_index is None:
            return 0
        from .session_host_launch_fence import is_retiring
        from .session_host_recovery_outcomes import reserve_retiring_target

        finished = 0
        for r in list(self._host_index.all()):
            if not is_retiring(r):
                continue
            if getattr(r, "boundary", "local") != "local":
                current = self._current_background_reap(r)
                if current is not None and is_retiring(current):
                    reserve_retiring_target(self, current)  # idempotent
                    self._note_remote_retirement(current)
                continue
            if await self._reap_unless_busy(r, "finishing an interrupted retirement"):
                finished += 1
        return finished

    def _current_background_reap(self, rec: Any) -> Any:
        self = cast("SessionManager", self)
        from .session_host.host_index import launch_identity

        sid = rec.session_id
        current = self._host_index.get(sid) if self._host_index is not None else None
        if (
            current is None or launch_identity(current) != launch_identity(rec)
            or self._db.retained_recovery_held(sid)
        ):
            return None
        return current

    async def _reap_unless_busy(self, rec: Any, reason: str, *, require_exit: bool = True) -> bool:
        """Reap ``rec`` from a background pass unless its session is busy.

        A background pass (startup reattach, the stranded-host sweep) never
        waits for a session: one whose launch operation is in flight -- its
        launch lock held, including by a launch-bound reap waiting in a
        worker thread -- is left to it and to the next pass. A legacy local
        reap takes the launch lock and joins the existing off-loop worker.
        Hosted cleanup and far-side stop retain their respective scheduling
        and evidence checks. Returns whether the reap was admitted.
        """
        self = cast("SessionManager", self)
        from .hosted_transport_launch import is_hosted_transport

        sid = rec.session_id
        if self._host_index is None or self._launch_lock_busy(sid):
            return False
        local = getattr(rec, "boundary", "local") == "local"
        if local and not is_hosted_transport(rec):
            return await self._reap_legacy_local(rec, reason)
        if self._current_background_reap(rec) is None:
            return False
        if local:
            return self._schedule_hosted_reap(rec, reason, require_exit=require_exit)
        return await self._reap_if_current(rec, reason)

    async def _reap_legacy_local(self, rec: Any, reason: str) -> bool:
        self = cast("SessionManager", self)
        from .session_launch_lock import SessionLaunchLock

        sid = rec.session_id
        session = self._sessions.get(sid)
        lock = session._lifecycle_lock if session is not None else SessionLaunchLock()
        if not await lock.acquire_if_idle():
            return False
        try:
            if self._current_background_reap(rec) is None:
                return False
            # A session rehydrated during an orphan reap starts with a
            # different lock and joins this reservation before launch admission.
            finished: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            task = asyncio.current_task()
            assert task is not None
            self._hosted_reap_tasks[sid] = (finished, lock)
            self._remote_reap_tasks.add(task)
            try:
                return await self._reap_if_current(rec, reason)
            finally:
                del self._hosted_reap_tasks[sid]
                self._remote_reap_tasks.discard(task)
                finished.set_result(None)
        finally:
            lock.release()

    def _schedule_hosted_reap(self, rec: Any, reason: str, *, require_exit: bool = True) -> bool:
        """Reap a local hosted transport's launch off the loop for a background pass.

        Its stop admits the cleanup ledger (a thread lock and a cross-process
        lease whose acquisition flushes to disk) and waits for the Host's
        exit, so it runs through :meth:`_reap_launch` -- a worker thread,
        joined through cancellation -- under the session's launch lock, never
        on the event loop. The session is registered as busy before this
        returns (no await in between), so no other background pass reaps it
        concurrently; a relaunch waits for it in :meth:`_admit_relaunch` (see
        :meth:`_await_hosted_reap`). Under the lock the record is re-read and
        reaped only while it still names the same launch. Returns ``False``
        without a running loop.
        """
        self = cast("SessionManager", self)
        from .session_launch_lock import SessionLaunchLock, detached_context

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        sid = rec.session_id
        session = self._sessions.get(sid)
        # An unloaded session has no launch lock to take: a private one keeps
        # the reap's own scope, and a later load's relaunch awaits this task.
        lock = getattr(session, "_lifecycle_lock", None) or SessionLaunchLock()
        task = detached_context().run(
            loop.create_task, self._hosted_reap(rec, reason, lock, require_exit=require_exit),
        )
        entry = (task, lock)
        self._hosted_reap_tasks[sid] = entry
        # Also an in-flight reap task, so idle exit and snapshot capture wait.
        self._remote_reap_tasks.add(task)
        task.add_done_callback(self._remote_reap_tasks.discard)
        task.add_done_callback(
            lambda _t: self._hosted_reap_tasks.pop(sid, None)
            if self._hosted_reap_tasks.get(sid) is entry else None,
        )
        return True

    async def _hosted_reap(
        self, rec: Any, reason: str, lock: Any, *, require_exit: bool = True,
    ) -> None:
        """:meth:`_schedule_hosted_reap`'s task: re-admit under ``lock``, then reap.

        With ``require_exit`` the re-read record must carry positive exit
        evidence (:func:`hosted_reap_authorized`, in a worker thread) before
        anything is marked or signalled; otherwise the launch is kept.
        """
        self = cast("SessionManager", self)
        from .hosted_transport_launch import hosted_reap_authorized
        from .session_host.host_index import launch_identity
        from .session_host.startup_index import claim_failed_startup, failed_startup_candidate
        from .session_manager import log

        sid = rec.session_id
        async with lock:
            current = self._host_index.get(sid) if self._host_index is not None else None
            if (
                current is None
                or launch_identity(current) != launch_identity(rec)
                or self._db.retained_recovery_held(sid)
            ):
                return
            if failed_startup_candidate(self, rec):
                claimed = await claim_failed_startup(self, rec)
                if claimed is None:
                    return
                rec = claimed
            elif require_exit and not await asyncio.to_thread(hosted_reap_authorized, current):
                log.warning("Hosted Session Host for %s is not confirmed gone (%s); "
                            "its launch is kept", sid, reason)
                return
            try:
                await self._reap_if_current(rec, reason)
            except Exception:
                log.warning("Background hosted reap for %s failed; retaining it", sid,
                            exc_info=True)

    async def _await_hosted_reap(self, session_id: str, own_lock: Any) -> None:
        """Wait for a background local reap of ``session_id`` not under ``own_lock``.

        A reap scheduled for this very session object takes its launch lock,
        which the caller holds, so it cannot be running and is not awaited.
        """
        self = cast("SessionManager", self)
        task, lock = self._hosted_reap_tasks.get(session_id) or (None, None)
        if task is None or task.done() or lock is own_lock:
            return
        await asyncio.wait({task})

    def _launch_lock_busy(self, session_id: str) -> bool:
        """Whether another operation holds ``session_id``'s launch lock."""
        self = cast("SessionManager", self)
        from .session_launch_lock import launch_lock_held

        task, _lock = self._hosted_reap_tasks.get(session_id) or (None, None)
        if task is not None and not task.done():
            return True
        session = self._sessions.get(session_id)
        lock = getattr(session, "_lifecycle_lock", None)
        return bool(lock is not None and lock.locked() and not launch_lock_held(session))
