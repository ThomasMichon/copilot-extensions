"""Bounded, resident-owned point-refresh requests and publication receipts."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict
import threading
import time
from typing import Any, Iterator, TypedDict

from .worktrees_projection_index import ProjectionError, ProjectionUnavailable, Selection

CAPABILITY = "worktrees-refresh-v1"
PROJECT_REFRESH_CAPABILITY = "worktrees-project-refresh-v1"
MAX_REQUESTS = 128
PROJECT_REFRESH_TTL_SECONDS = 15.0
_HEX_CHARS = frozenset("0123456789abcdef")
_Document = dict[str, Any]


class _Request(TypedDict):
    project: str
    selection: Selection
    receipt: _Document | None
    error: _Document | None


class _ProjectRequest(TypedDict):
    project: str
    selection: Selection
    last_polled_at: float
    receipt: _Document | None
    error: _Document | None


def is_valid_refresh_id(value: object) -> bool:
    return isinstance(value, str) and len(value) == 32 and all(c in _HEX_CHARS for c in value)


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


def project_refresh_receipt_matches(receipt: _Document, result: _Document) -> bool:
    head = result.get("projection")
    return (
        isinstance(receipt, dict)
        and isinstance(head, dict)
        and is_valid_refresh_id(receipt.get("request_id"))
        and isinstance(head.get("generation"), str)
        and bool(head["generation"])
        and receipt.get("generation") == head["generation"]
        and type(head.get("revision")) is int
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
        self._project_requests: OrderedDict[str, _ProjectRequest] = OrderedDict()
        self._mux_superseded: dict[tuple[str, str], tuple[tuple[int, float], float]] = {}

    def clear(self) -> None:
        """Retire requests without reviving superseded cached observations."""
        with self._lock:
            self._requests.clear()
            self._project_requests.clear()

    def _prune_abandoned_projects_locked(self, now: float) -> None:
        expired = [
            key for key, value in self._project_requests.items()
            if value["receipt"] is None and value["error"] is None
            and (now - value["last_polled_at"]) > PROJECT_REFRESH_TTL_SECONDS
        ]
        for key in expired:
            del self._project_requests[key]

    def request_project(
        self, project: str, selection: Selection, request_id: str, *, now: float | None = None,
    ) -> tuple[_Document | None, bool]:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_abandoned_projects_locked(ts)
            previous = self._project_requests.get(request_id)
            if previous is not None:
                if (previous["project"], previous["selection"]) != (project, selection):
                    raise ProjectionError("project refresh request identity changed selection")
                previous["last_polled_at"] = ts
                self._project_requests.move_to_end(request_id)
                if previous["error"] is not None:
                    raise RefreshRejected(previous["error"]["message"], previous["error"]["code"])
                return previous["receipt"], False
            if len(self._project_requests) >= MAX_REQUESTS:
                completed = next(
                    (key for key, value in self._project_requests.items()
                     if value["receipt"] is not None or value["error"] is not None),
                    None,
                )
                if completed is None:
                    raise ProjectionError("resident project-refresh capacity is exhausted")
                del self._project_requests[completed]
            self._project_requests[request_id] = {
                "project": project, "selection": selection, "last_polled_at": ts,
                "receipt": None, "error": None,
            }
            return None, True

    def pending_project_ids(self, project: str, *, now: float | None = None) -> tuple[str, ...]:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_abandoned_projects_locked(ts)
            return tuple(
                key for key, value in self._project_requests.items()
                if value["project"] == project
                and value["receipt"] is None and value["error"] is None
            )

    def has_pending_project(self, project: str, *, now: float | None = None) -> bool:
        return bool(self.pending_project_ids(project, now=now))

    def reject_project_many(
        self, request_ids: Iterable[str], message: str, *, code: str = "refresh-unavailable",
    ) -> None:
        with self._lock:
            for request_id in request_ids:
                item = self._project_requests.get(request_id)
                if item is not None and item["receipt"] is None and item["error"] is None:
                    item["error"] = {"message": message[:1024], "code": code}

    def complete_projects(
        self, project: str, request_ids: Iterable[str], *, generation: str, revision: int,
    ) -> None:
        if not generation or type(revision) is not int or revision < 1:
            return
        with self._lock:
            for request_id in request_ids:
                item = self._project_requests.get(request_id)
                if (
                    item is None or item["project"] != project
                    or item["receipt"] is not None or item["error"] is not None
                ):
                    continue
                item["receipt"] = {
                    "request_id": request_id, "generation": generation, "revision": revision,
                }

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

    def pending_projects(self, *, now: float | None = None) -> set[str]:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_abandoned_projects_locked(ts)
            return {
                value["project"] for value in self._requests.values()
                if value["receipt"] is None and value["error"] is None
            } | {
                value["project"] for value in self._project_requests.values()
                if value["receipt"] is None and value["error"] is None
            }

    def pending_request_ids(self, *, now: float | None = None) -> dict[str, set[str]]:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._prune_abandoned_projects_locked(ts)
            by_project: dict[str, set[str]] = {}
            for request_id, value in self._requests.items():
                if value["receipt"] is None and value["error"] is None:
                    by_project.setdefault(value["project"], set()).add(request_id)
            for request_id, pval in self._project_requests.items():
                if pval["receipt"] is None and pval["error"] is None:
                    by_project.setdefault(pval["project"], set()).add(f"project:{request_id}")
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


def admit_refresh(
    refreshes: RefreshRequests,
    project: str,
    selection: _Document,
    payload: _Document,
    *,
    now: float | None = None,
) -> tuple[_Document | None, _Document | None, bool, str | None]:
    """Admit a point or project refresh request without holding the producer lock."""
    if "refresh_id" in payload:
        receipt = refreshes.request(project, Selection(**selection), payload["refresh_id"])
        if receipt is None:
            return None, None, True, "requested point refresh is awaiting publication"
        return receipt, None, False, None
    if "project_refresh_id" in payload:
        proj_receipt, wake = refreshes.request_project(
            project, Selection(**selection), payload["project_refresh_id"], now=now,
        )
        if proj_receipt is None:
            return None, None, wake, "requested project refresh is awaiting publication"
        return None, proj_receipt, False, None
    return None, None, False, None


@contextmanager
def project_refresh_scope(
    refreshes: RefreshRequests, project: str, *, now: float | None = None,
) -> Iterator[list[str]]:
    """Capture pending project-refresh IDs for one full sweep and reject only them on error."""
    captured = list(refreshes.pending_project_ids(project, now=now))
    try:
        yield captured
    except BaseException as exc:
        if captured:
            refreshes.reject_project_many(captured, str(exc) or type(exc).__name__)
        raise


def list_records_strict(tracking_path: Any) -> list[Any]:
    """Enumerate and load every tracking YAML strictly, raising on directory or record errors."""
    import os
    from pathlib import Path

    from . import tracking

    root = Path(tracking_path)
    if not root.exists():
        return []
    entries: list[Path] = []
    with os.scandir(root) as it:
        for entry in it:
            is_yaml = entry.name.lower().endswith(".yaml") if os.name == "nt" else entry.name.endswith(".yaml")
            if is_yaml and entry.is_file():
                entries.append(Path(entry.path))
    entries.sort(key=lambda p: p.name)
    records: list[Any] = []
    reporting_context = None
    default_loader = getattr(tracking.load_record, "__module__", "").endswith(".tracking")
    for yaml_file in entries:
        rec = (
            tracking.load_record(yaml_file, copy_result=False, reporting_context=reporting_context)
            if default_loader
            else tracking.load_record(yaml_file, copy_result=False)
        )
        reporting_context = rec._reporting_context
        records.append(rec)
    return records


def attach_refresh_receipt(
    result: _Document,
    point_receipt: _Document | None,
    project_receipt: _Document | None,
) -> str | None:
    """Validate and attach a point or project refresh receipt; returns error message on mismatch."""
    if point_receipt is not None:
        if not receipt_matches(point_receipt, result):
            return "Point-refresh receipt does not match the selected record"
        result["point_refresh"] = point_receipt
    if project_receipt is not None:
        if not project_refresh_receipt_matches(project_receipt, result):
            return "Project-refresh receipt does not match the published projection"
        result["project_refresh"] = project_receipt
    return None
