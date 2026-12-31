"""One bounded, passive native mux observation pass per serving host."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import json
import re
import subprocess
import sys
import time
from typing import Any

import psutil
from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
from agent_remote_driver.session_host.osutil import process_start_time

from .bridge_native_activity import activity_instant, activity_stamp
from .db_core import live_session_is_fresh
from .live_delivery_state import local_copilot_process
from .mux_turn_state import fold_mux_turn

MuxKey = tuple[str, str]
MuxPin = tuple[int, float]
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_MAX_BATCH = 24
_MAX_CACHE = 512
_SUCCESS_TTL = 2.0
_FAILURE_TTL = 12.0
_CLEANUP_TIMEOUT = 0.5


def mux_key(native: object, worktree: object) -> MuxKey | None:
    if (
        isinstance(native, str) and _TOKEN.fullmatch(native)
        and isinstance(worktree, str) and _TOKEN.fullmatch(worktree)
    ):
        return native, worktree
    return None


def registration_mux_key(raw: dict[str, Any], host: str | None) -> MuxKey | None:
    machine = raw.get("machine")
    if (
        not host or not isinstance(machine, str) or host.casefold() != machine.casefold()
        or raw.get("status") != "live" or not live_session_is_fresh(raw, time.time())
        or registration_process(raw) is None
    ):
        return None
    venue = raw.get("venue")
    if venue is not None:
        try:
            venue = json.loads(venue) if isinstance(venue, str) else venue
        except ValueError:
            return None
        if not isinstance(venue, dict) or venue.get("kind") != "local":
            return None
        if (name := venue.get("mux_session_name")) is not None:
            from .mux_hosting_observation import mux_session_name_for_worktree

            wid = raw.get("worktree_id")
            if not isinstance(wid, str) or not wid or name != mux_session_name_for_worktree(wid):
                return None
    # The owner checks the actual pane instead of guessing hosting from the
    # CLI-mode reservation flag (ordinary interactive CLI can also use mux).
    return mux_key(raw.get("session_id"), raw.get("worktree_id"))


def registration_process(raw: dict[str, Any]) -> MuxPin | None:
    pid, started = raw.get("pid"), raw.get("process_started_at")
    if type(pid) is int and pid > 0 and isinstance(started, (float, int)):
        instant = activity_instant(started)
        if instant is not None and instant > 0:
            return pid, instant
    return None


def _read_owner(requests: list[dict[str, Any]]) -> object:
    from .session_lifecycle_cli import _agent_worktrees_environment, _agent_worktrees_runtime_selection

    selection = _agent_worktrees_runtime_selection(allow_path_fallback=False)
    if selection is None:
        return None
    flags = ["session-binding", "--activity-batch-stdin"]
    budget = OwnedExecutionBudget.from_timeout(2.5, cleanup_reserve=0.6)
    if sys.platform in ("linux", "darwin"):
        flags.extend(["--activity-borrow-deadline", str(budget.execution_deadline)])
    result = run_caller_owned(
        [*selection[0], *flags],
        env={**_agent_worktrees_environment(), "AGENT_WORKTREES_NO_SELFPROVISION": "1"},
        input_text=json.dumps(requests, separators=(",", ":")),
        timeout=2.0, budget=budget, max_stdout_bytes=2 * 1024 * 1024, max_stderr_bytes=16 * 1024,
    )
    return json.loads(result.stdout) if result.returncode == 0 else None


@dataclass(frozen=True, slots=True)
class MuxActivity:
    binding: dict[str, Any]
    fingerprint: list[int]
    started: float
    turn: str
    timestamp: float

    def activity(self) -> dict[str, Any]:
        return {
            "turn_state": self.turn, "turn_state_source": "mux", "last_activity_at": activity_stamp(self.timestamp),
        }


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    expires_at: float
    pin: MuxPin | None
    activity: MuxActivity | None


def _native_started(binding: dict[str, Any]) -> float | None:
    try:
        pid = binding["copilot_pid"]
        process = psutil.Process(pid)
        started = process.create_time()
        if (
            process.is_running() and process.status() != psutil.STATUS_ZOMBIE
            and process_start_time(pid) == binding["copilot_start_time"]
            and process_start_time(binding["pane_pid"]) == binding["pane_start_time"]
        ):
            return started
    except (OSError, psutil.Error):
        pass
    return None


def _decode(
    row: dict[str, Any], key: MuxKey, previous: MuxActivity | None,
    process_birth: Callable[[dict[str, Any]], float | None],
) -> MuxActivity | None:
    binding, fingerprint, events = row.get("binding"), row.get("fingerprint"), row.get("events")
    if (
        not isinstance(binding, dict) or binding.get("worktree_id") != key[1]
        or not re.fullmatch(r"%[0-9]+", str(binding.get("pane_id", "")))
        or not re.fullmatch(r"\$[0-9]+:[0-9]+", str(binding.get("session_incarnation", "")))
        or any(type(binding.get(field)) is not int or binding[field] <= 0 for field in ("pane_pid", "copilot_pid"))
        or any(not isinstance(binding.get(field), str) or not binding[field] for field in (
            "pane_start_time", "copilot_start_time", "session_name",
        ))
        or not isinstance(fingerprint, list) or len(fingerprint) != 5
        or any(type(value) is not int or value < 0 for value in fingerprint)
    ):
        return None
    started = process_birth(binding)
    if started is None:
        return None
    if events is None:
        return (
            previous if previous is not None and previous.binding == binding
            and previous.fingerprint == fingerprint and previous.started == started else None
        )
    if not isinstance(events, list) or not 1 <= len(events) <= 256:
        return None
    turn = fold_mux_turn(events, started=started)
    if turn is None or turn[1] > time.time() + 2.0:
        return None
    return MuxActivity(binding, fingerprint, started, *turn)


class LocalMuxActivityObserver:
    def __init__(
        self, *, read: Callable[[list[dict[str, Any]]], object] = _read_owner,
        process_birth: Callable[[dict[str, Any]], float | None] = _native_started,
        registration_birth: Callable[[int, float], Any] = local_copilot_process,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._process_birth = process_birth
        self._registration_birth = registration_birth
        self._clock = clock
        self._flight: asyncio.Task[None] | None = None
        self._pending: OrderedDict[MuxKey, MuxPin | None] = OrderedDict()
        self._cache: OrderedDict[MuxKey, _CacheEntry] = OrderedDict()
        self._retry_after = 0.0
        self._retained_cleanup: OwnedCleanupError | None = None

    def _probe(
        self, requests: dict[MuxKey, MuxPin | None], prior: dict[MuxKey, MuxActivity | None],
    ) -> dict[MuxKey, MuxActivity | None] | None:
        if (retained := self._retained_cleanup) is not None:
            try:
                retained.retry_cleanup(deadline=time.monotonic() + _CLEANUP_TIMEOUT)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                return None
            self._retained_cleanup = None
        try:
            raw = self._read([
                {
                    "session_id": sid, "worktree_id": wid,
                    **({"prior": [cached.binding, cached.fingerprint]} if (
                        cached := prior.get((sid, wid))
                    ) is not None else {}),
                }
                for sid, wid in requests
            ])
            if (
                not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1
                or "incomplete" in raw
                or not isinstance(rows := raw.get("rows"), list) or len(rows) > len(requests)
            ):
                return None
            observations: dict[MuxKey, MuxActivity | None] = {}
            for row in rows:
                if not isinstance(row, dict):
                    return None
                key = mux_key(row.get("session_id"), row.get("worktree_id"))
                if key is None or key not in requests or key in observations:
                    return None
                value = _decode(row, key, prior.get(key), self._process_birth)
                pin = requests[key]
                if value is not None and pin is not None:
                    native = self._registration_birth(*pin)
                    if native is None or native.pid != value.binding["copilot_pid"] or native.started != value.started:
                        value = None
                observations[key] = value
            return observations
        except OwnedCleanupError as error:
            self._retained_cleanup = error
            return None
        except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return None

    async def _refresh(self) -> None:
        await asyncio.sleep(0)  # Coalesce callers already runnable on this serving loop.
        requests = {key: self._pending.pop(key) for key in list(self._pending)[:_MAX_BATCH]}
        prior = {key: entry.activity for key in requests if (entry := self._cache.get(key)) is not None}
        observations = await asyncio.to_thread(self._probe, requests, prior)
        now = self._clock()
        if observations is None:
            self._retry_after = now + _FAILURE_TTL
            self._cache.clear()
            self._pending.clear()
            return
        for key, pin in requests.items():
            value = observations.get(key)
            self._cache[key] = _CacheEntry(now + (_SUCCESS_TTL if value is not None else _FAILURE_TTL), pin, value)
            self._cache.move_to_end(key)
        while len(self._cache) > _MAX_CACHE:
            self._cache.popitem(last=False)

    async def observe(
        self, keys: set[MuxKey], *, registrations: dict[MuxKey, MuxPin], focused: bool = False,
    ) -> dict[MuxKey, MuxActivity]:
        now = self._clock()
        if not keys or now < self._retry_after:
            return {}
        def fresh(key: MuxKey, at: float) -> _CacheEntry | None:
            entry = self._cache.get(key)
            pin = registrations.get(key)
            return entry if entry is not None and entry.expires_at > at and (pin is None or entry.pin == pin) else None

        missing = {key for key in keys if fresh(key, now) is None}
        for key in sorted(missing, reverse=focused):
            if key not in self._pending and len(self._pending) >= _MAX_CACHE:
                if not focused:
                    break
                self._pending.popitem(last=True)
            pin = registrations.get(key)
            if pin is not None or key not in self._pending:
                self._pending[key] = pin
            if focused:
                self._pending.move_to_end(key, last=False)
        if missing:
            if self._flight is None or self._flight.done():
                self._flight = asyncio.create_task(self._refresh())
            await asyncio.shield(self._flight)
            now = self._clock()
            if focused and now >= self._retry_after and any(
                key in self._pending and fresh(key, now) is None for key in missing
            ):
                if self._flight.done():
                    self._flight = asyncio.create_task(self._refresh())
                await asyncio.shield(self._flight)
        now = self._clock()
        return {
            key: entry.activity for key in keys
            if (entry := fresh(key, now)) is not None and entry.activity is not None
        }
