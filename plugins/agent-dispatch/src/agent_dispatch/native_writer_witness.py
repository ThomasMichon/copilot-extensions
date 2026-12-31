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

    @staticmethod
    def _path(root: Path, attempt: str) -> Path:
        info = root.lstat()
        if (
            root.resolve(strict=True) != root or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != linux_uid() or info.st_mode & 0o022
            or not attempt or len(attempt) > 128
        ):
            raise NativePreparationError("native writer witness location is not owner-bound")
        key = hashlib.sha256(attempt.encode("utf-8")).hexdigest()
        return root / f".dispatch-writer-transfer-{key}.json"

    @classmethod
    def read(cls, root: Path, attempt: str) -> NativeWriterWitness:
        try:
            data = _read_private(cls._path(root, attempt))
        except (OSError, ValueError):
            raise NativePreparationError("native writer transfer witness is unavailable") from None
        if not isinstance(data, dict):
            raise NativePreparationError("native writer transfer witness is malformed")
        previous, successor = data.get("predecessor"), data.get("successor")
        old = Endpoint.from_dict(previous) if isinstance(previous, dict) else None
        new = Endpoint.from_dict(successor) if isinstance(successor, dict) else None
        pid, birth = data.get("owner_pid"), data.get("owner_birth")
        before, after = data.get("previous_generation"), data.get("successor_generation")
        ids = data.get("database_identities")
        if (
            old is None or new is None or type(pid) is not int or not isinstance(birth, str)
            or type(before) is not int or type(after) is not int or not 1 <= before < after < 10**19
            or not isinstance(ids, list) or len(ids) != 3
            or any(
                not isinstance(item, list) or len(item) != 2 or any(type(value) is not int for value in item)
                for item in ids
            )
        ):
            raise NativePreparationError("native writer transfer witness is malformed")
        record = cls(attempt, old, new, PeerIdentity(pid, birth, str(linux_uid())), before, after,
                     tuple((item[0], item[1]) for item in ids))
        if data != record._record() or type(data.get("schema")) is not int:
            raise NativePreparationError("native writer transfer witness does not match the attempted handback")
        return record

    def publish(self, root: Path) -> None:
        """Create and sync the witness before changing any writer marker."""
        try:
            _write_new(self._path(root, self.attempt), self._record())
        except (OSError, ValueError):
            raise NativePreparationError("native writer transfer witness is unavailable or already exists") from None

    def require(self, root: Path) -> None:
        try:
            if _read_private(self._path(root, self.attempt)) == self._record():
                return
        except (OSError, ValueError):
            pass
        raise NativePreparationError("native writer transfer witness does not match the attempted handback")
