"""Resume legacy snapshot reconciliation without restarting an overflowing pass."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any

from .federation_wire import DeltaKind, StateDeltaFrame

if TYPE_CHECKING:
    from .federation_spoke_client import FederationSpokeClient

_REPLAY_BATCH_LIMIT = 256
_REMOVAL_LIMIT = 512


class LegacySnapshotReplay:
    """Keep the per-connection replay cursor and bounded same-epoch tombstones."""

    def __init__(self) -> None:
        self.pending: deque[StateDeltaFrame] = deque()
        self._removals: dict[DeltaKind, set[str]] = {}

    def remember(
        self, kind: DeltaKind, previous: dict[str, Any], current: dict[str, Any],
    ) -> set[str]:
        retained = self._removals.setdefault(kind, set())
        retained.difference_update(current)
        # A legacy peer has no inventory delivery acknowledgement.
        new = (previous.keys() - current.keys()) - retained
        retained.update(sorted(new)[:_REMOVAL_LIMIT - len(retained)])
        return retained

    def extend(self, frames: Iterable[StateDeltaFrame]) -> None:
        self.pending.extend(frames)

    def invalidate_upsert(self, kind: DeltaKind, key: str) -> None:
        self.pending = deque(
            frame for frame in self.pending
            if not (frame.kind == kind and frame.key == key and frame.action == "upsert")
        )

    def drain(self, client: FederationSpokeClient) -> bool:
        for _ in range(min(_REPLAY_BATCH_LIMIT, client.outbound_room())):
            if not self.pending or not client.enqueue_frame(self.pending[0]):
                break
            self.pending.popleft()
        return not self.pending

    def reset_epoch(self) -> None:
        self.pending.clear()
        self._removals.clear()


def collection_deltas(
    spoke_id: str, epoch: str, kind: DeltaKind,
    previous: dict[str, dict[str, Any]], current: dict[str, dict[str, Any]],
    *, replay: bool, retained: set[str] | None = None,
) -> Iterator[StateDeltaFrame]:
    removed = (previous.keys() - current.keys()) | (retained or set())
    for key in sorted(removed):
        yield StateDeltaFrame(spoke_id=spoke_id, epoch=epoch, kind=kind, action="remove", key=key)
    for key, item in current.items():
        if replay or previous.get(key) != item:
            yield StateDeltaFrame(
                spoke_id=spoke_id, epoch=epoch, kind=kind, action="upsert", key=key, item=item,
            )
