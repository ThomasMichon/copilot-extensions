"""Bridge-claim coordination and bounded checkout-occupancy guards for dead-pane recovery."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import re
import time
from typing import Any


def _bridge_owner_dir() -> Path:
    from . import sessions

    state_dir = sessions._session_state_dir()
    return state_dir.parent / f".{state_dir.name}.worktree-bridge-owners"


def _bridge_owner_rev_path(worktree_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", worktree_id)
    return _bridge_owner_dir() / f"{safe}.json"


@contextmanager
def worktree_bridge_claim_guard(
    worktree_id: str,
    *,
    timeout: float = 2.0,
    deadline: float | None = None,
) -> Iterator[None]:
    """Serialize per-worktree Bridge claim publication against dead-pane recovery admission."""
    from single_instance_lease import AlreadyRunningError, SingleInstance

    if not worktree_id:
        yield
        return
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", worktree_id)
    lease = SingleInstance(
        _bridge_owner_dir(), service="worktree bridge claim", lock_name=f"{safe}.lock",
    )
    eff_deadline = deadline if deadline is not None else (time.monotonic() + max(0.0, float(timeout)))
    while True:
        try:
            lease.acquire()
            break
        except AlreadyRunningError as exc:
            if time.monotonic() >= eff_deadline:
                raise TimeoutError(f"worktree bridge claim lock busy for {worktree_id}") from exc
            time.sleep(min(0.01, max(0.0, eff_deadline - time.monotonic())))
    try:
        yield
    finally:
        lease.release()


def record_worktree_bridge_owner_revision(
    worktree_id: str,
    session_id: str,
    pid: int,
    *,
    state: str = "published",
    writer_pid: int | None = None,
) -> None:
    """Atomically bump the per-worktree Bridge ownership revision (fail-closed; raises on I/O failure)."""
    from . import dead_pane_args, locks, sessions

    if not worktree_id or not session_id or not isinstance(pid, int) or isinstance(pid, bool):
        raise dead_pane_args.RetirementMarkerError("invalid bridge owner revision arguments")
    path = _bridge_owner_rev_path(worktree_id)
    state_dir = sessions._session_state_dir()
    prev = 0
    prior_sids: list[str] = []
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            if type(existing.get("revision")) is int and existing["revision"] >= 0:
                prev = int(existing["revision"])
            raw_sids = existing.get("session_ids")
            if isinstance(raw_sids, list):
                for item in raw_sids:
                    if isinstance(item, str) and item and (state_dir / item / "bridge.lock").exists():
                        prior_sids.append(item)
            old_sid = existing.get("session_id")
            if isinstance(old_sid, str) and old_sid and old_sid not in prior_sids and (state_dir / old_sid / "bridge.lock").exists():
                prior_sids.append(old_sid)
    except (FileNotFoundError, OSError, UnicodeError, ValueError):
        prev = 0
    if session_id not in prior_sids:
        prior_sids.append(session_id)
    merged_sids = prior_sids[-64:]
    eff_writer_pid = os.getpid() if writer_pid is None else writer_pid
    dead_pane_args._atomic_write_json(
        path,
        {
            "revision": prev + 1,
            "state": state,
            "worktree_id": worktree_id,
            "session_id": session_id,
            "session_ids": merged_sids,
            "pid": pid,
            "start_time": locks.process_start_time(pid) if pid > 0 else None,
            "writer_pid": eff_writer_pid,
            "writer_start_time": locks.process_start_time(eff_writer_pid) if eff_writer_pid > 0 else None,
            "updated_at": time.time(),
        },
    )


def reserve_worktree_bridge_claim(worktree_id: str, session_id: str, pid: int) -> bool:
    """Reserve a worktree before spawning a local Bridge child so recovery cannot race spawn."""
    from . import dead_pane_args

    try:
        with worktree_bridge_claim_guard(worktree_id, timeout=5.0):
            record_worktree_bridge_owner_revision(
                worktree_id, session_id, pid, state="reserved", writer_pid=pid,
            )
            return True
    except (dead_pane_args.RetirementMarkerError, TimeoutError, OSError):
        return False


def release_worktree_bridge_claim(worktree_id: str, session_id: str, pid: int) -> bool:
    """Release an unspawned Bridge reservation when launch fails before bridge.lock publication."""
    from . import dead_pane_args

    try:
        with worktree_bridge_claim_guard(worktree_id, timeout=5.0):
            path = _bridge_owner_rev_path(worktree_id)
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return True
            except (OSError, UnicodeError, ValueError):
                return False
            if (
                isinstance(existing, dict)
                and existing.get("state") == "reserved"
                and existing.get("session_id") == session_id
                and existing.get("writer_pid") == pid
            ):
                record_worktree_bridge_owner_revision(
                    worktree_id, session_id, pid, state="aborted", writer_pid=pid,
                )
            return True
    except (dead_pane_args.RetirementMarkerError, TimeoutError, OSError):
        return False


def publish_worktree_bridge_lock(
    lock_path: Path,
    *,
    worktree_id: str,
    session_id: str,
    pid: int,
    extra: dict[str, Any],
) -> bool:
    """Coordinate Bridge lock publication with recovery admission so incomplete claims fail closed."""
    from . import dead_pane_args, locks

    try:
        with worktree_bridge_claim_guard(worktree_id, timeout=5.0):
            record_worktree_bridge_owner_revision(worktree_id, session_id, pid, state="publishing")
            ok = locks.write_lock(lock_path, pid=pid, extra=extra)
            if ok:
                # Lock is already installed and durable 'publishing' record lists this session;
                # preserve the successful write_lock result if only the final phase update fails.
                try:
                    record_worktree_bridge_owner_revision(worktree_id, session_id, pid, state="published")
                except dead_pane_args.RetirementMarkerError:
                    pass
                return True
            try:
                record_worktree_bridge_owner_revision(worktree_id, session_id, pid, state="aborted")
            except dead_pane_args.RetirementMarkerError:
                pass
            return False
    except (dead_pane_args.RetirementMarkerError, TimeoutError, OSError):
        return False


def snapshot_worktree_bridge_revision(worktree_id: str) -> int | None:
    """Read the O(1) worktree-scoped Bridge ownership revision (0 if absent, None if unreadable)."""
    if not worktree_id:
        return 0
    path = _bridge_owner_rev_path(worktree_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or type(data.get("revision")) is not int or data["revision"] < 0:
        return None
    return int(data["revision"])


def snapshot_session_state_mtime_ns() -> int | None:
    """Single O(1) ``stat()`` of ``session-state`` dir to detect any new unregistered session/Bridge dir."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    try:
        return int(state_dir.stat().st_mtime_ns)
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _check_single_bridge_lock(lock_path: Path) -> str | None:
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
    if locks.lock_is_running(data):
        return "active-bridge-owner"
    return None


def check_worktree_bridge_claims(worktree_id: str) -> str | None:
    """Check coordinated worktree Bridge reservations, publishing claims, and recorded bridge.lock files."""
    from . import locks, sessions

    if not worktree_id:
        return None
    state_dir = sessions._session_state_dir()
    rev_path = _bridge_owner_rev_path(worktree_id)
    try:
        rev_data = json.loads(rev_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError):
        return "bridge-owner-unverified"
    if not isinstance(rev_data, dict):
        return "bridge-owner-unverified"
    if rev_data.get("state") in {"reserved", "publishing"}:
        writer_pid = rev_data.get("writer_pid")
        owner_pid = rev_data.get("pid")
        if type(writer_pid) is int and writer_pid > 0 and locks.lock_is_running(
            {"pid": writer_pid, "start_time": rev_data.get("writer_start_time")}
        ):
            return "active-bridge-owner"
        if type(owner_pid) is int and owner_pid > 0 and locks.lock_is_running(
            {"pid": owner_pid, "start_time": rev_data.get("start_time")}
        ):
            return "active-bridge-owner"
    claimed_sids: list[str] = []
    raw_sids = rev_data.get("session_ids")
    if isinstance(raw_sids, list):
        claimed_sids.extend(item for item in raw_sids if isinstance(item, str) and item)
    single_sid = rev_data.get("session_id")
    if isinstance(single_sid, str) and single_sid and single_sid not in claimed_sids:
        claimed_sids.append(single_sid)
    for claimed_sid in claimed_sids:
        if err := _check_single_bridge_lock(state_dir / claimed_sid / "bridge.lock"):
            return err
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
    preflight_bridge_revision: int | None = None,
) -> str | None:
    """O(1) target-session ownership + coordinated Bridge claim check safe inside ``.finalize.lock``."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    if preflight_bridge_revision is not None:
        current_rev = snapshot_worktree_bridge_revision(record.worktree_id)
        if current_rev is None:
            return "bridge-owner-unverified"
        if current_rev != preflight_bridge_revision:
            return "owner-evidence-stale-retry-preflight"
    if err := check_worktree_bridge_claims(record.worktree_id):
        return err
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
