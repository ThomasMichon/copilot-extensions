"""Host launch registration and confirmed rollback custody."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .session_manager import SessionManager


class _SessionHostLaunchCustodyMixin:
    def _register_host_launch(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
    ) -> Any:
        self = cast("SessionManager", self)
        from . import __version__
        from .session_host.host_index import HostRecord
        from zdd.diagnostics import process_start_time

        if self._host_index is not None:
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
                    } if spawned.boundary == "local" else {}),
                    # A hosted transport's pinned identities and stderr log.
                    **(extra or {}),
                },
            )
            self._host_index.register(record)
            return record
        return None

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
        member is seen to exit. A cancellation during that reap (which keeps
        its outcome) still finishes this rollback before it is re-raised.
        """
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
            with contextlib.suppress(Exception):
                await sock.terminate()
        with contextlib.suppress(Exception):
            await streams.aclose()
        with contextlib.suppress(Exception):
            await sock.close()

        remote = getattr(spawned, "boundary", "local") != "local"
        confirmed = bool(reaped and reaped.get("reaped")) if hosted else not remote
        if remote:
            abort = getattr(spawner, "abort_spawned", None)
            if callable(abort):
                try:
                    confirmed = bool(await abort(spawned, session_id))
                except Exception:
                    confirmed = False
        with contextlib.suppress(Exception):
            await spawned.aclose()
        self._forwards.pop(session_id, None)
        self._relays.pop(session_id, None)
        if result is not None:
            result.update({
                "host_process_removed": confirmed,
                "child_process_removed": confirmed,
                # No step removes a far-side authority file: it stays after
                # any Host exit, and recovery settles a record whose launch
                # is gone as dead. Removal is reported only where no remote
                # record exists; the process fields above confirm the exit.
                "remote_authority_removed": not remote,
                "forward_removed": session_id not in self._forwards,
                "relay_removed": session_id not in self._relays,
            })
        if interrupted:
            raise asyncio.CancelledError
        return confirmed
