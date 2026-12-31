"""Per-bucket native read pacing and multi-PR exponential backoff for ReplayObserver."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import math
import threading
import time
from typing import TypeVar
from urllib.parse import urlsplit

READ_DEFERRED = object()
TargetKey = tuple[str, str, int]
_W = TypeVar("_W")


def canonical_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    host = (parsed.hostname or "").casefold()
    port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    authority = f"{host}:{port}" if host else endpoint.rstrip("/")
    return f"{parsed.scheme.casefold()}://{authority}{parsed.path.rstrip('/')}"


def select_waiting_slice(
    waiting: list[_W],
    *,
    burst_limit: int | None,
    cursor: int,
    prefer_waiting_turn: bool,
) -> tuple[list[_W], int, bool]:
    """Select bounded waiting targets fairly across cycles without starving periodic reads."""
    if burst_limit == 0:
        return [], cursor, prefer_waiting_turn
    if burst_limit is None or not waiting:
        return waiting, cursor, prefer_waiting_turn
    if burst_limit == 1:
        budget = 1 if prefer_waiting_turn else 0
        next_toggle = not prefer_waiting_turn
    else:
        budget = max(1, burst_limit // 2)
        next_toggle = prefer_waiting_turn
    start = cursor % len(waiting)
    selected = (waiting[start:] + waiting[:start])[:budget]
    return selected, (start + len(selected)) % len(waiting), next_toggle


def select_window(
    all_keys: list[TargetKey],
    cursor: int,
    limit: int,
    resume: dict[str, TargetKey],
    scope_id: Callable[[TargetKey], str],
) -> tuple[list[TargetKey], list[TargetKey], int]:
    """Rotate periodic target ring while honoring per-scope deferred resume cursors."""
    if not all_keys:
        return [], [], 0
    start = cursor % len(all_keys)
    rotated = all_keys[start:] + all_keys[:start]
    for scope_key, target_key in list(resume.items()):
        indices = [idx for idx, key in enumerate(rotated) if scope_id(key) == scope_key]
        if not indices:
            resume.pop(scope_key, None)
            continue
        scope_sorted = sorted(rotated[idx] for idx in indices)
        offset = next((i for i, key in enumerate(scope_sorted) if key >= target_key), 0)
        scope_rotated = scope_sorted[offset:] + scope_sorted[:offset]
        for idx, key in zip(indices, scope_rotated):
            rotated[idx] = key
    return rotated[:limit], rotated, start


def advance_window(
    all_keys: list[TargetKey],
    rotated: list[TargetKey],
    window: list[TargetKey],
    start: int,
    completed_keys: set[TargetKey],
    deferred_keys: set[TargetKey],
    completed_count: int,
    resume: dict[str, TargetKey],
    scope_id: Callable[[TargetKey], str],
) -> int:
    """Advance periodic target ring and per-scope deferred resume pointers cleanly."""
    by_scope: dict[str, list[TargetKey]] = {}
    for key in window:
        by_scope.setdefault(scope_id(key), []).append(key)
    window_deferred = [key for key in window if key in deferred_keys]
    for scope_key, items in by_scope.items():
        first_deferred = next(
            (key for key in items if key in deferred_keys and key not in completed_keys), None,
        )
        first_unfinished = next((key for key in items if key not in completed_keys), None)
        if first_deferred is not None:
            resume[scope_key] = first_deferred
        elif scope_key in resume:
            if first_unfinished is not None:
                resume[scope_key] = first_unfinished
            else:
                all_scope = sorted(key for key in all_keys if scope_id(key) == scope_key)
                if not all_scope or items[-1] == all_scope[-1]:
                    resume.pop(scope_key, None)
                else:
                    idx = all_scope.index(items[-1])
                    resume[scope_key] = all_scope[(idx + 1) % len(all_scope)]
    if not window_deferred:
        return start + max(1, completed_count)
    deferred_scope_ids = {scope_id(key) for key in window_deferred}
    prefix = 0
    for key in window:
        if key in completed_keys:
            prefix += 1
        else:
            break
    if any(scope_id(key) not in deferred_scope_ids for key in all_keys):
        for offset in [*range(prefix, len(rotated)), *range(0, prefix)]:
            if scope_id(rotated[offset]) not in deferred_scope_ids:
                return start + int(offset)
    return start + prefix


def validate_read_controls(
    burst_limit: int | None,
    pacing_seconds: float | None,
    *,
    max_burst: int,
) -> float:
    """Validate optional burst-limit and inter-read pacing knobs; return normalized pacing."""
    if burst_limit is not None and (
        type(burst_limit) is not int or not 1 <= burst_limit <= max_burst
    ):
        raise ValueError(f"native_read_burst_limit must be an integer from 1 to {max_burst}")
    if pacing_seconds is not None and (
        isinstance(pacing_seconds, bool)
        or not isinstance(pacing_seconds, (int, float))
        or not math.isfinite(float(pacing_seconds))
        or not 0.0 <= float(pacing_seconds) <= 10.0
    ):
        raise ValueError("native_read_pacing_seconds must be a finite number from 0 to 10")
    return float(pacing_seconds) if pacing_seconds is not None else 0.0


class ReadPacingController:
    """Thread-safe pacing and multi-PR-gated exponential backoff per provider/endpoint/account."""

    def __init__(self, pacing_seconds: float = 0.0) -> None:
        self.pacing_seconds = pacing_seconds
        self._lock = threading.Lock()
        self._next_allowed: dict[tuple[str, str, str], float] = {}
        self._failed_prs: dict[tuple[str, str, str], set[tuple[str, int]]] = {}
        self._streak: dict[tuple[str, str, str], int] = {}
        self._not_before: dict[tuple[str, str, str], float] = {}

    def is_backed_off(self, bucket: tuple[str, str, str]) -> bool:
        with self._lock:
            return time.monotonic() < self._not_before.get(bucket, 0.0)

    def record_outcome(
        self,
        bucket: tuple[str, str, str],
        *,
        succeeded: bool,
        pr_keys: Iterable[tuple[str, int]] = (),
    ) -> None:
        with self._lock:
            if succeeded:
                self._failed_prs.pop(bucket, None)
                self._streak.pop(bucket, None)
                self._not_before.pop(bucket, None)
                return
            failed_prs = self._failed_prs.setdefault(bucket, set())
            before = len(failed_prs)
            added = False
            for pair in pr_keys:
                if pair not in failed_prs:
                    failed_prs.add(pair)
                    added = True
            # Require at least 2 distinct PR targets to fail consecutively before
            # tripping bucket-wide exponential backoff so one deleted/404 PR cannot
            # suppress healthy PRs in the same provider bucket.
            if len(failed_prs) >= 2 and (added or before >= 2):
                streak = self._streak.get(bucket, 0) + 1
                self._streak[bucket] = streak
                delay = min(300.0, 5.0 * (2 ** min(streak - 1, 6)))
                hold_until = time.monotonic() + delay
                self._not_before[bucket] = max(self._not_before.get(bucket, 0.0), hold_until)

    def wait_for_slot(
        self,
        bucket: tuple[str, str, str],
        *,
        stopped: threading.Event,
        check_authority: Callable[[], None],
        is_cooled_down: Callable[[], bool],
    ) -> bool:
        """Wait until a pacing slot is ready and claim it on launch without reserving future slots."""
        pacing = self.pacing_seconds
        if pacing <= 0.0:
            return not stopped.is_set() and not is_cooled_down()
        while True:
            if stopped.is_set():
                return False
            check_authority()
            if is_cooled_down():
                return False
            with self._lock:
                now = time.monotonic()
                if now < self._not_before.get(bucket, 0.0):
                    return False
                ready_at = self._next_allowed.get(bucket, 0.0)
                if now >= ready_at:
                    self._next_allowed[bucket] = now + pacing
                    return True
                remaining = ready_at - now
            time.sleep(min(0.05, remaining))
