"""One fenced primitive for every Session Host launch-bound mutation.

A Session Host launch owns more than its index record: its target and lattice
locks, its launch-pending marker, the forward and relay supervisors keyed by
its session, and the recovery holds that block a duplicate relaunch. All of
those are keyed by session id, so a late caller acting on an old launch could
otherwise tear down or release what a replacement launch -- written by this
bridge or by another bridge sharing the index file -- now owns.

:meth:`_SessionHostLaunchFenceMixin._fence_launch` is the only way to change
that state for a launch. Under the index's cross-process mutation lock it
re-reads FRESH durable state (never this process's cached copy), compares the
launch identity with the record the caller acted on, and only then applies
the mutation. Anything that cannot complete the fence -- a lock timeout, an
unreadable index (including an undecodable row for the session), a failed
flush or a different launch -- raises :class:`LaunchFencePendingError` with
nothing changed, so the session, its record and its target ownership stay
retained for a later retry.

Every site that decides across an await follows one rule:

1. capture the inspected record (and the handles installed for it);
2. await;
3. under the index lock, re-read fail-closed and compare launch identity;
4. if admitted, detach exactly the captured handles (a pure in-memory swap)
   and mutate index and session state -- nothing else runs under the lock;
5. after the lock is released, stop or kill the detached handles.

A refused fence never adopts the record indexed now: it reports pending
recovery and leaves that launch, its handles and its session state alone.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from .session_host_recovery_outcomes import capture_launch_handles
from .session_manager import RemoteHostRecoveryPendingError, log

if TYPE_CHECKING:
    from .session_manager import SessionManager

__all__ = ["LaunchFencePendingError"]

Apply = Callable[[], object]


class LaunchFencePendingError(RemoteHostRecoveryPendingError):
    """A launch-bound mutation was not admitted; ownership is retained.

    ``reason`` is ``lock``, ``read``, ``flush`` or ``superseded`` (the
    expected launch is no longer the indexed one).
    """

    def __init__(self, session_id: str, reason: str) -> None:
        super().__init__(
            f"Session Host launch fence for {session_id} not admitted ({reason}); "
            "retained session and target ownership"
        )
        self.session_id = session_id
        self.reason = reason

    @property
    def superseded(self) -> bool:
        return self.reason == "superseded"


def _remove_bridge_lock(session_id: str) -> None:
    with contextlib.suppress(Exception):
        from . import bridge_lock
        bridge_lock.remove_sync(session_id)


def _legacy_admit(
    index: Any, session_id: str, expected: Any, *,
    retire: bool, replacement: Any, allow_absent: bool,
) -> bool:
    """Compare-and-apply on an index without the fenced primitive."""
    if replacement is not None:
        admitted = bool(index.apply_if_current(session_id, expected, replacement))
    elif retire:
        admitted = bool(index.apply_if_current(session_id, expected, None))
    else:
        holds = getattr(index, "holds_launch", None)
        admitted = True if holds is None else bool(holds(session_id, expected))
    if not admitted and allow_absent:
        admitted = bool(index.holds_launch(session_id, None))
    return admitted


class _SessionHostLaunchFenceMixin:
    """Launch-fenced retirement, reap and recovery-hold helpers."""

    def _fence_launch(
        self,
        session_id: str,
        expected: Any,
        *,
        retire: bool = False,
        replacement: Any = None,
        allow_absent: bool = False,
        apply: Apply | None = None,
    ) -> None:
        """Apply one launch-bound mutation only while ``expected`` is indexed.

        ``expected`` is the record (``None``: no record) the caller acted on.
        ``retire`` removes it and ``replacement`` overwrites it (keeping its
        durable ownership); either is flushed before ``apply`` runs. With
        ``allow_absent`` an already-retired launch is admitted too. ``apply``
        runs under the index lock, so it must be synchronous and must not
        re-enter the index. Raises :class:`LaunchFencePendingError` with
        nothing changed when the fence cannot be completed.
        """
        self = cast("SessionManager", self)
        index = self._host_index
        if index is None:
            if apply is not None:
                apply()
            return
        fenced = getattr(index, "fenced_launch", None)
        if callable(fenced):
            from .session_host.host_index import HostIndexFenceError

            try:
                fenced(
                    session_id, expected, retire=retire, replacement=replacement,
                    allow_absent=allow_absent, apply=apply,
                )
            except HostIndexFenceError as exc:
                raise LaunchFencePendingError(session_id, exc.reason) from None
            return
        try:
            admitted = _legacy_admit(
                index, session_id, expected, retire=retire,
                replacement=replacement, allow_absent=allow_absent,
            )
        except Exception:
            raise LaunchFencePendingError(session_id, "read") from None
        if not admitted:
            raise LaunchFencePendingError(session_id, "superseded")
        if apply is not None:
            apply()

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
        """Hold the inspected launch's recovery as inconclusive (fenced, see above)."""
        self = cast("SessionManager", self)
        sid = session_id if session_id is not None else inspected.session_id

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

    def _retire_index_launch(self, rec: Any, *, apply: Apply | None = None) -> bool:
        """Retire ``rec`` (or settle its already-retired launch) and run ``apply``.

        ``False``: another launch is indexed; it keeps its record, locks and
        handles. Any other fence failure raises :class:`LaunchFencePendingError`.
        """
        try:
            self._fence_launch(
                rec.session_id, rec, retire=True, allow_absent=True, apply=apply,
            )
        except LaunchFencePendingError as exc:
            if exc.superseded:
                return False
            raise
        return True

    def _recheck_held(self, session_id: str, held: Any) -> Any:
        """Re-validate a launch captured before an await; never adopt another.

        Returns ``held`` while it is still indexed and ``None`` once it (or,
        for ``held=None``, nothing) is absent. A different indexed launch, or
        a fence that cannot complete, raises :class:`LaunchFencePendingError`.
        """
        if held is not None:
            try:
                self._fence_launch(session_id, held)
                return held
            except LaunchFencePendingError as exc:
                if not exc.superseded:
                    raise
        self._fence_launch(session_id, None)
        return None

    def _retire_reaped_record(self, rec: Any, also: Apply | None = None) -> None:
        """Retire exactly a confirmed-reaped record, then settle its launch state.

        Raises :class:`LaunchFencePendingError` -- never a silent success --
        when the retirement is not admitted, so callers keep the session and
        its target ownership instead of deleting them.
        """
        self = cast("SessionManager", self)
        sid = rec.session_id

        def settle() -> None:
            _remove_bridge_lock(sid)
            if also is not None:
                also()

        try:
            self._fence_launch(sid, rec, retire=True, allow_absent=True, apply=settle)
        except LaunchFencePendingError as exc:
            log.warning("Session Host record retirement for %s was not admitted (%s); "
                        "retaining the session", sid, exc.reason)
            raise

    def _reap_host_record(
        self, rec: Any, reason: str, *, remove_index: bool = True,
    ) -> Callable[[], None] | None:
        """Reap a Session Host + its child and drop the durable index record.

        Every session-keyed step runs only once the fence admits this exact
        launch, so a replacement's handles are never touched. Under the lock
        only the captured forward/relay handles are detached and the bridge
        lock and retry state settled; killing processes, tearing down the
        handles and scheduling the remote stop run after it is released.

        ``remove_index=False`` means the caller already holds the fence for
        this launch: the in-memory settle runs now and the process cleanup is
        returned for the caller to run once its fence has released the lock.

        A local Host's **child is killed first** -- a POSIX SIGTERM to the host
        does not run its cleanup, so the child could otherwise orphan -- then
        the host, then the record is retired. Raises
        :class:`LaunchFencePendingError` when the launch is not admitted.
        """
        self = cast("SessionManager", self)
        sid = rec.session_id
        boundary = getattr(rec, "boundary", "local")
        log.info(
            "Reaping Session Host for session %s (host pid=%s, child pid=%s): %s",
            sid, rec.host_pid, rec.child_pid, reason,
        )
        handles = capture_launch_handles(self, sid) if boundary != "local" else (None, ())

        def kill_local() -> None:
            from agent_remote_driver.session_host.osutil import kill_pid, reap_zombie

            kill_pid(rec.child_pid, force=True)
            kill_pid(rec.host_pid, force=True)
            # Clear the zombie a host we parented leaves behind.
            reap_zombie(rec.child_pid)
            reap_zombie(rec.host_pid)

        def settle() -> None:
            if boundary != "local":
                self._detach_launch_handles(sid, *handles)
            _remove_bridge_lock(sid)
            self._disconnected_reattach_failures.pop(sid, None)

        def cleanup() -> None:
            if boundary != "local":
                # host_pid/child_pid live on the FAR side: tear down the local
                # forward and stop the remote Host instead.
                self._kill_launch_handles_sync(*handles)
                self._schedule_remote_reap(rec, reason)

        if not remove_index:
            settle()

            def deferred() -> None:
                if boundary == "local":
                    kill_local()
                cleanup()

            return deferred
        if boundary == "local":
            # Kill only an admitted launch's processes, outside the index lock.
            self._fence_launch(sid, rec, allow_absent=True)
            kill_local()
        self._fence_launch(sid, rec, retire=True, allow_absent=True, apply=settle)
        cleanup()
        return None

    def _reap_if_current(self, rec: Any, reason: str) -> bool:
        """:meth:`_reap_host_record` for callers that settle on success only.

        Returns whether the reap was admitted; an unadmitted reap is logged
        and leaves the session, record and handles as they are.
        """
        try:
            self._reap_host_record(rec, reason)
        except LaunchFencePendingError as exc:
            log.warning("Session Host reap for %s was not admitted (%s); retaining it",
                        rec.session_id, exc.reason)
            return False
        return True

    async def _reap_remote_launch(
        self, session: Any, rec: Any, *, kind: str = "Remote", contain_errors: bool = False,
    ) -> None:
        """Tear down exactly ``rec``'s forward, then await its verified remote reap.

        The captured forward and relays are detached under the fence and
        killed after it, so a replacement's handles survive. An unverified
        reap marks the session failed -- only while the fence still admits
        ``rec``, and without touching the relays now installed -- and
        raises :class:`RemoteHostRecoveryPendingError`; the caller then
        retires the record with :meth:`_retire_reaped_record`. A launch
        replaced during the reap raises :class:`LaunchFencePendingError`
        with the replacement and the session left alone.
        """
        self = cast("SessionManager", self)
        sid = rec.session_id
        handles = capture_launch_handles(self, sid)
        self._fence_launch(
            sid, rec, allow_absent=True,
            apply=lambda: self._detach_launch_handles(sid, *handles),
        )
        self._kill_launch_handles_sync(*handles)
        try:
            confirmed = await self._remote_reap(rec, getattr(rec, "endpoint", None) or {})
        except Exception:
            if not contain_errors:
                raise
            log.warning("Remote stop retirement failed for %s", sid, exc_info=True)
            confirmed = False
        if not confirmed:
            # Only an admitted launch's session is marked; a replacement or an
            # unfinished fence leaves the session state untouched and pending.
            self._fence_launch(
                sid, rec, allow_absent=True,
                apply=lambda: self._mark_session_failed(
                    session, trigger="remote_reap_inconclusive", stop_relays=False,
                ),
            )
            raise RemoteHostRecoveryPendingError(
                f"{kind} Session Host reap is inconclusive; "
                f"retained session {sid} and target ownership"
            )
