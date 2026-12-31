"""Host launch registration and confirmed rollback custody."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import time
from typing import TYPE_CHECKING, Any, cast

from .local_retirement_evidence import empty_slot_guard, settle_empty_slot_guard

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from .hosted_transport_launch import HostedLaunchCustody
    from .session_manager import SessionManager


class _SessionHostLaunchCustodyMixin:
    def _register_host_launch(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
    ) -> Any:
        """Index ``spawned`` for ``session_id`` synchronously; its record, or ``None``.

        For a synchronous caller; an async caller awaits
        :meth:`_register_host_launch_off_loop`.
        """
        self = cast("SessionManager", self)
        if getattr(spawned, "v2", None) is not None:
            self._note_adopted_launch(spawned.v2)
            return spawned.v2  # Journalled ``live`` by its launch; never re-registered.
        record = self._host_record(spawned, session_id, extra)
        if record is not None:
            index = cast(Any, self._host_index)
            guard = empty_slot_guard(session_id)
            if guard is None:
                index.register(record)
            else:
                index.fenced_launch(session_id, None, replacement=record)
                settle_empty_slot_guard(session_id, guard)
            self._note_adopted_launch(record)
        return record

    def _host_record(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
    ) -> Any:
        """The record that indexes ``spawned``, without writing it (``None``: no index)."""
        self = cast("SessionManager", self)
        from . import __version__
        from .session_host.host_index import HostRecord
        from .session_host.pinned_host import PinnedSpawnedHost
        from zdd.diagnostics import process_start_time

        if self._host_index is not None:
            identity = getattr(spawned, "runtime_identity", None)
            return HostRecord(
                session_id=session_id,
                port=spawned.local_port,
                host_pid=spawned.host_pid,
                child_pid=spawned.child_pid,
                host_version=__version__,
                protocol_version=spawned.protocol_version,
                state_file=spawned.state_file,
                created_at=time.time(),
                nonce=spawned.nonce,
                boundary=spawned.boundary,
                endpoint=getattr(spawned, "endpoint", {}) or {},
                owner_generation=getattr(self, "_generation_id", "") or "",
                owner_pid=os.getpid(),
                extra={
                    "remote_authority_v2": spawned.boundary != "local",
                    **({
                        "host_process_start": process_start_time(spawned.host_pid),
                        "child_process_start": process_start_time(spawned.child_pid),
                        # Whether the Host leads the group its child tree runs in.
                        **({"host_group_leader": spawned.host_group_leader}
                           if isinstance(spawned, PinnedSpawnedHost) else {}),
                    } if spawned.boundary == "local" else {}),
                    # The container or CodeSpace the launch ran in.
                    **({"runtime_identity": dict(identity)}
                       if isinstance(identity, dict) and identity else {}),
                    # A hosted transport's pinned identities and stderr log.
                    **(extra or {}),
                },
            )
        return None

    def _registration_job(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None,
    ) -> tuple[Any, Any]:
        """The record for ``spawned`` and the index writer job that registers it.

        A far-side v2 launch was journalled ``live`` before it returned
        (:mod:`.session_host.far_side_launch`): its record needs no job.
        """
        from .session_host.index_writer import IndexJob

        self = cast("SessionManager", self)
        if getattr(spawned, "v2", None) is not None:
            return spawned.v2, None
        record = self._host_record(spawned, session_id, extra)
        if record is None:
            return None, None
        if empty_slot_guard(session_id) is not None:
            return record, IndexJob(self._host_index, "fenced_launch", (session_id, None), {"replacement": record})
        return record, IndexJob(self._host_index, "register", (record,))

    async def _register_host_launch_off_loop(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
        *, startup_custody: HostedLaunchCustody | None = None,
    ) -> Any:
        """:meth:`_register_host_launch` with its index transaction on the index writer.

        For a hosted launch, whose custody reaps it when this raises. A
        cancellation withdraws a registration that has not started (nothing
        is indexed, so the custody reaps it as a launch that failed before
        registration) and is otherwise held until the launch is indexed and
        then re-raised, so the custody's reap finds the record. Either way a
        spawned Host is never left running unindexed by this bridge.
        """
        from .session_host.index_writer import IndexJob, run_index_job
        from .session_host.startup_index import finish_startup_registration

        guard = empty_slot_guard(session_id)
        record, job = self._registration_job(spawned, session_id, extra)
        if startup_custody is not None:
            writer = startup_custody.registration_writer(record)
            if writer is not None:
                manager = cast("SessionManager", self)
                await finish_startup_registration(
                    startup_custody,
                    IndexJob(manager._host_index, "register_hosted_startup", (record, writer)),
                )
                cast(Any, manager._host_index).set_local_baseline(record)
                settle_empty_slot_guard(session_id, guard)
                job = None
        if job is not None:
            await run_index_job(job, f"Session Host registration for {session_id}")
            settle_empty_slot_guard(session_id, guard)
        if startup_custody is not None:
            startup_custody.registered()
        if record is not None:
            cast("SessionManager", self)._note_adopted_launch(record)
        return record

    async def _rollback_failed_host_launch(
        self,
        spawner: Any,
        spawned: Any,
        sock: Any,
        streams: Any,
        session_id: str,
        result: dict[str, Any] | None,
    ) -> bool:
        """:meth:`_rollback_outcome`, re-raising a cancellation it held; whether confirmed."""
        confirmed, interrupted = await self._rollback_outcome(
            spawner, spawned, sock, streams, session_id, result,
        )
        if interrupted:
            raise asyncio.CancelledError
        return confirmed

    async def _rollback_outcome(
        self,
        spawner: Any,
        spawned: Any,
        sock: Any,
        streams: Any,
        session_id: str,
        result: dict[str, Any] | None,
    ) -> tuple[bool, bool]:
        """Reap a failed Host launch and remove every local holder; (confirmed, cancelled).

        A hosted transport's launch is stopped only through its custody,
        which commits the durable intent (the retiring marker and the cleanup
        hold) before it signals the pinned Host; the Host is never asked to
        terminate over its socket first. Cleanup is confirmed only once every
        member is seen to exit. A cancellation landing anywhere -- the reap,
        a close before it -- is held by that step, so this rollback still
        finishes, its irreversible reap included, and reports it for the
        caller to re-raise. ``sock`` and ``streams`` are ``None`` while the
        launch's connection is not yet open.

        A far-side v2 launch (``spawned.v2``) is owned by its journal, which
        holds it ``live`` until a verified stop releases it: it is neither
        asked to terminate over its socket nor stopped by its spawner. Only
        this bridge's holders -- the ACP streams, the socket, the forward and
        relays -- are closed, and it is never confirmed, so its caller keeps
        the session's targets.
        """
        from .committed_cleanup import run_held, step_held
        from .hosted_transport_launch import HostedLaunchCustody

        self = cast("SessionManager", self)
        hosted = isinstance(spawner, HostedLaunchCustody)
        journaled = getattr(spawned, "v2", None) is not None
        reaped: dict[str, Any] | None = None
        interrupted = False
        if hosted:
            try:
                with contextlib.suppress(Exception):
                    reaped = await spawner.reap(self, session_id, "hosted launch failed")
            except asyncio.CancelledError:
                interrupted = True
        elif sock is not None and not journaled:
            interrupted |= await step_held(lambda: sock.terminate())
        if streams is not None:
            interrupted |= await step_held(lambda: streams.aclose())
        if sock is not None:
            interrupted |= await step_held(lambda: sock.close())

        remote = getattr(spawned, "boundary", "local") != "local"
        confirmed = bool(reaped and reaped.get("reaped")) if hosted else not remote
        if not hosted and not remote:
            confirmed, cut = await _reap_unindexed_local_launch(spawned)
            interrupted = interrupted or cut
        if remote and not journaled:
            abort = getattr(spawner, "abort_spawned", None)
            if callable(abort):
                aborted, cut = await run_held(
                    lambda: abort(spawned, session_id),
                    f"Far-side stop of a failed Session Host launch for {session_id}",
                )
                confirmed = bool(aborted)
                interrupted = interrupted or cut
        interrupted |= await step_held(lambda: spawned.aclose())
        self._forwards.pop(session_id, None)
        self._relays.pop(session_id, None)
        if result is not None:
            result.update({
                "host_process_removed": confirmed,
                "child_process_removed": confirmed,
                "remote_authority_removed": confirmed,
                "forward_removed": session_id not in self._forwards,
                "relay_removed": session_id not in self._relays,
            })
        return confirmed, interrupted


class UnownedLaunch:
    """The custody of a launch no owner holds but the caller connecting it.

    Created before the spawn, it holds what the launch opens -- the Host it
    started (handed over even when the spawn's caller was cancelled, see
    :class:`~.session_host.spawner.LaunchInterrupted`), its socket and ACP
    streams, its index record -- and settles every exit of the connection
    in one of four ways:

    * indexed: the caller receives the launch, or its committed record is
      reaped (a stop left unconfirmed keeps it as a ``retiring`` record; a
      reap failing before that marker keeps its record-bound retirement
      among the unsettled launches below);
    * reaped: an unindexed launch is stopped and seen to exit;
    * retained: an unindexed launch whose stop is not confirmed raises
      :class:`~.session_host.spawner.RemoteSpawnCleanupPendingError` (a
      cancellation stays one). A local launch stays in the session's
      unsettled launches (:data:`~.hosted_transport_prepare._UNSETTLED`;
      a hosted one through its own custody),
      so the session's next launch retries the reap first and is refused
      while it cannot finish; a remote launch's pending error keeps its
      claim or lock owner holding the target;
    * journaled: a far-side v2 launch (``spawned.v2``) is owned by its
      journal, which holds it ``live`` until a verified stop releases it.
      Only this bridge's holders are closed: it is never asked to terminate,
      stopped by its spawner, retired through its record or a v1 launch
      fence, or kept among the unsettled launches. A failure raises the
      pending classification, so the caller keeps the session's targets.

    A cold-outage replacement's spawn is the one cancellation it does not
    hold: that launch's durable ``launching`` journal entry keeps it in the
    drain census and refuses another launch until it is reconciled.
    """

    def __init__(self, manager: Any, session_id: str, result: dict[str, Any] | None) -> None:
        self.manager = manager
        self.session_id = session_id
        self.result = result
        self.spawner: Any = None
        self.spawned: Any = None
        self.sock: Any = None
        self.streams: Any = None
        self.record: Any = None
        # ``None`` until nothing more is owed (see ``_settle_unsettled``).
        self.reaped: dict[str, Any] | None = None
        self._settling = False

    async def spawn(self, spawning: Awaitable[Any]) -> Any:
        """Await the launch, keeping the Host a cancelled local spawn still started."""
        from .session_host.spawner import LaunchInterrupted

        try:
            self.spawned = await spawning
        except LaunchInterrupted as interrupted:
            self.spawned = interrupted.spawned
            raise
        return self.spawned

    async def register(self, extra: dict[str, Any]) -> Any:
        """Index the launch for its caller; its record (``None`` without an index).

        A cancellation withdraws a registration that has not started and is
        held through one that has. A committed record is kept either way, so
        a rollback after this raises reaps the launch through it.
        """
        from .session_host.index_writer import index_job_outcome

        guard = empty_slot_guard(self.session_id)
        record, job = self.manager._registration_job(self.spawned, self.session_id, extra)
        if job is None:
            # No index, or a v2 launch already journalled ``live`` by its launch.
            self.record = record
            return record
        work, interrupted = await index_job_outcome(job)
        failure = None if work.cancelled() else work.exception()
        if not work.cancelled() and failure is None:
            self.record = record
            settle_empty_slot_guard(self.session_id, guard)
        if interrupted:
            raise asyncio.CancelledError
        if work.cancelled():
            raise RuntimeError(
                f"Session Host registration for {self.session_id} was not run: "
                "the index writer shut down",
            )
        if failure is not None:
            raise failure
        return record

    @property
    def local(self) -> bool:
        return getattr(self.spawned, "boundary", "local") == "local"

    @property
    def journaled(self) -> bool:
        """Whether the launch is a far-side v2 Host its journal owns."""
        return getattr(self.spawned, "v2", None) is not None

    async def roll_back(self, exc: BaseException, what: str = "start") -> None:
        """Settle the launch after ``exc`` ended its connection; at most once.

        Returns, for the caller to re-raise ``exc``, when nothing was
        launched, the launch is settled or its stop is confirmed. Raises a
        cancellation that landed meanwhile once the rollback ends, and the
        pending classification (keeping ``exc`` a cancellation if it was
        one) when the stop of an unindexed launch is not confirmed. A v2
        launch is settled as journaled, never confirmed: only its holders
        are closed, and the pending classification follows.
        """
        from .connect import CleanupPendingConnectError, ConnectError
        from .session_host.spawner import RemoteSpawnCleanupPendingError

        if self._settling or self.spawned is None:
            return
        self._settling = True
        if self.record is not None and not self.journaled:
            await self._reap_record()
            return
        manager, sid = self.manager, self.session_id
        confirmed, interrupted = await manager._rollback_outcome(
            self.spawner, self.spawned, self.sock, self.streams, sid, self.result,
        )
        if self.journaled:
            self.reaped = {"journaled": True}
        elif confirmed:
            self.reaped = {"reaped": True}
        elif self.local:
            from . import hosted_transport_prepare
            from .hosted_transport_launch import HostedLaunchCustody

            # A hosted launch is retried through its own custody, whose reap
            # keeps the durable cleanup intent; its caller may retain it too.
            hosted = isinstance(self.spawner, HostedLaunchCustody)
            hosted_transport_prepare._UNSETTLED[sid] = self.spawner if hosted else self
        if interrupted:
            raise asyncio.CancelledError
        if (
            confirmed or not isinstance(exc, Exception)
            or isinstance(exc, RemoteSpawnCleanupPendingError)
        ):
            return
        message = (
            f"Session Host {what} failed and its far-side v2 Host stays "
            f"journalled live for {sid}; retaining target ownership"
            if self.journaled else
            f"Session Host {what} failed and cleanup is inconclusive for {sid}; "
            "retaining target ownership"
        )
        if isinstance(exc, ConnectError):
            raise CleanupPendingConnectError(
                exc.stage, message, retryable=False, cause=exc,
            ) from exc
        raise RemoteSpawnCleanupPendingError(message) from exc

    async def _reap_record(self) -> None:
        """Reap the launch through its committed record; re-raise a cancellation once it ends.

        The reap is the record's fenced retirement
        (:class:`~.hosted_relaunch.LocalRetirement`). One that ends without a
        confirmed stop -- before the record's ``retiring`` marker was
        committed, or after its signal but before the processes were seen to
        exit; a registration committed under a pending cancellation, so no
        caller received the record, included -- leaves a launch that may still
        run, so that retirement stays in the session's unsettled launches
        (:data:`~.hosted_transport_prepare._UNSETTLED`): the next launch
        finishes it first and is refused while it cannot.
        """
        from . import hosted_transport_prepare
        from .committed_cleanup import run_owned, step_held
        from .hosted_relaunch import LocalRetirement

        manager, sid = self.manager, self.session_id
        retirement = LocalRetirement(self.record)

        async def abandon() -> None:
            try:
                await retirement.retire_once(manager, sid, "session start abandoned")
            finally:
                # A cancellation landing in one close must not skip the next
                # or the map removals.
                for holder, close in (
                    (self.streams, "aclose"), (self.sock, "close"), (self.spawned, "aclose"),
                ):
                    if holder is not None:
                        await step_held(getattr(holder, close))
                manager._forwards.pop(sid, None)
                manager._relays.pop(sid, None)

        try:
            interrupted = await run_owned(abandon, f"Abandoned Session Host start for {sid}")
        finally:
            if retirement.reaped is None:
                hosted_transport_prepare._UNSETTLED[sid] = retirement
        if interrupted:
            raise asyncio.CancelledError

    async def reap(self, manager: Any, session_id: str, reason: str) -> None:
        """Retry the stop of a retained local launch; :attr:`reaped` once confirmed.

        A v2 launch is never stopped here: it is settled as journaled.
        """
        if self.reaped is not None:
            return
        if self.journaled:
            self.reaped = {"journaled": True}
            return
        confirmed, interrupted = await _reap_unindexed_local_launch(self.spawned)
        if confirmed:
            self.reaped = {"reaped": True}
        if interrupted:
            raise asyncio.CancelledError


async def _reap_unindexed_local_launch(spawned: Any) -> tuple[bool, bool]:
    """Kill a never-indexed local launch's pinned child, then Host; (gone, cancelled).

    A ``TERMINATE`` over the socket reaps only the child: a Host outlives it
    and the closed front, and nothing indexed will ever reap it. Each process
    is signalled only by its creation pin (:func:`_kill_pinned`), as is the
    process group a Host that leads one runs the child's tools in. A launch
    with no pins gets only that ``TERMINATE`` (if its socket opened), which
    can fail and never stops the Host, so it is never confirmed gone and its
    holder stays retained. The kill holds a cancellation until it returns,
    so the caller can finish and re-raise it.
    """
    from .session_host.pinned_host import pinned_identities
    from .session_host_launch_fence import _kill_pinned, off_loop_outcome

    host_start, child_start, group_leader = pinned_identities(spawned)
    group = (int(spawned.host_pid), str(host_start)) if group_leader and host_start else None
    pins: list[tuple[int, str | None]] = [
        (int(pid), str(token))
        for pid, token in ((spawned.child_pid, child_start), (spawned.host_pid, host_start))
        if pid and token is not None
    ]
    if not pins:
        return False, False
    work, interrupted = await off_loop_outcome(functools.partial(_kill_pinned, pins, group))
    gone = not work.cancelled() and work.exception() is None and bool(work.result())
    return gone, interrupted
