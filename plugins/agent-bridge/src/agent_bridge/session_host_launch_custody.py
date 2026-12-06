"""Host launch registration and confirmed rollback custody."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from typing import Any


class _SessionHostLaunchCustodyMixin:
    _host_index: Any
    _forwards: dict[str, Any]
    _relays: dict[str, list[Any]]

    def _register_host_launch(
        self, spawned: Any, session_id: str, extra: dict[str, Any] | None = None,
    ) -> Any:
        from . import __version__
        from .session_host.host_index import HostRecord
        from zdd.diagnostics import process_start_time

        if self._host_index is not None:
            supplied = extra or {}
            # Start tokens identify the processes this launch started; a
            # caller that observed them at spawn time supplies them (``None``
            # included, when the identity was unavailable). Reading them again
            # here, after the ACP handshake, could adopt a replacement
            # process's token if the original exited and its pid was reused.
            identity = {
                key: process_start_time(getattr(spawned, attr))
                for key, attr in (
                    ("host_process_start", "host_pid"),
                    ("child_process_start", "child_pid"),
                )
                if spawned.boundary == "local" and key not in supplied
            }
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
                    **identity,
                    **supplied,
                },
            )
            self._host_index.register(record)
            return record
        return None

    async def _spawn_identity(self, spawner: Any, spawned: Any) -> dict[str, Any]:
        """The start tokens of a local Host and its child, observed at spawn.

        A custody that retained them when its spawn returned supplies its own
        record; otherwise they are read now, before the ACP handshake.
        """
        if getattr(spawned, "boundary", "local") != "local":
            return {}
        retained = getattr(spawner, "launch_identity", None)
        if callable(retained):
            identity = retained(spawned)
            if identity:
                return dict(identity)
        from zdd.diagnostics import process_start_time

        def read() -> dict[str, Any]:
            return {
                "host_process_start": process_start_time(spawned.host_pid),
                "child_process_start": process_start_time(spawned.child_pid),
            }

        return await asyncio.to_thread(read)

    async def _rollback_failed_host_launch(
        self,
        spawner: Any,
        spawned: Any,
        sock: Any,
        streams: Any,
        session_id: str,
        result: dict[str, Any] | None,
    ) -> bool:
        """Reap a failed Host launch and remove every local holder."""
        with contextlib.suppress(Exception):
            await sock.terminate()
        with contextlib.suppress(Exception):
            await streams.aclose()
        with contextlib.suppress(Exception):
            await sock.close()

        remote = getattr(spawned, "boundary", "local") != "local"
        confirmed = not remote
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
                "remote_authority_removed": confirmed,
                "forward_removed": session_id not in self._forwards,
                "relay_removed": session_id not in self._relays,
            })
        return confirmed
