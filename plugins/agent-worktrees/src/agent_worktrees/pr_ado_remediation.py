"""Consumed-before-write state for bounded native PR remediation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .handoff_trace import _append_lock
from .registry_paths import registry_path
from .tracking import _atomic_write


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


class RemediationError(ValueError):
    """A refused or uncertain remediation, never an automatic retry instruction."""


class Ledger:
    def __init__(self, target: str, *, state_dir: Path | None = None) -> None:
        root = state_dir if state_dir is not None else registry_path("pr-remediation")
        self.path = Path(root) / (target + ".json")
        self.lock_path = self.path.with_suffix(".lock")
        self.target = target
        self.records: dict[str, dict[str, Any]] = {}

    @contextmanager
    def locked(self) -> Iterator[Ledger]:
        with _append_lock(self.lock_path):
            if self.path.exists():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    if (not isinstance(data, dict) or data.get("version") not in (1, 2)
                            or data.get("target") != self.target
                            or not isinstance(data.get("records"), dict)):
                        raise ValueError()
                    self.records = data["records"]
                    for key, row in self.records.items():
                        if (not isinstance(key, str) or not isinstance(row, dict)
                                or row.get("state") not in ("in_flight", "unknown", "verified")
                                or not isinstance(row.get("request_hash"), str)
                                or len(row["request_hash"]) != 64
                                or any(c not in "0123456789abcdef" for c in row["request_hash"])):
                            raise ValueError()
                except (ValueError, OSError) as exc:
                    raise RemediationError("Remediation ledger is corrupt or unreadable; refusing writes") from exc
            yield self

    def save(self) -> None:
        # Runtimes that predate per-build requeue records read only version 1
        # and key expiry per head, so they cannot see a per-build reservation.
        # Version 2 makes them refuse the ledger instead of requeueing again.
        version = 2 if any("build_id" in row for row in self.records.values()) else 1
        _atomic_write(self.path, json.dumps({
            "version": version, "target": self.target, "records": self.records,
        }, sort_keys=True))
        with self.path.open("r+b") as stream:
            os.fsync(stream.fileno())
        if os.name != "nt":
            descriptor = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def consume(self, key: str, request_hash: str, **metadata: Any) -> None:
        if key in self.records:
            raise RemediationError("Remediation already consumed; reconcile without another write")
        self.records[key] = {"state": "in_flight", "request_hash": request_hash, **metadata}
        self.save()

    def update(self, key: str, **fields: Any) -> None:
        self.records[key].update(fields)
        self.save()
