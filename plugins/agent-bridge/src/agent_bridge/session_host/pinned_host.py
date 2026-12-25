"""A locally launched Session Host with its creation-pinned identities."""

from __future__ import annotations

from dataclasses import dataclass

from .spawner import SpawnedHost


@dataclass
class PinnedSpawnedHost(SpawnedHost):
    """A :class:`SpawnedHost` whose Host and child start tokens were captured
    when each process was created (``None`` when unavailable), plus whether the
    Host leads its own process group. They are never re-derived from a pid
    later, so a reused pid can never inherit them.
    """

    host_start: str | None = None
    child_start: str | None = None
    host_group_leader: bool = False


def pinned_identities(spawned: SpawnedHost) -> tuple[str | None, str | None, bool]:
    """``spawned``'s creation-pinned Host and child tokens and group leadership.

    A Host launched without pins yields ``(None, None, False)``: nothing about
    it may be signalled by identity.
    """
    if isinstance(spawned, PinnedSpawnedHost):
        return spawned.host_start, spawned.child_start, spawned.host_group_leader
    return None, None, False
