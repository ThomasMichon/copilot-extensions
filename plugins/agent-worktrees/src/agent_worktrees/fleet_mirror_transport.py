"""Authenticated control-plane transport and push feed for the fleet mirror."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .fleet_mirror import (
    FleetMirrorError,
    FleetMirrorStore,
    validate_origin_env_id,
    validate_project,
)
from .handoff_prompt_receipt_control import unique_object

if TYPE_CHECKING:
    from .status_monitor_cutover import ControlServer

CONTRACT_VERSION = 1
CAPABILITY = "fleet-mirror-v1"
READ_ACTION = "fleet-mirror-read"
APPLY_ACTION = "fleet-mirror-apply"
FEED_ACTION = "fleet-mirror-feed"
POINT_ACTIONS = frozenset({READ_ACTION, APPLY_ACTION})
ACTIONS = POINT_ACTIONS | {FEED_ACTION}
MAX_SUBSCRIBERS = 32
HEARTBEAT_SECONDS = 2.0
FRAME_BYTES = 256 * 1024

_READ_FIELDS = frozenset({"contract_version", "project", "origin_env_id"})
_FEED_FIELDS = frozenset({"contract_version", "project", "origin_env_id", "after_seq"})
_APPLY_OPS = frozenset({"snapshot", "delta", "feed_transaction", "connection_state", "remove_peer"})


def error_envelope(code: str, message: str) -> dict[str, Any]:
    """Build a structured fleet-mirror error payload."""
    return {
        "ok": False,
        "contract_version": CONTRACT_VERSION,
        "error": {"code": code, "message": message},
    }


def decode_request(raw: bytes, action: str) -> dict[str, Any]:
    """Strictly validate one authenticated JSON-line fleet-mirror request."""
    if action not in ACTIONS:
        raise FleetMirrorError("invalid fleet-mirror action")
    if len(raw) > FRAME_BYTES or not raw.endswith(b"\n"):
        raise FleetMirrorError("invalid fleet-mirror request frame")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError) as exc:
        raise FleetMirrorError("invalid fleet-mirror JSON") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "token", "action", "payload"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("action") != action
        or not isinstance(value.get("token"), str)
        or not value["token"]
        or not isinstance(value.get("payload"), dict)
    ):
        raise FleetMirrorError("invalid fleet-mirror envelope")
    return value


def encode_frame(frame: dict[str, Any]) -> bytes:
    """Serialize one fleet-mirror JSON-line stream frame."""
    return json.dumps(frame, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"


def encode_result(result: dict[str, Any]) -> bytes:
    """Serialize one fleet-mirror JSON-line point response."""
    return encode_frame({"version": 1, "result": result})


def _parse_filter(payload: dict[str, Any], *, allowed: frozenset[str]) -> tuple[str | None, str | None]:
    if set(payload) - allowed:
        raise FleetMirrorError("unexpected fleet-mirror request fields")
    cv = payload.get("contract_version", CONTRACT_VERSION)
    if type(cv) is not int or cv != CONTRACT_VERSION:
        raise FleetMirrorError("unsupported fleet-mirror contract_version")
    raw_project = payload.get("project")
    raw_origin = payload.get("origin_env_id")
    project = None if raw_project is None else validate_project(raw_project)
    origin = None if raw_origin is None else validate_origin_env_id(raw_origin)
    return project, origin


class FleetMirrorRuntime:
    """Resident fleet-mirror store + condition-variable push-feed lifecycle owner."""

    def __init__(self, db_path: Path | str) -> None:
        self._condition = threading.Condition()
        self._subscribers: dict[object, dict[str, Any]] = {}
        self._closed: str | None = "unready"
        self.store = FleetMirrorStore(db_path, on_change=self._on_store_change)

    def _on_store_change(self, _seq: int) -> None:
        with self._condition:
            self._condition.notify_all()

    def activate(self) -> None:
        with self._condition:
            self._closed = None
            self._condition.notify_all()

    def close(self, reason: str) -> None:
        with self._condition:
            self._closed = reason
            for subscriber in self._subscribers.values():
                subscriber["closed"] = reason
            self._condition.notify_all()

    def active_count(self) -> int:
        with self._condition:
            return len(self._subscribers)

    def wait_closed(self, timeout: float) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: not self._subscribers, timeout=timeout)

    def counts(self, server: ControlServer) -> dict[str, int]:
        return {
            FEED_ACTION: self.active_count(),
            READ_ACTION: server.current_read_count(READ_ACTION),
            APPLY_ACTION: server.current_read_count(APPLY_ACTION),
        }

    def busy(self, server: ControlServer) -> list[str]:
        return [key for key, count in self.counts(server).items() if count]

    def handle(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Dispatch one point request (``fleet-mirror-read`` or ``fleet-mirror-apply``)."""
        with self._condition:
            closed = self._closed
        if closed is not None:
            return error_envelope(closed, "fleet-mirror admission closed")
        try:
            if action == READ_ACTION:
                return self.read(payload)
            if action == APPLY_ACTION:
                return self.apply(payload)
            return error_envelope("unsupported-action", f"unsupported action: {action}")
        except FleetMirrorError as exc:
            return error_envelope(exc.code, str(exc))

    def read(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Return warm mirrored fleet state from local SQLite."""
        project, origin = _parse_filter(payload, allowed=_READ_FIELDS)
        data = self.store.read_fleet(project=project, origin_env_id=origin)
        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "capability": CAPABILITY,
            **data,
        }

    def apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply one peer snapshot, delta, feed transaction, connection state, or removal."""
        cv = payload.get("contract_version", CONTRACT_VERSION)
        if type(cv) is not int or cv != CONTRACT_VERSION:
            raise FleetMirrorError("unsupported fleet-mirror contract_version")
        op = payload.get("op")
        if not isinstance(op, str) or op not in _APPLY_OPS:
            raise FleetMirrorError(f"invalid fleet-mirror op: {op!r}")
        origin_env_id = payload.get("origin_env_id")
        project = payload.get("project")
        if op == "snapshot":
            rows = payload.get("rows")
            if not isinstance(rows, list):
                raise FleetMirrorError("snapshot op requires a list of rows")
            seq = self.store.apply_snapshot(
                origin_env_id,
                project,
                generation=payload.get("generation"),
                revision=payload.get("revision"),
                observed_at=payload.get("observed_at"),
                rows=rows,
            )
        elif op == "delta":
            upserts = payload.get("upserts", [])
            deletes = payload.get("deletes", [])
            if not isinstance(upserts, list) or not isinstance(deletes, list):
                raise FleetMirrorError("delta op requires list upserts/deletes")
            seq = self.store.apply_delta(
                origin_env_id,
                project,
                generation=payload.get("generation"),
                base_revision=payload.get("base_revision"),
                revision=payload.get("revision"),
                observed_at=payload.get("observed_at"),
                upserts=upserts,
                deletes=deletes,
            )
        elif op == "feed_transaction":
            frames = payload.get("frames")
            if not isinstance(frames, list):
                raise FleetMirrorError("feed_transaction op requires a list of frames")
            seq = self.store.apply_feed_transaction(origin_env_id, project, frames)
        elif op == "connection_state":
            seq = self.store.set_connection_state(
                origin_env_id,
                project,
                payload.get("conn_state"),
                error=payload.get("error"),
            )
        else:
            seq = self.store.remove_peer(origin_env_id, project)
        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "mirror_seq": seq,
        }

    def stream(
        self,
        payload: dict[str, Any],
        disconnected: Callable[[], bool],
    ) -> Generator[dict[str, Any], None, None]:
        """Hold a reactive push subscription waking immediately on mirror commits."""
        try:
            project, origin = _parse_filter(payload, allowed=_FEED_FIELDS)
            raw_after = payload.get("after_seq")
            if raw_after is not None and (type(raw_after) is not int or raw_after < 0):
                raise FleetMirrorError("after_seq must be a non-negative integer")
        except FleetMirrorError as exc:
            yield {"type": "error", **error_envelope(exc.code, str(exc))}
            return

        key = object()
        with self._condition:
            reason = self._closed
            if reason is None and len(self._subscribers) >= MAX_SUBSCRIBERS:
                reason = "subscriber-limit"
            if reason is None:
                subscriber: dict[str, Any] = {"closed": None}
                self._subscribers[key] = subscriber
        if reason is not None:
            yield {"type": "error", **error_envelope(reason, "fleet-mirror feed admission closed")}
            return

        last_sent_seq = -1 if raw_after is None else int(raw_after)
        try:
            while True:
                if disconnected():
                    return
                with self._condition:
                    closed = subscriber["closed"] or self._closed
                if closed is not None:
                    yield {
                        "type": "going-away",
                        "contract_version": CONTRACT_VERSION,
                        "reason": closed,
                        "mirror_seq": self.store.current_seq(),
                    }
                    return
                current_seq = self.store.current_seq()
                if current_seq > last_sent_seq or (raw_after is None and last_sent_seq < 0):
                    data = self.store.read_fleet(project=project, origin_env_id=origin)
                    last_sent_seq = int(data["mirror_seq"])
                    yield {
                        "type": "snapshot",
                        "contract_version": CONTRACT_VERSION,
                        **data,
                    }
                    continue
                with self._condition:
                    closed = subscriber["closed"] or self._closed
                    if closed is not None:
                        continue
                    if self.store.current_seq() > last_sent_seq:
                        continue
                    woke = self._condition.wait(timeout=HEARTBEAT_SECONDS)
                if not woke and not disconnected():
                    with self._condition:
                        if subscriber["closed"] or self._closed:
                            continue
                    yield {
                        "type": "heartbeat",
                        "contract_version": CONTRACT_VERSION,
                        "mirror_seq": self.store.current_seq(),
                    }
        finally:
            with self._condition:
                self._subscribers.pop(key, None)
                self._condition.notify_all()
