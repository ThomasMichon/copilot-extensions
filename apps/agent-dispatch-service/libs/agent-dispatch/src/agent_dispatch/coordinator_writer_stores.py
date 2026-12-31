"""Coordinator custody for separate task, worktree steering and relay databases."""

from __future__ import annotations

import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .queue_worktree_steering import WorktreeSteerStore
from .queue_writer_epoch import (
    QueueWriterAccess, QueueWriterEpoch, WriterEpochRefused, advance_enrolled_writer_epochs, require_unenrolled_queue,
)
from .worktree_status_relay import WorktreeStatusRelayStore


def _side_paths(database: Path) -> tuple[Path, Path]:
    return database.with_name("worktree-steers.sqlite3"), database.with_name("worktree-status-relay.sqlite3")


def require_ordinary_side_stores(database: Path) -> None:
    for path in _side_paths(database):
        require_unenrolled_queue(path)


@dataclass(frozen=True)
class CoordinatorStoreAccess:
    queue: QueueWriterAccess
    steering: QueueWriterAccess
    status: QueueWriterAccess


@dataclass(frozen=True)
class CoordinatorWriterStores:
    queue: QueueWriterEpoch

    @property
    def side_epochs(self) -> tuple[QueueWriterEpoch, QueueWriterEpoch]:
        steering, status = _side_paths(self.queue.database)
        return QueueWriterEpoch(steering, self.queue.generation), QueueWriterEpoch(status, self.queue.generation)

    def identities(self) -> tuple[tuple[int, int], ...]:
        identities: list[tuple[int, int]] = []
        try:
            for epoch in (self.queue, *self.side_epochs):
                info = epoch.database.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise WriterEpochRefused("native coordinator needs existing regular databases")
                identities.append((info.st_dev, info.st_ino))
        except OSError:
            raise WriterEpochRefused("native coordinator database set is unavailable") from None
        if len(set(identities)) != len(identities):
            raise WriterEpochRefused("native coordinator databases must be physically distinct")
        return tuple(identities)

    @contextmanager
    def checkout(self, expected: tuple[tuple[int, int], ...]) -> Iterator[None]:
        """Check all independent committed epochs before any startup mutation."""
        with ExitStack() as stack:
            for epoch in (self.queue, *self.side_epochs):
                stack.enter_context(closing(epoch.acquire()))
            if self.identities() != expected:
                raise WriterEpochRefused("native coordinator database set changed")
            yield

    def transfer_to(
        self, expected: tuple[tuple[int, int], ...], *, generation: int, before_publication: Callable[[], None],
    ) -> None:
        databases = (self.queue.database, *(epoch.database for epoch in self.side_epochs))
        advance_enrolled_writer_epochs(
            tuple(zip(databases, expected, strict=True)), previous=self.queue.generation,
            successor=generation, before_publication=before_publication,
        )


def coordinator_side_stores(
    database: Path, writers: CoordinatorStoreAccess | None,
) -> tuple[WorktreeStatusRelayStore, WorktreeSteerStore]:
    steering, status = _side_paths(database)
    if writers is None:
        require_ordinary_side_stores(database)
        return WorktreeStatusRelayStore(status), WorktreeSteerStore(steering)
    if database != writers.queue.database:
        raise WriterEpochRefused("coordinator side stores do not match the selected queue")
    return WorktreeStatusRelayStore(status, writer_epoch=writers.status), WorktreeSteerStore(
        steering, writer_epoch=writers.steering,
    )
