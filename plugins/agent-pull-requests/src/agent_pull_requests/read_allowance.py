"""Optional, deployment-owned read admission, outside provider query custody."""

from __future__ import annotations

import json
import stat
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
REBUILD_CURSOR = "read-rebuild-cursor.json"
_UNTIMED_RETRY_SECONDS = 30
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


def decode_decision(raw: object) -> Deferral | None:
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


def matching_config(bindings: Iterable[NativeObservationBinding]) -> ReadAllowanceConfig | None:
    configs = [binding.read_allowance for binding in bindings]
    selected = configs[0] if configs else None
    if any(config != selected for config in configs):
        raise ValueError("observation bindings must agree on read allowance settings")
    return selected


class NativeAdmissionDeferred(ValueError):
    """A typed native refusal backed by complete proof of earlier query outcomes."""

    def __init__(self, denial: Deferral) -> None:
        super().__init__(denial.reason)
        self.denial = denial


def prove_native_deferral(
    raw: object, *, attempts: int, credential_attempts: int, completed: int,
    quota: object, backoff: object,
) -> Deferral:
    """Every request except the locally denied one has validated quota evidence."""
    denial = decode_decision(raw)
    if (
        denial is None or attempts != credential_attempts or attempts != completed + 1
        or (quota is not None) != bool(completed) or backoff is not None
    ):
        raise ValueError("local admission refusal lacks settled query evidence")
    return denial


class ReadAllowance:
    def __init__(
        self, root: Path, bindings: Iterable[NativeObservationBinding], *,
        clock: Callable[[], float],
    ) -> None:
        selected = matching_config(bindings)
        self.enabled = selected is not None
        self.batch_size = selected.rebuild_batch_size if selected is not None else None
        self.path = root / REBUILD_CURSOR
        self.clock = clock
        self.cold: set[TargetKey] = set()
        self.reconcile: set[TargetKey] = set()
        self.hinted: set[TargetKey] = set()
        self._lock = Lock()
        self._holds: dict[tuple[tuple[str, ...], ReadClass], tuple[Deferral, float]] = {}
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
        bucket = (binding.credential_command, lane)
        status_bucket = (identity.provider, lane)
        checkpoint()
        with self._lock:
            held = self._holds.get(bucket)
            if held is not None and self.clock() < held[1]:
                self._cycle_deferrals[status_bucket] = held[0]
                return None, held[0]
        argv = (*binding.credential_command, "--read-class", lane)
        try:
            result = run_observation_command(
                [*argv, "--preview"], timeout=3, max_stdout_bytes=2048,
            )
            if result.returncode:
                raise ValueError("admission preview failed")
            denial = decode_decision(json.loads(result.stdout))
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            denial = Deferral("accounting_unavailable")
        checkpoint()
        if denial is not None:
            self.record_deferral(binding, lane, denial)
            return None, denial
        with self._lock:
            self._holds.pop(bucket, None)
        return replace(binding, credential_command=argv), None

    def record_deferral(
        self, binding: NativeObservationBinding, lane: ReadClass, denial: Deferral,
    ) -> None:
        identity, argv = binding.repository_identity, binding.credential_command
        if identity is None or argv is None:
            raise ValueError("deferred read lacks a selected repository binding")
        if argv[-2:] == ("--read-class", lane):
            argv = argv[:-2]
        retry = (
            denial.retry_at if denial.retry_at is not None
            else self.clock() + _UNTIMED_RETRY_SECONDS
        )
        with self._lock:
            self._holds[(argv, lane)] = (denial, retry)
            self._cycle_deferrals[(identity.provider, lane)] = denial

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
        self._validate_cursor_target()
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
        def check() -> None:
            checkpoint()
            self._validate_cursor_target()

        _atomic_write_json(self.path, key, before_replace=check)

    def _validate_cursor_target(self) -> None:
        try:
            mode = self.path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise ValueError("rebuild cursor requires a regular storage path")
