"""Optional, deployment-owned read admission, outside provider query custody."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
from bisect import bisect_right
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal

from .filtered_state import Document
from .native_command import run_observation_command
from .repository_contract import RepositoryIdentity
from .watch_replay_types import json_object
from .watch_storage import _atomic_write_json

if TYPE_CHECKING:
    from .observation_binding import NativeObservationBinding

PROTOCOL = "agent-pull-requests.read-allowance/v1"
REBUILD_CURSOR = "read-rebuild-cursor.json"
LOCAL_READ_DEFERRED = object()
_CURSOR_SCHEMA = "agent-pull-requests.rebuild-cursor/v1"
_UNTIMED_RETRY_SECONDS = 30
ReadClass = Literal["inventory", "watch", "rebuild", "reconcile"]
TargetKey = tuple[str, str, int]
_REFUSALS = frozenset({
    "accounting_quarantine", "accounting_unavailable", "allowance_burst",
    "allowance_partition", "allowance_unclassified", "rolling_request_cap_exceeded",
})


class RebuildCursorUnavailable(ValueError):
    """Only cold rebuild is blocked by unreadable or foreign cursor state."""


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


def parse_decision_reply(stdout: str) -> Deferral | None:
    return decode_decision(json_object(stdout.encode("utf-8")))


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


def retained_and_hydrated_keys(
    state: Document, selected: Collection[str],
) -> tuple[frozenset[TargetKey], frozenset[TargetKey]]:
    retained: set[TargetKey] = set()
    hydrated: set[TargetKey] = set()
    for row in state["repositories"]:
        identity = RepositoryIdentity.parse(row["identity"])
        if identity.key not in selected:
            continue
        for pull in row["pulls"]:
            key = (identity.key, identity.repo, pull["number"])
            retained.add(key)
            if pull["facts"] is not None:
                hydrated.add(key)
        retained.update(
            (identity.key, identity.repo, num) for num in row.get("pending_reconciliations", ())
        )
        for field in ("deselected_reconciliations", "terminal_reconciliations"):
            retained.update(
                (identity.key, identity.repo, item["number"]) for item in row.get(field, ())
            )
    return frozenset(retained), frozenset(hydrated)


class ReadAllowance:
    def __init__(
        self, root: Path, bindings: Iterable[NativeObservationBinding], *,
        clock: Callable[[], float],
    ) -> None:
        selected = matching_config(bindings)
        self.enabled = selected is not None
        self.batch_size = selected.rebuild_batch_size if selected is not None else None
        self.path = root / REBUILD_CURSOR
        self._attempt_cursor: TargetKey | None = None
        self._rebuild_turn = False
        self._hint_turn = False
        self.clock = clock
        self.cold: set[TargetKey] = set()
        self.reconcile: set[TargetKey] = set()
        self.hinted: set[TargetKey] = set()
        self._lock = Lock()
        self._holds: dict[tuple[tuple[str, ...], ReadClass], tuple[Deferral, float]] = {}
        self._cycle_deferrals: dict[tuple[str, str, ReadClass], Deferral] = {}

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

    def select_lanes(
        self, keys: list[TargetKey], *, members: Collection[TargetKey],
        hydrated: Collection[TargetKey], reconcile: Collection[TargetKey],
        bindings: Mapping[tuple[str, str], NativeObservationBinding],
    ) -> tuple[list[TargetKey], list[TargetKey]]:
        if not self.enabled:
            return keys, []
        self.reconcile.update(key for key in keys if key not in members)
        self.reconcile.update(reconcile)
        self.cold.update(key for key in keys if key in members and key not in hydrated)
        if self.batch_size is None:
            return keys, []
        periodic: list[TargetKey] = []
        cold: list[TargetKey] = []
        for key in keys:
            lane = self.classify(key)
            if self.held(bindings[key[:2]], lane) is None:
                (cold if lane == "rebuild" else periodic).append(key)
        return periodic, cold

    def runnable_hints(
        self, keys: list[TargetKey], bindings: Mapping[tuple[str, str], NativeObservationBinding],
    ) -> list[TargetKey]:
        if self.batch_size is None:
            return keys
        return [key for key in keys if self.held(bindings[key[:2]], "watch") is None]

    def hint_index(
        self, keys: list[TargetKey], bindings: Mapping[tuple[str, str], NativeObservationBinding],
    ) -> dict[tuple[str, int], TargetKey]:
        return {(key[0], key[2]): key for key in self.runnable_hints(keys, bindings)}

    def has_runnable_hint(
        self, keys: list[TargetKey], queued: Collection[tuple[str, int]],
    ) -> bool:
        return self.batch_size is not None and any((key[0], key[2]) in queued for key in keys)

    def authorize(
        self, binding: NativeObservationBinding, lane: ReadClass, *,
        checkpoint: Callable[[], None], expires_at: int | None = None,
    ) -> tuple[NativeObservationBinding | None, Deferral | None]:
        if binding.read_allowance is None:
            return binding, None
        identity = binding.repository_identity
        if identity is None or binding.credential_command is None:
            raise ValueError("read allowance requires selected repository identity and command")
        bucket = (binding.credential_command, lane)
        status_bucket = (identity.provider, binding.account, lane)
        checkpoint()
        if (held := self.held(binding, lane)) is not None:
            return None, held
        argv = (*binding.credential_command, "--read-class", lane)
        try:
            timeout = 3.0 if expires_at is None else min(3.0, (expires_at - self.clock()) / 4)
            if timeout <= 0:
                raise ValueError("admission preview budget exhausted")
            result = run_observation_command(
                [*argv, "--preview"], timeout=timeout, max_stdout_bytes=2048,
            )
            if result.returncode:
                raise ValueError("admission preview failed")
            denial = parse_decision_reply(result.stdout)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            denial = Deferral("accounting_unavailable")
        if denial is not None:
            self.record_deferral(binding, lane, denial)
            checkpoint()
            return None, denial
        checkpoint()
        with self._lock:
            current = self._holds.get(bucket)
            if current is not None and self.clock() < current[1]:
                self._cycle_deferrals[status_bucket] = current[0]
                return None, current[0]
            self._holds.pop(bucket, None)
        return replace(binding, credential_command=argv), None

    def held(self, binding: NativeObservationBinding, lane: ReadClass) -> Deferral | None:
        identity, argv = binding.repository_identity, binding.credential_command
        if identity is None or argv is None:
            return None
        with self._lock:
            hold = self._holds.get((argv, lane))
            if hold is None or self.clock() >= hold[1]:
                return None
            self._cycle_deferrals[(identity.provider, binding.account, lane)] = hold[0]
            return hold[0]

    def held_scope(self, binding: NativeObservationBinding, lane: ReadClass) -> str | None:
        if self.held(binding, lane) is None:
            return None
        argv = json.dumps(binding.credential_command, separators=(",", ":")).encode()
        return "allowance:" + lane + ":" + hashlib.sha256(argv).hexdigest()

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
            previous = self._holds.get((argv, lane))
            selected = (
                previous if previous is not None and previous[1] > retry else (denial, retry)
            )
            self._holds[(argv, lane)] = selected
            self._cycle_deferrals[(identity.provider, binding.account, lane)] = selected[0]

    def deferrals(self) -> list[dict[str, object]]:
        return [
            {
                "provider": provider, "repository_key": repository_key, "class": lane,
                "reason": denial.reason, "retry_at": denial.retry_at,
            }
            for (provider, repository_key, lane), denial in sorted(self._cycle_deferrals.items())
        ]

    def rebuild_budget(self, available: int, cold: int, *, protect_watch: bool) -> int:
        if self.batch_size is None or not available or not cold:
            return 0
        if protect_watch and available == 1:
            self._rebuild_turn = not self._rebuild_turn
            return int(self._rebuild_turn)
        return min(cold, self.batch_size, available // 2 if protect_watch else available)

    def periodic_reservation(self, count: int, available: int, *, has_hint: bool) -> int:
        if self.batch_size is not None and count and available == 1 and has_hint:
            self._hint_turn = not self._hint_turn
            return 0 if self._hint_turn else count
        return count

    def select_rebuild(
        self, keys: list[TargetKey], *, limit: int,
        bindings: Mapping[tuple[str, str], NativeObservationBinding] | None = None,
    ) -> list[TargetKey]:
        if self.batch_size is None or not keys or not limit:
            return []
        saved = self._read_cursor()
        rotate = bindings is None or len({
            bindings[key[:2]].credential_command for key in keys
        }) > 1
        cursor = (self._attempt_cursor if rotate else None) or saved
        start = bisect_right(keys, cursor) if cursor is not None else 0
        selected = (keys[start:] + keys[:start])[:min(limit, self.batch_size)]
        self._attempt_cursor = selected[-1]
        return selected

    def _read_cursor(self) -> TargetKey | None:
        try:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise RebuildCursorUnavailable("rebuild cursor requires a regular storage path")
            with self.path.open("rb") as stream:
                encoded = stream.read(4097)
            if len(encoded) > 4096:
                raise RebuildCursorUnavailable("rebuild cursor exceeds its byte budget")
            cursor = json_object(encoded)
        except FileNotFoundError:
            return None
        except RebuildCursorUnavailable:
            raise
        except (OSError, ValueError, RecursionError) as exc:
            raise RebuildCursorUnavailable("rebuild cursor is unreadable") from exc
        if not isinstance(cursor, dict) or set(cursor) != {"schema", "key"} or (
            cursor["schema"] != _CURSOR_SCHEMA
        ):
            raise RebuildCursorUnavailable("refusing to overwrite an unowned rebuild cursor")
        key = cursor["key"]
        if (
            not isinstance(key, list) or len(key) != 3 or not isinstance(key[0], str)
            or not isinstance(key[1], str) or type(key[2]) is not int or key[2] < 1
        ):
            raise RebuildCursorUnavailable("invalid rebuild cursor key")
        return (key[0], key[1], key[2])

    def checkpoint_rebuild(self, key: TargetKey, *, checkpoint: Callable[[], None]) -> None:
        authority_error: BaseException | None = None

        def check() -> None:
            nonlocal authority_error
            try:
                checkpoint()
            except BaseException as exc:
                authority_error = exc
                raise
            self._read_cursor()

        try:
            _atomic_write_json(
                self.path, {"schema": _CURSOR_SCHEMA, "key": key}, before_replace=check,
            )
            self._attempt_cursor = None
        except OSError as exc:
            if exc is authority_error:
                raise
            raise RebuildCursorUnavailable("rebuild cursor could not be checkpointed") from exc
