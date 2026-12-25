"""Optional, deployment-owned read admission, outside provider query custody."""

from __future__ import annotations

import json
import subprocess
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal

from .native_command import run_observation_command
from .watch_storage import _atomic_write_json

if TYPE_CHECKING:
    from .observation_binding import NativeObservationBinding

PROTOCOL = "agent-pull-requests.read-allowance/v1"
ReadClass = Literal["inventory", "watch", "rebuild", "reconcile"]
TargetKey = tuple[str, str, int]
_REFUSALS = frozenset({
    "accounting_quarantine", "accounting_unavailable", "allowance_burst",
    "allowance_partition", "allowance_unclassified", "rolling_request_cap_exceeded",
})


@dataclass(frozen=True)
class ReadAllowanceConfig:
    rebuild_batch_size: int | None

    @classmethod
    def parse(cls, raw: object) -> ReadAllowanceConfig:
        if not isinstance(raw, dict) or set(raw) != {"protocol", "rebuild_batch_size"}:
            raise ValueError("invalid read allowance configuration")
        limit = raw["rebuild_batch_size"]
        if raw["protocol"] != PROTOCOL or (
            limit is not None and (type(limit) is not int or not 1 <= limit <= 16)
        ):
            raise ValueError("unsupported read allowance configuration")
        return cls(limit)


@dataclass(frozen=True)
class Deferral:
    reason: str
    retry_at: float | None = None


def _decision(stdout: str) -> Deferral | None:
    raw = json.loads(stdout)
    if not isinstance(raw, dict) or set(raw) != {"protocol", "allowed", "reason", "retry_at"}:
        raise ValueError("invalid read admission reply")
    if raw["protocol"] != PROTOCOL or type(raw["allowed"]) is not bool:
        raise ValueError("invalid read admission protocol")
    reason, at = raw["reason"], raw["retry_at"]
    if raw["allowed"] and reason == "" and at is None:
        return None
    if raw["allowed"] or not isinstance(reason, str) or reason not in _REFUSALS or (
        at is not None and (type(at) not in (int, float) or not 0 <= at <= 1e12)
    ):
        raise ValueError("invalid read admission decision")
    return Deferral(reason, None if at is None else float(at))


class ReadAllowance:
    def __init__(
        self, root: Path, bindings: Iterable[NativeObservationBinding], *,
        clock: Callable[[], float],
    ) -> None:
        configs = [binding.read_allowance for binding in bindings]
        selected = configs[0] if configs else None
        if any(config != selected for config in configs):
            raise ValueError("observation bindings must agree on read allowance settings")
        self.enabled = selected is not None
        self.batch_size = selected.rebuild_batch_size if selected is not None else None
        self.path = root / "read-rebuild-cursor.json"
        self.clock = clock
        self.cold: set[TargetKey] = set()
        self.reconcile: set[TargetKey] = set()
        self.hinted: set[TargetKey] = set()
        self._lock = Lock()
        self._holds: dict[tuple[str, ReadClass], Deferral] = {}
        self._cycle_deferrals: dict[tuple[str, ReadClass], Deferral] = {}

    def begin_cycle(self) -> None:
        self.cold.clear()
        self.reconcile.clear()
        self.hinted.clear()
        self._cycle_deferrals.clear()

    def classify(self, key: TargetKey) -> ReadClass:
        if key in self.hinted:
            return "watch"
        if key in self.reconcile:
            return "reconcile"
        return "rebuild" if key in self.cold else "watch"

    def classify_batch(self, keys: Iterable[TargetKey]) -> ReadClass:
        lanes = {self.classify(key) for key in keys}
        if "watch" in lanes:
            return "watch"
        return "reconcile" if "reconcile" in lanes else "rebuild"

    def authorize(
        self, binding: NativeObservationBinding, lane: ReadClass, *,
        checkpoint: Callable[[], None],
    ) -> tuple[NativeObservationBinding | None, Deferral | None]:
        if binding.read_allowance is None:
            return binding, None
        identity = binding.repository_identity
        if identity is None or binding.credential_command is None:
            raise ValueError("read allowance requires selected repository identity and command")
        bucket = (identity.provider, lane)
        checkpoint()
        with self._lock:
            held = self._cycle_deferrals.get(bucket) or self._holds.get(bucket)
            if held is not None and (
                (held.retry_at is not None and self.clock() < held.retry_at)
                or (held.retry_at is None and bucket in self._cycle_deferrals)
            ):
                self._cycle_deferrals[bucket] = held
                return None, held
        argv = (*binding.credential_command, "--read-class", lane)
        try:
            result = run_observation_command(
                [*argv, "--preview"], timeout=3, max_stdout_bytes=2048,
            )
            if result.returncode:
                raise ValueError("admission preview failed")
            denial = _decision(result.stdout)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            denial = Deferral("accounting_unavailable")
        checkpoint()
        with self._lock:
            if denial is not None:
                self._holds[bucket] = self._cycle_deferrals[bucket] = denial
            else:
                self._holds.pop(bucket, None)
        if denial is not None:
            return None, denial
        return replace(binding, credential_command=argv), None

    def deferrals(self) -> list[dict[str, object]]:
        return [
            {
                "provider": provider, "class": lane,
                "reason": denial.reason, "retry_at": denial.retry_at,
            }
            for (provider, lane), denial in sorted(self._cycle_deferrals.items())
        ]

    def select_rebuild(self, keys: list[TargetKey]) -> list[TargetKey]:
        if self.batch_size is None or not keys:
            return []
        start = 0
        try:
            with self.path.open(encoding="utf-8") as stream:
                cursor = json.loads(stream.read(4096))
            if (
                isinstance(cursor, list) and len(cursor) == 3
                and isinstance(cursor[0], str) and isinstance(cursor[1], str)
                and type(cursor[2]) is int and cursor[2] > 0
            ):
                start = bisect_right(keys, (cursor[0], cursor[1], cursor[2]))
        except (OSError, ValueError, RecursionError):
            pass
        return (keys[start:] + keys[:start])[:self.batch_size]

    def checkpoint_rebuild(self, key: TargetKey, *, checkpoint: Callable[[], None]) -> None:
        _atomic_write_json(self.path, key, before_replace=checkpoint)
