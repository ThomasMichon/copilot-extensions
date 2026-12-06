"""Same-machine Session Host preparation and its final frontend launch owner."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..local_launch_owner import LocalLaunchOwner
    from ..retained_session_recovery import RetainedRecovery
    from .spawner import SpawnedHost


class LocalSpawner:
    """Launch a survivable local Host through the existing launcher seam."""

    boundary = "local"

    def __init__(
        self, *, unexpected_reap_seconds: float = 60.0,
        active_reap_seconds: float = 0.0, ready_timeout: float = 90.0,
    ) -> None:
        self._unexpected_reap_seconds = unexpected_reap_seconds
        self._active_reap_seconds = active_reap_seconds
        self._ready_timeout = ready_timeout

    async def spawn(
        self, child_argv: list[str], *, cwd: str | None = None,
        env: dict[str, str] | None = None, session_id: str = "",
        acquisition_launch: LocalLaunchOwner | None = None,
        recovery_operation: RetainedRecovery | None = None,
    ) -> SpawnedHost:
        from .. import __version__
        from . import spawner as core
        from .pinned_host import PinnedSpawnedHost

        nonce = core.new_nonce()
        def launch() -> SpawnedHost:
            handle = core.launch_session_host(
                child_argv, cwd=cwd, env=env, nonce=nonce,
                session_id=session_id, host_version=__version__,
                ready_timeout=self._ready_timeout,
                unexpected_reap_seconds=self._unexpected_reap_seconds,
                active_reap_seconds=self._active_reap_seconds,
                **({"acquisition_launch": acquisition_launch} if acquisition_launch is not None else {}),
                **({"retained_recovery": recovery_operation} if recovery_operation is not None else {}),
            )
            spawned = PinnedSpawnedHost(
                local_port=handle.port, host_pid=handle.host_pid, child_pid=handle.child_pid,
                protocol_version=handle.protocol_version, boundary=self.boundary,
                nonce=nonce, state_file=handle.state_file, proc=handle.proc, _refresh=None,
                # Fakes and older launchers may carry no pins: absent is None.
                host_start=getattr(handle, "host_start", None),
                child_start=getattr(handle, "child_start", None),
                host_group_leader=getattr(handle, "host_group_leader", False) is True,
            )
            if acquisition_launch is not None:
                acquisition_launch.retain_host(spawned)
            if recovery_operation is not None:
                recovery_operation.retain_host(spawned)
            return spawned

        return await asyncio.to_thread(launch)
