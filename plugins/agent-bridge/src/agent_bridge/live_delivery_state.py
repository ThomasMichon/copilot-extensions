"""Fresh, read-only delivery attention; durable receipts remain the inbox's facts."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import PurePath
import sys
import time
from typing import Any, Literal

import psutil
from pydantic import BaseModel, ConfigDict, Field

from .db_core import live_session_is_fresh

CAPABILITY = "live_delivery_observation"
OBSERVATION_TTL = 15.0
MAX_OBSERVATIONS = 1024
_RECEIVER_START_TOLERANCE = 2.0
_MAX_RECEIVER_ANCESTORS = 4
_INVENTORY_PROBE_BUDGET = 0.25


def is_local_native_registration(row: dict[str, Any], host: str | None) -> bool:
    return bool(host and row.get("machine") == host and not row.get("venue"))


@dataclass(frozen=True)
class NativeProcess:
    receiver_started: float
    pid: int
    started: float


def local_copilot_process(pid: int, reported_start: float) -> NativeProcess | None:
    try:
        receiver = psutil.Process(pid)
        receiver_started = receiver.create_time()
        # Node reports wall time minus uptime; OS birth has coarser clock
        # resolution on some hosts. Subsequent reads also compare the exact pin.
        if abs(receiver_started - reported_start) > _RECEIVER_START_TOLERANCE:
            return None
        process: psutil.Process | None = receiver
        for _ in range(_MAX_RECEIVER_ANCESTORS + 1):
            if process is None or process.status() == psutil.STATUS_ZOMBIE:
                return None
            image = PurePath(process.exe()).name.casefold()
            if image in {"copilot", "copilot.exe"} or (
                sys.platform == "win32" and image.startswith("copilot.exe.old-")
            ):
                if process.is_running() and receiver.is_running():
                    return NativeProcess(receiver_started, process.pid, process.create_time())
                return None
            if image not in {"node", "node.exe"}:
                return None
            parent = process.parent()
            if parent is None or parent.create_time() > process.create_time():
                return None
            process = parent
        return None
    except (OSError, psutil.Error):
        return None


class DeliveryStateObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pid: int = Field(gt=0)
    process_started_at: float = Field(allow_inf_nan=False)
    generation: str = Field(min_length=1, max_length=128)
    complete: bool = False
    muted: bool = False
    pending: list[Literal["question", "permission"]] = Field(default_factory=list, max_length=2)


@dataclass(frozen=True)
class _Observed:
    value: DeliveryStateObservation
    observed_at: float
    native_process: NativeProcess | None


class LiveDeliveryState:
    def __init__(self) -> None:
        self._observations: OrderedDict[str, _Observed] = OrderedDict()

    def publish(self, session_id: str, value: DeliveryStateObservation) -> None:
        self._publish(session_id, value, None)

    async def publish_local(self, session_id: str, value: DeliveryStateObservation) -> None:
        if len(set(value.pending)) != len(value.pending):
            raise ValueError("duplicate pending-input category")
        before = self._observations.get(session_id)
        previous = self._matching_observation(session_id, value.pid, value.process_started_at)
        if previous is not None and previous.native_process is not None:
            self._publish(session_id, value, previous.native_process)
            return
        native = await asyncio.to_thread(local_copilot_process, value.pid, value.process_started_at)
        if self._observations.get(session_id) is before:
            self._publish(session_id, value, native)

    def _publish(
        self, session_id: str, value: DeliveryStateObservation, native: NativeProcess | None,
    ) -> None:
        if len(set(value.pending)) != len(value.pending):
            raise ValueError("duplicate pending-input category")
        self._observations[session_id] = _Observed(value, time.monotonic(), native)
        self._observations.move_to_end(session_id)
        while len(self._observations) > MAX_OBSERVATIONS:
            self._observations.popitem(last=False)

    def _matching_observation(
        self, session_id: str, pid: object, started: object,
    ) -> _Observed | None:
        observed = self._observations.get(session_id)
        if observed and observed.value.pid == pid and observed.value.process_started_at == started:
            return observed
        return None

    async def observe_native_process_map(
        self, rows: list[dict[str, Any]], host: str | None,
    ) -> dict[str, NativeProcess]:
        now = time.monotonic()
        candidates = [
            (row["session_id"], observed)
            for row in rows
            if is_local_native_registration(row, host)
            and (observed := self._matching_observation(
                row["session_id"], row.get("pid"), row.get("process_started_at"),
            )) is not None and observed.native_process is not None
            and now - observed.observed_at <= OBSERVATION_TTL
        ]
        if not candidates:
            return {}

        def verify() -> dict[str, NativeProcess]:
            checked: dict[tuple[int, float], NativeProcess | None] = {}
            verified: dict[str, NativeProcess] = {}
            deadline = time.monotonic() + _INVENTORY_PROBE_BUDGET
            for sid, observed in candidates:
                key = observed.value.pid, observed.value.process_started_at
                if key not in checked:
                    if time.monotonic() >= deadline:
                        continue
                    checked[key] = local_copilot_process(*key)
                if checked[key] == observed.native_process and observed.native_process is not None:
                    verified[sid] = observed.native_process
            return verified

        verified = await asyncio.to_thread(verify)
        now = time.monotonic()
        return {
            sid: observed.native_process
            for sid, observed in candidates
            if sid in verified
            and observed.native_process is not None
            and now - observed.observed_at <= OBSERVATION_TTL
            and (current := self._matching_observation(
                sid, observed.value.pid, observed.value.process_started_at,
            )) is not None and current.native_process == observed.native_process
        }

    async def observe_native_processes(
        self, rows: list[dict[str, Any]], host: str | None,
    ) -> set[str]:
        return set((await self.observe_native_process_map(rows, host)).keys())

    def inspect(self, row: dict[str, Any] | None) -> dict[str, Any]:
        unknown = {"availability": "unavailable", "state": "unknown", "reasons": []}
        if row is None:
            return {**unknown, "reason": "live registration unavailable"}
        observed = self._matching_observation(
            row["session_id"], row.get("pid"), row.get("process_started_at"),
        )
        if (
            observed is None or not live_session_is_fresh(row, time.time())
            or time.monotonic() - observed.observed_at > OBSERVATION_TTL
        ):
            return {**unknown, "reason": "fresh native delivery observation unavailable"}
        value = observed.value
        reasons: list[str] = list(value.pending)
        if value.muted:
            reasons.append("muted")
        if reasons:
            return {
                "availability": "available", "state": "blocked", "reasons": reasons,
                "reason": "pending native input or muted inbox; receipt facts are unchanged",
            }
        if not value.complete:
            return {**unknown, "reason": "observer joined mid-turn; absence of blockers is unknown"}
        return {"availability": "available", "state": "ready", "reasons": [], "reason": None}
