"""Bounded Bridge-lock and checkout-occupancy guards for Windows dead-pane recovery."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import re
import time
from typing import Any


def snapshot_session_state_mtime_ns() -> int | None:
    """Single O(1) ``stat()`` of ``session-state`` dir to detect any new unregistered session dir."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    try:
        return int(state_dir.stat().st_mtime_ns)
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _check_single_bridge_lock(lock_path: Path, *, expected_worktree_id: str | None = None) -> str | None:
    from . import locks

    try:
        raw = lock_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return "bridge-owner-unverified"
    try:
        data = json.loads(raw)
    except ValueError:
        return "bridge-owner-unverified"
    if (
        not isinstance(data, dict)
        or type(data.get("pid")) is not int
        or data["pid"] <= 0
        or not isinstance(data.get("worktree_id"), str)
        or not data["worktree_id"]
    ):
        return "bridge-owner-unverified"
    if expected_worktree_id is not None and data["worktree_id"] != expected_worktree_id:
        return None
    if locks.lock_is_running(data):
        return "active-bridge-owner"
    return None


def check_live_bridge_owner_bounded(
    worktree_id: str,
    *,
    deadline: float | None = None,
) -> str | None:
    """Deadline-bounded scan of ``<session-state>/*/bridge.lock`` reading each lock directly (fail-closed on EACCES)."""
    from . import sessions

    if not worktree_id:
        return None
    eff_deadline = deadline if deadline is not None else (time.monotonic() + 1.5)
    if time.monotonic() >= eff_deadline:
        return "bridge-owner-unverified"
    state_dir = sessions._session_state_dir()
    try:
        with os.scandir(state_dir) as entries:
            for idx, entry in enumerate(entries):
                if idx and (idx & 63) == 0 and time.monotonic() >= eff_deadline:
                    return "bridge-owner-unverified"
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    return "bridge-owner-unverified"
                if err := _check_single_bridge_lock(Path(entry.path) / "bridge.lock", expected_worktree_id=worktree_id):
                    return err
    except FileNotFoundError:
        return None
    except OSError:
        return "bridge-owner-unverified"
    return None


def _check_unregistered_session_owners_bounded(
    worktree_id: str,
    worktree_path: str,
    *,
    registered_sids: set[str],
    deadline: float | None = None,
) -> str | None:
    """Single-pass deadline-bounded scan of ``<session-state>/*`` for unregistered ``bridge.lock`` and ``inuse.*.lock``."""
    from . import reclaim, session_liveness, sessions

    eff_deadline = deadline if deadline is not None else (time.monotonic() + 1.5)
    if time.monotonic() >= eff_deadline:
        return "process-owner-unverified"
    state_dir = sessions._session_state_dir()
    try:
        with os.scandir(state_dir) as entries:
            for entry in entries:
                if time.monotonic() >= eff_deadline:
                    return "process-owner-unverified"
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    return "process-owner-unverified"
                entry_path = Path(entry.path)
                inuse_names: list[str] = []
                has_bridge = False
                try:
                    with os.scandir(entry.path) as sub:
                        for sub_idx, item in enumerate(sub):
                            if sub_idx and (sub_idx & 31) == 0 and time.monotonic() >= eff_deadline:
                                return "process-owner-unverified"
                            low = item.name.lower()
                            if low == "bridge.lock":
                                has_bridge = True
                            elif entry.name not in registered_sids and low.startswith("inuse.") and low.endswith(".lock"):
                                inuse_names.append(item.name)
                except FileNotFoundError:
                    continue
                except OSError:
                    return "process-owner-unverified"
                if has_bridge:
                    if time.monotonic() >= eff_deadline:
                        return "process-owner-unverified"
                    if err := _check_single_bridge_lock(entry_path / "bridge.lock", expected_worktree_id=worktree_id):
                        return err
                if not inuse_names:
                    continue
                if time.monotonic() >= eff_deadline:
                    return "process-owner-unverified"
                cwd = reclaim._session_cwd(entry_path)
                if cwd and worktree_path and not reclaim._cwd_under(cwd, worktree_path):
                    continue
                for name in inuse_names:
                    if time.monotonic() >= eff_deadline:
                        return "process-owner-unverified"
                    match = re.fullmatch(r"inuse\.(\d+)\.lock", name, re.IGNORECASE)
                    if match is None or int(match[1]) <= 0:
                        return "process-owner-unverified"
                    pid = int(match[1])
                    state = session_liveness.lock_pid_state(pid, lock_path=entry_path / name)
                    if state is None:
                        return "process-owner-unverified"
                    if state is True:
                        return "process-owner-unverified" if not cwd else "active-copilot-owner"
    except FileNotFoundError:
        return None
    except OSError:
        return "process-owner-unverified"
    return None


def check_detached_historical_sessions(record: Any, head_id: str | None) -> str | None:
    """Match ``fast_launch_guard.check_fast_cold_admission``: refuse existing detached historical session dirs."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    seen: set[str] = set()
    for item in getattr(record, "sessions", None) or ():
        candidate = getattr(item, "session_id", None)
        if not isinstance(candidate, str) or not candidate or candidate == head_id or candidate in seen:
            continue
        seen.add(candidate)
        sdir = state_dir / candidate
        try:
            if not sdir.exists():
                continue
            if not sdir.is_dir() or sessions._is_detached_session(sdir):
                return "process-owner-unverified"
        except OSError:
            return "process-owner-unverified"
    return None


def check_target_session_owners(
    record: Any,
    head_id: str | None,
    *,
    check_liveness: Any,
    preflight_session_dir_mtime_ns: int | None = None,
    deadline: float | None = None,
) -> str | None:
    """Target-session ownership + deadline-bounded ``bridge.lock`` verification safe inside ``.finalize.lock``."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    if preflight_session_dir_mtime_ns is not None:
        current_mtime = snapshot_session_state_mtime_ns()
        if current_mtime is None or current_mtime != preflight_session_dir_mtime_ns:
            return "owner-evidence-stale-retry-preflight"
    if detached_err := check_detached_historical_sessions(record, head_id):
        return detached_err
    seen: set[str] = set()
    for candidate in (head_id, *(item.session_id for item in (getattr(record, "sessions", None) or ()) if item.session_id)):
        if not isinstance(candidate, str) or not candidate or candidate in seen:
            continue
        seen.add(candidate)
        state = check_liveness(candidate)
        if state == "live":
            return "active-copilot-owner"
        if state != "dead":
            return "process-owner-unverified"
        if err := _check_single_bridge_lock(state_dir / candidate / "bridge.lock"):
            return err
    if unreg_err := _check_unregistered_session_owners_bounded(
        record.worktree_id, getattr(record, "worktree_path", ""), registered_sids=seen, deadline=deadline,
    ):
        return unreg_err
    return None


@dataclass(frozen=True)
class CheckoutCensusSnapshot:
    """Single-pass Windows preflight process census used to bound admission CWD rechecks."""

    worktree_path: str
    worktree_id: str
    pids: dict[int, str | None]
    readable_pids: frozenset[int]


def _win_ancestors(table: dict[int, dict[str, Any]] | None) -> set[int]:
    from . import procs

    self_pid = os.getpid()
    ancestors: set[int] = {self_pid}
    cur: int | None = self_pid
    for _ in range(16):
        if table is not None:
            info = table.get(cur) if cur is not None else None
            nxt = int(info.get("ppid") or 0) or None if info is not None else None
        else:
            nxt = procs.parent_pid(cur) if cur else None
        if not nxt or nxt in ancestors:
            break
        ancestors.add(nxt)
        cur = nxt
    return ancestors


def _is_default_checkout_blocker(checkout_blocker: Any) -> bool:
    from . import dead_pane_recovery, procs

    if checkout_blocker is None:
        return dead_pane_recovery._default_checkout_blocker is dead_pane_recovery._ORIGINAL_DEFAULT_CHECKOUT_BLOCKER
    return (
        checkout_blocker is procs.checkout_retirement_blocker
        or checkout_blocker is dead_pane_recovery._ORIGINAL_DEFAULT_CHECKOUT_BLOCKER
    )


def _check_unreadable_cmd_association(pid: int, wt_token: str, root_cf: str) -> str | None:
    from . import dead_pane_recovery, windows_process_census

    cmd = (windows_process_census.command_line(pid) or "").casefold()
    if cmd and (wt_token in cmd or root_cf in cmd) and dead_pane_recovery._pane_pid_running(pid):
        return "checkout-process-unverified"
    return None


def capture_checkout_census(
    worktree_path: str,
    *,
    worktree_id: str,
    checkout_blocker: Any = None,
) -> tuple[CheckoutCensusSnapshot | None, str | None]:
    """Run the full single-pass checkout occupancy + unreadable-CWD census OUTSIDE ``.finalize.lock``."""
    from . import dead_pane_recovery, locks, procs

    if not _is_default_checkout_blocker(checkout_blocker):
        blocker_fn = checkout_blocker if checkout_blocker is not None else dead_pane_recovery._default_checkout_blocker
        try:
            return None, ("active-checkout-process" if blocker_fn(worktree_path) else None)
        except Exception:
            return None, "checkout-process-unverified"
    if platform.system() != "Windows":
        try:
            return None, ("active-checkout-process" if procs.checkout_retirement_blocker(worktree_path) else None)
        except Exception:
            return None, "checkout-process-unverified"
    try:
        root = procs._physical_path(worktree_path, strict=True)
        if procs._is_under(procs._physical_path(os.getcwd()), root):
            return None, "active-checkout-process"
        k32 = procs._win_kernel32()
    except OSError:
        return None, "checkout-process-unverified"
    table = locks.windows_process_table()
    if table is None or os.getpid() not in table:
        try:
            pids_list = procs._win_enum_pids(strict=True)
        except OSError:
            return None, "checkout-process-unverified"
        if os.getpid() not in pids_list:
            return None, "checkout-process-unverified"
        pid_map: dict[int, str | None] = {p: None for p in pids_list}
        ancestors = _win_ancestors(None)
    else:
        pid_map = {p: info.get("start_time") for p, info in table.items()}
        ancestors = _win_ancestors(table)
    wt_token = worktree_id.casefold()
    root_cf = os.path.normcase(os.path.abspath(root)).casefold()
    self_pid = os.getpid()
    readable_pids: set[int] = set()
    for pid in pid_map:
        if pid == self_pid:
            continue
        try:
            cwd, _exe = procs._win_read_cwd(k32, pid)
        except OSError:
            cwd = ""
        if cwd:
            if procs._is_under(procs._physical_path(cwd), root):
                return None, "active-checkout-process"
            readable_pids.add(pid)
        elif pid not in ancestors:
            if err := _check_unreadable_cmd_association(pid, wt_token, root_cf):
                return None, err
    return CheckoutCensusSnapshot(worktree_path=root, worktree_id=worktree_id, pids=pid_map, readable_pids=frozenset(readable_pids)), None


def check_checkout_occupancy_at_admission(
    worktree_path: str,
    *,
    worktree_id: str,
    checkout_blocker: Any = None,
    preflight_census: CheckoutCensusSnapshot | None = None,
    deadline: float | None = None,
) -> str | None:
    """Strictly time-bounded single-pass admission check for processes entering the checkout."""
    from . import dead_pane_recovery, locks, procs

    eff_deadline = deadline if deadline is not None else (time.monotonic() + 0.5)
    if not _is_default_checkout_blocker(checkout_blocker):
        blocker_fn = checkout_blocker if checkout_blocker is not None else dead_pane_recovery._default_checkout_blocker
        try:
            return "active-checkout-process" if blocker_fn(worktree_path) else None
        except Exception:
            return "checkout-process-unverified"
    if platform.system() != "Windows":
        if time.monotonic() >= eff_deadline:
            return "checkout-process-unverified"
        try:
            return "active-checkout-process" if procs.checkout_retirement_blocker(worktree_path) else None
        except Exception:
            return "checkout-process-unverified"
    if time.monotonic() >= eff_deadline:
        return "checkout-process-unverified"
    try:
        root = procs._physical_path(worktree_path, strict=True)
        if procs._is_under(procs._physical_path(os.getcwd()), root):
            return "active-checkout-process"
        k32 = procs._win_kernel32()
    except OSError:
        return "checkout-process-unverified"
    table = locks.windows_process_table()
    if table is None or os.getpid() not in table:
        return "checkout-process-unverified"
    ancestors = _win_ancestors(table)
    wt_token = worktree_id.casefold()
    root_cf = os.path.normcase(os.path.abspath(root)).casefold()
    self_pid = os.getpid()
    delta_census = (
        preflight_census
        if preflight_census is not None and preflight_census.worktree_id == worktree_id
        else None
    )
    for pid, info in table.items():
        if pid == self_pid:
            continue
        if time.monotonic() >= eff_deadline:
            return "checkout-process-unverified"
        is_new = (
            delta_census is None
            or pid not in delta_census.pids
            or delta_census.pids[pid] != info.get("start_time")
        )
        try:
            cwd, _exe = procs._win_read_cwd(k32, pid)
        except OSError:
            cwd = ""
        if cwd:
            if procs._is_under(procs._physical_path(cwd), root):
                return "active-checkout-process"
        elif pid not in ancestors:
            if not is_new and delta_census is not None and pid not in delta_census.readable_pids:
                # Same process is STILL unreadable; reuse preflight command-line check done outside lock.
                continue
            if err := _check_unreadable_cmd_association(pid, wt_token, root_cf):
                return err
    return None
