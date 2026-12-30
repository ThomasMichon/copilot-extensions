"""Entry/parked generation binding for automatic checkout dehydration."""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import Any, Callable

from . import checkout_hydration as hydration

CANDIDATE = "dehydration-candidate.json"
DIRECT_GENERATION = "dehydration-direct.json"
ENTRY_STATE = "hydration-entry-state.json"
_UNSET = object()


def _read_entry_state(
    entry_path: Path,
    read_json: Callable[[Path], dict[str, Any] | None],
) -> tuple[str | None, str | None, float | None]:
    """Return ``(generation, state, at)`` from ``ENTRY_STATE``; raises ``ValueError`` if corrupt."""
    data = read_json(entry_path)
    if data is None:
        return None, None, None
    gen = data.get("generation")
    state = data.get("state")
    at = data.get("at")
    if not isinstance(gen, str) or not gen or state not in ("entered", "parked"):
        raise ValueError(f"malformed state file {entry_path.name}")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        raise ValueError(f"malformed timestamp in {entry_path.name}")
    return gen, state, float(at)


def _entry_window_open(state: str | None, at: float | None, *, now: float, ttl: float) -> bool:
    """True while a completed entry's launch window is still open (fail closed on skew)."""
    if state != "entered":
        return False
    if at is None:
        return True
    return (now - at) < ttl


def record_entry_generation(
    ledger: Path,
    *,
    state_dir: Callable[[Path], Path],
    candidate_lock: Callable[[Path], Any],
    write_json: Callable[[Path, dict[str, Any]], None],
    drop: Callable[[Path], None],
) -> str:
    """Drop queued/direct markers and advance the entry generation under the candidate lock."""
    base = state_dir(ledger)
    marker = base / CANDIDATE
    direct = base / DIRECT_GENERATION
    entry_path = base / ENTRY_STATE
    generation = secrets.token_hex(8)
    try:
        with candidate_lock(marker):
            drop(marker)
            drop(direct)
            write_json(
                entry_path,
                {"version": 1, "state": "entered", "generation": generation, "at": time.time()},
            )
    except TimeoutError as exc:
        raise hydration.HydrationRefused("busy", f"the dehydration candidate is locked: {exc}") from exc
    return generation


def record_parked_generation(
    entry_path: Path,
    generation: str,
    *,
    write_json: Callable[[Path, dict[str, Any]], None],
    now: float | None = None,
) -> None:
    """Record a post-exit parked generation (caller must hold ``_candidate_lock``)."""
    write_json(
        entry_path,
        {
            "version": 1,
            "state": "parked",
            "generation": generation,
            "at": time.time() if now is None else now,
        },
    )


def current_entry_generation(
    ledger: Path,
    *,
    state_dir: Callable[[Path], Path],
    candidate_lock: Callable[[Path], Any],
    read_json: Callable[[Path], dict[str, Any] | None],
) -> str | None:
    """Read the current entry/parked generation under the candidate lock; fails closed."""
    base = state_dir(ledger)
    try:
        with candidate_lock(base / CANDIDATE):
            gen, _state, _at = _read_entry_state(base / ENTRY_STATE, read_json)
            return gen
    except TimeoutError as exc:
        raise hydration.HydrationRefused("busy", f"the dehydration candidate is locked: {exc}") from exc
    except ValueError as exc:
        raise hydration.HydrationRefused("record-unreadable", str(exc)) from exc


def automatic_entry_refusal(
    ledger: Path,
    *,
    state_dir: Callable[[Path], Path],
    candidate_lock: Callable[[Path], Any],
    read_json: Callable[[Path], dict[str, Any] | None],
    ttl: float,
    expected_generation: object = _UNSET,
    now: float | None = None,
) -> str | None:
    """Return a refusal code when entry generation supersedes an automatic request."""
    base = state_dir(ledger)
    cur_now = time.time() if now is None else now
    try:
        with candidate_lock(base / CANDIDATE):
            gen, state, at = _read_entry_state(base / ENTRY_STATE, read_json)
    except TimeoutError:
        return "busy"
    except ValueError:
        return "record-unreadable"
    if expected_generation is not _UNSET and gen != expected_generation:
        return "superseded"
    if _entry_window_open(state, at, now=cur_now, ttl=ttl):
        return "superseded"
    return None


def arm_automatic_generation(
    ledger: Path,
    *,
    state_dir: Callable[[Path], Path],
    candidate_lock: Callable[[Path], Any],
    read_json: Callable[[Path], dict[str, Any] | None],
    write_json: Callable[[Path, dict[str, Any]], None],
    ttl: float,
    expected_generation: object = _UNSET,
    now: float | None = None,
) -> tuple[Path, str]:
    """Bind a direct automatic request to the current parked/entry generation.

    Refuses with ``superseded`` if an entry completed before publication (either
    rotating past ``expected_generation`` or leaving an unsettled entry window
    open before the next session registers/exits).
    """
    base = state_dir(ledger)
    lock_marker = base / CANDIDATE
    direct_marker = base / DIRECT_GENERATION
    entry_path = base / ENTRY_STATE
    cur_now = time.time() if now is None else now
    generation = secrets.token_hex(8)
    try:
        with candidate_lock(lock_marker):
            cur_gen, cur_state, cur_at = _read_entry_state(entry_path, read_json)
            if expected_generation is not _UNSET and cur_gen != expected_generation:
                raise hydration.HydrationRefused(
                    "superseded",
                    "worktree entry generation changed before automatic dehydration armed",
                )
            if _entry_window_open(cur_state, cur_at, now=cur_now, ttl=ttl):
                raise hydration.HydrationRefused(
                    "superseded",
                    "a recent entry prepared this worktree; deferring automatic dehydration",
                )
            write_json(
                direct_marker,
                {
                    "version": 1,
                    "exited_at": cur_now,
                    "attempts": 0,
                    "generation": generation,
                    "entry_generation": cur_gen,
                },
            )
    except hydration.HydrationRefused:
        raise
    except TimeoutError as exc:
        raise hydration.HydrationRefused("busy", f"the dehydration candidate is locked: {exc}") from exc
    except ValueError as exc:
        raise hydration.HydrationRefused("record-unreadable", str(exc)) from exc
    return direct_marker, generation


def verify_marker_generation_locked(
    marker: Path,
    generation: str,
    *,
    read_json: Callable[[Path], dict[str, Any] | None],
    ttl: float,
    now: float | None = None,
) -> str | None:
    """Verify marker generation and entry-generation binding (caller holds ``_candidate_lock``)."""
    try:
        data = read_json(marker)
    except ValueError:
        return "superseded"
    if not data or data.get("generation") != generation:
        return "superseded"
    try:
        cur_gen, cur_state, cur_at = _read_entry_state(marker.with_name(ENTRY_STATE), read_json)
    except ValueError:
        return "record-unreadable"
    if "entry_generation" in data and cur_gen != data.get("entry_generation"):
        return "superseded"
    cur_now = time.time() if now is None else now
    if _entry_window_open(cur_state, cur_at, now=cur_now, ttl=ttl):
        return "superseded"
    return None


def drop_generation(
    marker: Path,
    generation: str,
    *,
    candidate_lock: Callable[[Path], Any],
    read_json: Callable[[Path], dict[str, Any] | None],
    drop: Callable[[Path], None],
) -> None:
    """Drop ``marker`` only while its generation is still ``generation``."""
    try:
        with candidate_lock(marker):
            try:
                data = read_json(marker)
            except ValueError:
                data = None
            if data is not None and data.get("generation") == generation:
                drop(marker)
    except TimeoutError:
        pass


def retain_candidate(
    marker: Path,
    generation: str,
    reason: str,
    *,
    max_attempts: int,
    candidate_lock: Callable[[Path], Any],
    read_json: Callable[[Path], dict[str, Any] | None],
    write_json: Callable[[Path, dict[str, Any]], None],
    drop: Callable[[Path], None],
) -> str:
    """Count a transient refusal for ``generation``; never recreates a withdrawn candidate."""
    try:
        with candidate_lock(marker):
            try:
                data = read_json(marker)
            except ValueError:
                data = None
            if data is None or data.get("generation") != generation:
                return "superseded"
            attempts = int(data.get("attempts", 0) or 0) + 1
            if attempts >= max_attempts:
                drop(marker)
                return "expired"
            write_json(marker, {**data, "attempts": attempts, "last_reason": reason})
            return "retained"
    except TimeoutError:
        return "retained"


def release_automatic_generation(
    marker: Path,
    generation: str,
    *,
    candidate_lock: Callable[[Path], Any],
    read_json: Callable[[Path], dict[str, Any] | None],
    drop: Callable[[Path], None],
) -> None:
    """Drop an armed CLI automatic generation only if no entry or newer request replaced it."""
    try:
        with candidate_lock(marker.with_name(CANDIDATE)):
            try:
                data = read_json(marker)
            except ValueError:
                data = None
            if data is not None and data.get("generation") == generation:
                drop(marker)
    except TimeoutError:
        pass
