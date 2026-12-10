"""Bounded, resident-owned point-refresh requests and publication receipts."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import asdict
import threading
import time
from typing import Any, TypedDict

from .worktrees_projection_index import ProjectionError, ProjectionUnavailable, Selection

CAPABILITY = "worktrees-refresh-v1"
MAX_REQUESTS = 128
_Document = dict[str, Any]


class _Request(TypedDict):
    project: str
    selection: Selection
    receipt: _Document | None
    error: _Document | None


def record_identity(row: _Document) -> _Document:
    return {
        "worktree_id": row["id"], "creation_nonce": row.get("creation_nonce"),
        "path": row.get("path"),
    }


def receipt_matches(receipt: _Document, result: _Document) -> bool:
    rows, head = result["worktrees"], result["projection"]
    return (
        len(rows) == 1
        and all(key in receipt and receipt[key] == value
                for key, value in record_identity(rows[0]).items())
        and receipt.get("generation") == head["generation"]
        and type(receipt.get("revision")) is int
        and 1 <= receipt["revision"] <= head["revision"]
    )


class RefreshRejected(ProjectionError):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class RefreshRequests:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: OrderedDict[str, _Request] = OrderedDict()
        self._mux_superseded: dict[tuple[str, str], tuple[tuple[int, float], float]] = {}

    def clear(self) -> None:
        """Retire requests without reviving superseded cached observations."""
        with self._lock:
            self._requests.clear()

    def request(self, project: str, selection: Selection, request_id: str) -> _Document | None:
        with self._lock:
            previous = self._requests.get(request_id)
            if previous is not None:
                if (previous["project"], previous["selection"]) != (project, selection):
                    raise ProjectionError("refresh request identity changed selection")
                self._requests.move_to_end(request_id)
                if previous["error"] is not None:
                    raise RefreshRejected(previous["error"]["message"], previous["error"]["code"])
                return previous["receipt"]
            if len(self._requests) >= MAX_REQUESTS:
                completed = next(
                    (key for key, value in self._requests.items()
                     if value["receipt"] is not None or value["error"] is not None),
                    None,
                )
                if completed is None:
                    raise ProjectionError("resident point-refresh capacity is exhausted")
                del self._requests[completed]
            self._requests[request_id] = {
                "project": project, "selection": selection, "receipt": None, "error": None,
            }
            return None

    def pending(self, project: str) -> tuple[tuple[str, Selection], ...]:
        with self._lock:
            return tuple(
                (key, value["selection"]) for key, value in self._requests.items()
                if value["project"] == project
                and value["receipt"] is None and value["error"] is None
            )

    def pending_projects(self) -> set[str]:
        with self._lock:
            return {
                value["project"] for value in self._requests.values()
                if value["receipt"] is None and value["error"] is None
            }

    def pending_request_ids(self) -> dict[str, set[str]]:
        with self._lock:
            by_project: dict[str, set[str]] = {}
            for request_id, value in self._requests.items():
                if value["receipt"] is None and value["error"] is None:
                    by_project.setdefault(value["project"], set()).add(request_id)
            return by_project

    def reject(self, request_id: str, message: str, *, code: str = "invalid-request") -> None:
        with self._lock:
            item = self._requests.get(request_id)
            if item is not None and item["receipt"] is None:
                item["error"] = {"message": message[:1024], "code": code}

    def supersede_mux(self, project: str, worktree_id: str, entry: _Document | None) -> None:
        if entry is None or entry.get("live") is not True:
            return
        from .mux_link import MAPPING_STALE_AFTER_SECONDS

        with self._lock:
            now = time.monotonic()
            self._mux_superseded = {
                key: value for key, value in self._mux_superseded.items() if value[1] > now
            }
            key = project, worktree_id
            if key not in self._mux_superseded and len(self._mux_superseded) >= MAX_REQUESTS:
                raise ProjectionError("resident mux-observation supersession capacity is exhausted")
            self._mux_superseded[key] = (
                (entry["mapping_revision"], entry["received_at"]),
                now + MAPPING_STALE_AFTER_SECONDS,
            )

    def mux_observation_current(self, project: str, worktree_id: str, entry: _Document) -> bool:
        with self._lock:
            previous = self._mux_superseded.get((project, worktree_id))
            return (
                previous is None or previous[1] <= time.monotonic()
                or (entry["mapping_revision"], entry["received_at"]) > previous[0]
            )

    def complete(
        self, project: str, requests: Iterable[tuple[str, _Document]], *,
        read: Callable[..., _Document],
    ) -> None:
        for request_id, identity in requests:
            with self._lock:
                item = self._requests.get(request_id)
                if (
                    item is None or item["error"] is not None
                    or item["receipt"] is not None or item["project"] != project
                ):
                    continue
                selection = item["selection"]
            receipt = error_result = None
            try:
                result = read(project, **asdict(selection))
                head = result["projection"]
                receipt = {
                    "request_id": request_id,
                    "generation": head["generation"],
                    "revision": head["revision"],
                    **identity,
                }
                if not receipt_matches(receipt, result):
                    receipt = None
                    error_result = {
                        "message": "Point-refresh selection changed before publication",
                        "code": "refresh-unavailable",
                    }
            except (ProjectionError, ProjectionUnavailable) as error:
                error_result = {
                    "message": str(error)[:1024], "code": "refresh-unavailable",
                }
            with self._lock:
                if (
                    self._requests.get(request_id) is item
                    and item["receipt"] is None and item["error"] is None
                ):
                    item["receipt"], item["error"] = receipt, error_result
