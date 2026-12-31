"""Small durable evidence of the exact authorized writer-transfer attempt."""

from __future__ import annotations

import hashlib
import stat
from dataclasses import dataclass
from pathlib import Path

from zdd.native_passive import _read_private, _write_new
from zdd.native_passive_unit import NativePreparationError, linux_uid
from zdd.private_protocol import PeerIdentity
from zdd.routing import Endpoint


@dataclass(frozen=True)
class NativeWriterWitness:
    attempt: str
    old: Endpoint
    successor: Endpoint
    owner: PeerIdentity
    previous_generation: int
    successor_generation: int
    identities: tuple[tuple[int, int], ...]

    def _record(self) -> dict[str, object]:
        return {
            "schema": 1,
            "attempt": self.attempt,
            "predecessor": self.old.to_dict(),
            "successor": self.successor.to_dict(),
            "owner_pid": self.owner.pid,
            "owner_birth": self.owner.start_time,
            "previous_generation": self.previous_generation,
            "successor_generation": self.successor_generation,
            "database_identities": [list(identity) for identity in self.identities],
        }

    def _path(self, root: Path) -> Path:
        info = root.lstat()
        if (
            root.resolve(strict=True) != root or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != linux_uid() or info.st_mode & 0o022
            or not self.attempt or len(self.attempt) > 128
        ):
            raise NativePreparationError("native writer witness location is not owner-bound")
        key = hashlib.sha256(self.attempt.encode("utf-8")).hexdigest()
        return root / f".dispatch-writer-transfer-{key}.json"

    def publish(self, root: Path) -> None:
        """Create and sync the witness before changing any writer marker."""
        try:
            _write_new(self._path(root), self._record())
        except (OSError, ValueError):
            raise NativePreparationError("native writer transfer witness is unavailable or already exists") from None

    def require(self, root: Path) -> None:
        try:
            if _read_private(self._path(root)) == self._record():
                return
        except (OSError, ValueError):
            pass
        raise NativePreparationError("native writer transfer witness does not match the attempted handback")
