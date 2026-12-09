"""Host launch registration and confirmed rollback custody."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import time
from typing import TYPE_CHECKING, Any, NoReturn, cast

if TYPE_CHECKING:
    from .session_manager import SessionManager


class _SessionHostLaunchCustodyMixin:
    def _register_host_launch(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
    ) -> Any:
        self = cast("SessionManager", self)
        from . import __version__
        from .session_host.host_index import HostRecord
        from .session_host.pinned_host import PinnedSpawnedHost
        from zdd.diagnostics import process_start_time

        if self._host_index is not None:
            identity = getattr(spawned, "runtime_identity", None)
            record = HostRecord(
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
            self._host_index.register(record)
            return record
        return None

    async def _register_host_launch_off_loop(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
    ) -> Any:
        """:meth:`_register_host_launch` with its index transaction in a worker thread.

        A cancellation is held until the launch is indexed and then re-raised,
        so a spawned Host is never left running unindexed by this bridge.
        """
        from .session_host_launch_fence import run_off_loop

        return await run_off_loop(
            functools.partial(self._register_host_launch, spawned, session_id, extra),
            f"Session Host registration for {session_id}",
        )

    async def _register_unowned_host_launch(
        self, spawner: Any, spawned: Any, sock: Any, streams: Any, session_id: str,
        extra: dict[str, Any], result: dict[str, Any] | None,
    ) -> Any:
        """:meth:`_register_host_launch_off_loop` for a launch no owner holds but its caller.

        The caller receives the launch only once this returns. A cancellation
        held through the index transaction means it never will, so the launch
        is reaped first -- through the record if one committed (a stop left
        unconfirmed keeps it as a ``retiring`` obligation), otherwise like a
        failed start -- and only then is the cancellation re-raised. A failed
        registration indexes nothing that could reap the Host later, so it is
        rolled back like a failed start before the failure is raised.
        """
        from .committed_cleanup import run_owned
        from .session_host_launch_fence import off_loop_outcome

        self = cast("SessionManager", self)
        work, interrupted = await off_loop_outcome(
            functools.partial(self._register_host_launch, spawned, session_id, extra),
        )
        failed = work.cancelled() or work.exception() is not None
        if not interrupted and not failed:
            return work.result()
        record = None if failed else work.result()
        if not interrupted:
            async def rollback() -> None:
                await self._rollback_failed_host_launch(
                    spawner, spawned, sock, streams, session_id, result,
                )

            if await run_owned(rollback, f"Unregistered Session Host rollback for {session_id}"):
                raise asyncio.CancelledError
            return work.result()
        await self._abandon_unowned_launch(
            record, spawner, spawned, sock, streams, session_id, result,
        )

    async def _abandon_unowned_launch(
        self, record: Any, spawner: Any, spawned: Any, sock: Any, streams: Any,
        session_id: str, result: dict[str, Any] | None,
    ) -> NoReturn:
        """Reap a launch whose only holder, its caller, was cancelled; then re-raise.

        Through its committed ``record`` (a stop left unconfirmed keeps it as a
        ``retiring`` obligation), or like a failed start when none committed.
        Run to its end through a further cancellation (:func:`finish_owned`).
        """
        from .committed_cleanup import finish_owned, step_held

        self = cast("SessionManager", self)

        async def abandon() -> None:
            if record is None:
                await self._rollback_failed_host_launch(
                    spawner, spawned, sock, streams, session_id, result,
                )
                return
            try:
                await self._reap_launch(record, "session start cancelled")
            finally:
                # finish_owned re-raises once this ends: a cancellation landing
                # in one close must not skip the next or the map removals.
                for close in (
                    lambda: streams.aclose(), lambda: sock.close(), lambda: spawned.aclose(),
                ):
                    await step_held(close)
                self._forwards.pop(session_id, None)
                self._relays.pop(session_id, None)

        await finish_owned(abandon, f"Cancelled Session Host start for {session_id}")

    async def _rollback_failed_host_launch(
        self,
        spawner: Any,
        spawned: Any,
        sock: Any,
        streams: Any,
        session_id: str,
        result: dict[str, Any] | None,
    ) -> bool:
        """Reap a failed Host launch and remove every local holder.

        A hosted transport's launch is stopped only through its custody,
        which commits the durable intent (the retiring marker and the cleanup
        hold) before it signals the pinned Host; the Host is never asked to
        terminate over its socket first. Cleanup is confirmed only once every
        member is seen to exit. A cancellation landing anywhere -- the reap,
        a close before it (a loop shutdown cancels this rollback's task as
        well as its waiter) -- still finishes this rollback, its irreversible
        reap included, before it is re-raised.
        """
        from .committed_cleanup import run_held, step_held
        from .hosted_transport_launch import HostedLaunchCustody

        self = cast("SessionManager", self)
        hosted = isinstance(spawner, HostedLaunchCustody)
        reaped: dict[str, Any] | None = None
        interrupted = False
        if hosted:
            try:
                with contextlib.suppress(Exception):
                    reaped = await spawner.reap(self, session_id, "hosted launch failed")
            except asyncio.CancelledError:
                interrupted = True
        else:
            interrupted |= await step_held(lambda: sock.terminate())
        interrupted |= await step_held(lambda: streams.aclose())
        interrupted |= await step_held(lambda: sock.close())

        remote = getattr(spawned, "boundary", "local") != "local"
        confirmed = bool(reaped and reaped.get("reaped")) if hosted else not remote
        if not hosted and not remote:
            confirmed, cut = await _reap_unindexed_local_launch(spawned)
            interrupted = interrupted or cut
        if remote:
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
        if interrupted:
            raise asyncio.CancelledError
        return confirmed


async def _reap_unindexed_local_launch(spawned: Any) -> tuple[bool, bool]:
    """Kill a never-indexed local launch's pinned child, then Host; (gone, cancelled).

    A ``TERMINATE`` over the socket reaps only the child: a Host outlives it
    and the closed front, and nothing indexed will ever reap it. Each process
    is signalled only by its creation pin (:func:`_kill_pinned`), as is the
    process group a Host that leads one runs the child's tools in; a launch
    with no pins is left to that ``TERMINATE``, as before. The kill holds a
    cancellation until it returns, so the caller can finish and re-raise it.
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
        return True, False
    work, interrupted = await off_loop_outcome(functools.partial(_kill_pinned, pins, group))
    gone = not work.cancelled() and work.exception() is None and bool(work.result())
    return gone, interrupted
