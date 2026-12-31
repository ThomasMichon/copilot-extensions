"""Precise session->process reclamation for worktree-bound Copilot CLIs.

Resolves the *exact* live Copilot process(es) bound to a worktree's session via
Copilot's own ``inuse.<pid>.lock`` claim -- the authoritative pid<->session link
that the CLI itself writes into a session-state directory. Because the binding
comes from that lock file (not from a working-directory guess), a stray or
orphaned session can be freed **without "splashing"** onto a sibling session or
an unrelated worktree that merely shares a working directory.

Each resolved process is classified by **homing**:

* ``mux``  -- an ancestor is ``tmux``/``psmux``: the Copilot is wrapped by the
  multiplexer, so it is already legible to (and reapable by) the ``wt-<id>``
  mux-session fleet view (``restart``/reap).
* ``bare`` -- no multiplexer ancestor: a Copilot launched straight in a
  terminal (e.g. ``copilot`` in a shell, then ``/resume``). These are invisible
  to the mux-session fleet view, so they accumulate as un-reapable orphans when
  their terminal is closed or wedged. This is the case the reaper exists for.

This is the derive-don't-duplicate reclaim primitive behind
``agent-worktrees reap-session``: it stores no new state, deriving the
pid<->session<->worktree binding at read time from the owning layer's lock
files. Freeing an idle orphan **loses nothing** -- the session stays resumable
from its recovered on-disk state (agent-fabric vision, reclaim-idle-process).
"""

from __future__ import annotations

from typing import Any
from collections.abc import Iterable


import os
import platform
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import locks, sessions, tracking
from . import process_table_cache  # noqa: F401 -- compatibility export for binding consumers
from .reclaim_binding import resolve_bound_copilots

__all__ = [
    "build_process_table",
    "homing_of",
    "descendants_of",
    "mux_ancestors_of",
    "resolve_bound_copilots",
    "find_bare_orphans",
    "bare_orphan_worktree_ids",
    "live_bridge_worktrees",
    "reap_bound_copilots",
    "ensure_session_copilot_reaped",
    "filter_stop_unreachable",
    "teardown_detached_mux",
]

_MUX_NAMES = ("psmux", "tmux")


# ---------------------------------------------------------------------------
# Process table (pid -> {ppid, name, start_time}) -- one snapshot
# ---------------------------------------------------------------------------

def _process_table_windows() -> dict[int, dict[str, Any]]:
    """Snapshot every process via single-syscall NtQuerySystemInformation, falling back to Toolhelp32."""
    nt_table = locks.windows_process_table()
    if nt_table is not None:
        return nt_table

    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return {}
    table: dict[int, dict[str, Any]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            name = Path(entry.szExeFile).name.lower()
            pid = int(entry.th32ProcessID)
            table[pid] = {
                "ppid": int(entry.th32ParentProcessID),
                "name": name,
                "start_time": locks.process_start_time(pid),
            }
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return table


def _process_table_posix() -> dict[int, dict[str, Any]]:
    """Snapshot every readable process via ``/proc/<pid>/stat``."""
    table: dict[int, dict[str, Any]] = {}
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return table
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat = (entry / "stat").read_text(errors="ignore")
        except OSError:
            continue
        # comm (field 2) may contain spaces/parens -- split on the LAST ')'.
        rparen = stat.rfind(")")
        lparen = stat.find("(")
        if rparen == -1 or lparen == -1:
            continue
        comm = stat[lparen + 1:rparen]
        rest = stat[rparen + 1:].split()
        # After comm: state (0), ppid (1), starttime (19).
        if len(rest) < 20:
            continue
        try:
            ppid = int(rest[1])
        except ValueError:
            continue
        start_time = rest[19] if rest[19].isdigit() else None
        table[pid] = {
            "ppid": ppid,
            "name": comm.lower(),
            "start_time": start_time,
        }
    return table


def build_process_table() -> dict[int, dict[str, Any]]:
    """Return a ``{pid: {ppid, name, start_time}}`` process snapshot.

    One best-effort snapshot used for ancestry (mux vs. bare) and descendant
    (child-tree) resolution. Empty dict if enumeration fails.
    """
    try:
        if platform.system() == "Windows":
            return _process_table_windows()
        return _process_table_posix()
    except OSError:
        return {}


def homing_of(pid: int, table: dict[int, dict[str, Any]]) -> str:
    """Classify ``pid``'s homing by walking its ancestry.

    ``mux`` if any ancestor image name is ``tmux``/``psmux``; ``bare`` if the
    ancestry is walkable but contains no multiplexer; ``unknown`` if ``pid`` is
    absent from the table.
    """
    if pid not in table:
        return "unknown"
    seen: set[int] = set()
    cur = pid
    guard = 0
    while cur in table and cur not in seen and guard < 64:
        seen.add(cur)
        name = table[cur]["name"]
        if any(m in name for m in _MUX_NAMES):
            return "mux"
        cur = table[cur]["ppid"]
        guard += 1
    return "bare"


def descendants_of(pid: int, table: dict[int, dict[str, Any]]) -> set[int]:
    """Return every transitive child pid of ``pid`` (not including ``pid``)."""
    children: dict[int, list[int]] = {}
    for p, info in table.items():
        children.setdefault(info["ppid"], []).append(p)
    out: set[int] = set()
    stack = list(children.get(pid, []))
    while stack:
        c = stack.pop()
        if c in out or c == pid:
            continue
        out.add(c)
        stack.extend(children.get(c, []))
    return out


def mux_ancestors_of(pid: int, table: dict[int, dict[str, Any]]) -> list[int]:
    """Ancestor pids whose image name is a multiplexer (``psmux``/``tmux``).

    Walks ``pid``'s ancestry (``pid`` itself excluded), nearest-first. A
    **detached** mux server (Windows: ``psmux server -s wt-<id>`` with no
    attached client) appears here as the sole mux ancestor of its pane's
    Copilot -- the handle by which a Stop-unreachable orphan session is torn
    down *by pid* when the control socket cannot reach it (see
    :func:`teardown_detached_mux`).
    """
    if pid not in table:
        return []
    out: list[int] = []
    seen: set[int] = {pid}
    cur = table[pid]["ppid"]
    guard = 0
    while cur in table and cur not in seen and guard < 64:
        seen.add(cur)
        if any(m in table[cur]["name"] for m in _MUX_NAMES):
            out.append(cur)
        cur = table[cur]["ppid"]
        guard += 1
    return out


# ---------------------------------------------------------------------------
# Resolution -- the authoritative pid<->session<->worktree binding
# ---------------------------------------------------------------------------

def _read_session_cwd(entry: Path) -> str:
    """Read a session dir's recorded working directory (``workspace.yaml``)."""
    from . import session_dir_cache

    return session_dir_cache.read_session_cwd(entry)


_session_cwd = _read_session_cwd


def _lock_pids_checked(entry: Path) -> tuple[list[int], bool]:
    """Parse ``inuse.<pid>.lock`` PIDs and report whether ``scandir`` succeeded."""
    pids: list[int] = []
    try:
        with os.scandir(entry) as items:
            names = [item.name for item in items]
    except OSError:
        return pids, False
    for name in names:
        folded = os.path.normcase(name)
        if not (folded.startswith("inuse.") and folded.endswith(".lock")):
            continue
        parts = Path(name).stem.split(".")
        if len(parts) >= 2:
            try:
                pids.append(int(parts[1]))
            except ValueError:
                continue
    return pids, True


def _read_lock_pids(entry: Path) -> list[int]:
    """Parse the pids from a session dir's ``inuse.<pid>.lock`` files.

    One ``scandir`` pass rather than a ``glob`` (the resident monitor runs this
    over every session-state directory each sweep); ``normcase`` keeps the
    platform case rules ``Path.glob`` applied."""
    return _lock_pids_checked(entry)[0]


_lock_pids = _read_lock_pids


def _cwd_under(cwd: str, root: str) -> bool:
    """True when ``cwd`` is ``root`` or a descendant (case-insensitive on Win)."""
    if not cwd or not root:
        return False
    a = sessions._normalize_path(cwd)
    b = sessions._normalize_path(root)
    if platform.system() == "Windows":
        import ntpath

        a = ntpath.normcase(ntpath.normpath(a))
        b = ntpath.normcase(ntpath.normpath(b))
    return a == b or a.startswith(b + "/") or a.startswith(b + "\\")


def _worktree_id_from_path(cwd: str) -> str | None:
    """Best-effort worktree id from a checkout path (no project context needed).

    A linked worktree lives under a ``*.worktrees`` (or ``.worktrees/<project>``)
    directory whose leaf is the worktree id. Used to label a bound Copilot when
    the tracking-backed resolver has no active project (e.g. the command runs
    from a neutral cwd like ``~``).
    """
    if not cwd:
        return None
    # Parse with the flavor the *string* implies, not the host's -- a Windows
    # checkout path (drive letter or backslash) must split into segments even
    # when this runs on Linux (and vice versa), so the reaper is host-portable
    # and the pure logic is testable on any OS.
    if "\\" in cwd or (len(cwd) >= 2 and cwd[1] == ":" and cwd[0].isalpha()):
        parts = PureWindowsPath(cwd).parts
    else:
        parts = PurePosixPath(cwd).parts
    for i, seg in enumerate(parts):
        if seg.endswith(".worktrees") or seg == ".worktrees":
            # leaf under the .worktrees container is the worktree id
            return parts[-1] if len(parts) > i + 1 else None
    return None


def _resolve_worktree_id_for_cwd(cwd: str) -> str | None:
    """Resolve a session cwd to a worktree id, project-context-tolerant.

    Prefers the authoritative tracking lookup; falls back to a path heuristic
    when no active project is resolvable (the reaper must work from any cwd).
    """
    if not cwd:
        return None
    try:
        wt = tracking.find_worktree_id_by_cwd(cwd)
        if wt:
            return wt
    except Exception:
        pass
    return _worktree_id_from_path(cwd)


_DEFAULT_RESOLVE_WORKTREE_ID_FOR_CWD = _resolve_worktree_id_for_cwd


# ---------------------------------------------------------------------------
# Surfacing -- read-only bare-orphan discovery (derive-don't-duplicate)
# ---------------------------------------------------------------------------

def find_bare_orphans(
    *, table: dict[int, dict[str, Any]] | None = None, self_pid: int | None = None,
) -> list[dict[str, Any]]:
    """Machine-wide **bare** (un-muxed) bound Copilots, minus this process's tree.

    A read-only convenience over :func:`resolve_bound_copilots` for *surfacing*
    orphans (e.g. ``doctor``, the picker): returns every bound Copilot whose
    ``homing`` is ``bare`` -- a session launched straight in a terminal, so it is
    invisible to the ``wt-<id>`` mux fleet view and lingers un-reapable when its
    terminal is closed or wedged. The caller's own session subtree is excluded
    (never report *this* Copilot, or one of its ancestors, as an orphan), mirroring
    the self-guard in ``cmd_reclaim``. Each item::

        {session_id, pid, worktree_id, cwd}

    Stores no state; everything is derived at read time. Best-effort: an empty
    list when nothing is bound (or enumeration failed).
    """
    table = process_table_cache.cached(build_process_table) if table is None else table
    me = os.getpid() if self_pid is None else self_pid
    out: list[dict[str, Any]] = []
    for f in resolve_bound_copilots(table=table):
        if f.get("homing") != "bare":
            continue
        subtree = {f["pid"]} | descendants_of(f["pid"], table)
        if me in subtree:
            continue
        out.append({
            "session_id": f["session_id"],
            "pid": f["pid"],
            "worktree_id": f["worktree_id"],
            "cwd": f["cwd"],
        })
    return out


def bare_orphan_worktree_ids(
    *, table: dict[int, dict[str, Any]] | None = None, self_pid: int | None = None,
) -> set[str]:
    """The set of worktree ids that currently host a **bare** bound Copilot.

    A convenience over :func:`find_bare_orphans` for row-level surfacing (the
    picker): reduces the machine-wide bare-orphan list to the distinct worktree
    ids so a caller can annotate each worktree's row with an "orphan" marker in
    one pass. Orphans whose cwd resolves to no worktree id are dropped (nothing
    to annotate). Best-effort; empty set when nothing is bound.
    """
    return {
        o["worktree_id"]
        for o in find_bare_orphans(table=table, self_pid=self_pid)
        if o.get("worktree_id")
    }


# ---------------------------------------------------------------------------
# Session-state lattice -- the bridge-lock layer (#4272)
# ---------------------------------------------------------------------------

def live_bridge_worktrees(*, strict: bool = False) -> set[str]:
    """Worktree ids that currently host a **live bridge-owned Copilot session**.

    The bridge-lock layer of the session-state lattice (#4272): agent-bridge
    writes a provable-liveness ``bridge.lock`` (see :mod:`agent_worktrees.locks`)
    into each Copilot session-state dir it owns, carrying the bound worktree id.
    This reads them **file-first** -- a cheap ``stat`` sweep of
    ``<session-state>/*/bridge.lock`` -- and returns the worktree ids whose lock
    is provably live (owner pid alive AND start-time matches; a crashed owner
    leaves a detectably stale lock that is skipped).

    This is the cwd-independent, cheap replacement for the off-hot-path
    ``bound_live`` reconciler at surfacing a **bare-resumed / bridge-owned**
    session (cwd=home, invisible to the mux + registered-session scans -- #1416):
    the lock *carries* the worktree id, so no attribution guess is needed.
    Best-effort by default. Strict observation refuses unreadable or malformed
    lock evidence rather than treating it as absence.
    """
    out: set[str] = set()
    try:
        state_dir = sessions._session_state_dir()
        paths: Iterable[Path]
        if strict:
            import json
            from .push_timeout import ObservationUnavailable

            try:
                with os.scandir(state_dir) as entries:
                    paths = [Path(entry.path) / "bridge.lock" for entry in entries if entry.is_dir()]
            except FileNotFoundError:
                return out
        else:
            if not state_dir.exists():
                return out
            paths = state_dir.glob("*/bridge.lock")
        for lock_path in paths:
            if strict:
                try:
                    data = json.loads(lock_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                except ValueError as error:
                    raise ObservationUnavailable("Bridge lock is malformed") from error
                if (
                    not isinstance(data, dict) or type(data.get("pid")) is not int
                    or data["pid"] <= 0 or not isinstance(data.get("worktree_id"), str)
                    or not data["worktree_id"]
                ):
                    raise ObservationUnavailable("Bridge lock has no conclusive owner identity")
            else:
                data = locks.read_lock(lock_path)
            live = data and (locks.lock_is_running(data) if strict else locks.lock_is_live(data))
            if live:
                wt = data.get("worktree_id")
                if wt:
                    out.add(str(wt))
    except OSError as error:
        if strict:
            from .push_timeout import ObservationUnavailable

            raise ObservationUnavailable("Bridge lock observation is unavailable") from error
        return out
    return out


def resolve_bridge_bound(
    worktree_id: str,
    *,
    table: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Reap targets for a worktree's **live bridge-owned** Copilot session(s).

    The Reclaim counterpart to :func:`live_bridge_worktrees`. A bare-resumed /
    bridge-owned session runs with ``cwd=home`` and is often not registered
    under the worktree, so :func:`resolve_bound_copilots` -- keyed on
    ``cwd -> worktree_id`` -- cannot see it. The ``bridge.lock`` (#4272) carries
    the bound ``worktree_id`` **and** the owner pid directly, so this reads it
    file-first and returns targets shaped like ``resolve_bound_copilots`` items
    (plus the ``bridge_lock`` path) for exactly the locks that are provably live
    and match ``worktree_id``. A crashed owner leaves a stale lock that
    :func:`locks.lock_is_live` rejects, so a dead session is never targeted.

    Best-effort: an enumeration hiccup yields an empty list, never an exception.
    """
    out: list[dict[str, Any]] = []
    if not worktree_id:
        return out
    table = build_process_table() if table is None else table
    try:
        state_dir = sessions._session_state_dir()
        if not state_dir.exists():
            return out
        for lock_path in state_dir.glob("*/bridge.lock"):
            data = locks.read_lock(lock_path)
            if not (data and locks.lock_is_live(data)):
                continue
            if str(data.get("worktree_id") or "") != worktree_id:
                continue
            pid = data.get("pid")
            if not isinstance(pid, int):
                continue
            out.append({
                "session_id": lock_path.parent.name,
                "pid": pid,
                "cwd": None,
                "worktree_id": worktree_id,
                "homing": homing_of(pid, table),
                "bridge_lock": str(lock_path),
            })
    except OSError:
        return out
    return out


def clear_bridge_locks(
    worktree_id: str,
    *,
    force_pids: set[int] | None = None,
    table: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Remove ``bridge.lock`` residue for a worktree after a Reclaim.

    The bridge-lock counterpart to :func:`clear_lock_residue`: a Copilot reaped
    out from under agent-bridge can't run the bridge's on-exit lock cleanup, so
    its ``bridge.lock`` would linger. This unlinks each ``<session>/bridge.lock``
    whose recorded ``worktree_id`` matches and whose owner is no longer a live
    Copilot (or was just force-killed by this reclaim). A still-live bridge
    owner's lock is **kept** -- never strip a lock out from under a running
    session. Best-effort; a per-file ``OSError`` is skipped. Returns the removed
    residue as ``[{session_id, pid, path}]``.
    """
    removed: list[dict[str, Any]] = []
    if not worktree_id:
        return removed
    force_pids = set(force_pids or [])
    state_dir = sessions._session_state_dir()
    if not state_dir.exists():
        return removed
    for lock_path in state_dir.glob("*/bridge.lock"):
        data = locks.read_lock(lock_path)
        if not data:
            continue
        if str(data.get("worktree_id") or "") != worktree_id:
            continue
        pid = data.get("pid")
        live = (
            isinstance(pid, int)
            and sessions._is_process_alive(pid)
            and sessions._is_copilot_process(pid)
        )
        if live and pid not in force_pids:
            continue
        try:
            lock_path.unlink()
            removed.append({
                "session_id": lock_path.parent.name,
                "pid": pid,
                "path": str(lock_path),
            })
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------------------
# Reaping -- precise, subtree-scoped termination
# ---------------------------------------------------------------------------

def reap_bound_copilots(
    targets: list[dict[str, Any]],
    *,
    table: dict[int, dict[str, Any]] | None = None,
    include_children: bool = True,
    exit_timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Terminate exactly the resolved target processes (and their child tree).

    Precise by construction: only the pids in ``targets`` -- and, when
    ``include_children`` is set, their transitive **Copilot** descendants (the
    per-session preload/extension children the CLI spawns) -- are killed. No
    sibling session, and no unrelated process that merely shares a working
    directory, is touched. Child creation tokens come from the original process
    snapshot that established ancestry. The identity-bound terminate primitive
    compares that expected token through its terminating handle/pidfd, so a
    process that exited and reused the pid after discovery is spared.

    Returns one result per input target::

        {session_id, pid, worktree_id, homing, killed, children_killed}
    """
    from . import procs

    table = build_process_table() if table is None else table
    out: list[dict[str, Any]] = []
    wait_options = {} if exit_timeout is None else {"exit_timeout": exit_timeout}
    for t in targets:
        pid = t["pid"]
        child_targets: list[tuple[int, str | None]] = []
        if include_children:
            for c in descendants_of(pid, table):
                # Only reap Copilot descendants -- never an unrelated child that
                # a shell in the pane happened to spawn.
                if sessions._is_copilot_process(c):
                    child_targets.append(
                        (c, table.get(c, {}).get("start_time"))
                    )
        # Kill children first so the parent's exit can't re-home them.
        children_killed = 0
        children_identity_mismatch: list[int] = []
        children_unconfirmed: list[int] = []
        for c, expected_child_start in child_targets:
            child_result = procs.terminate_pid_if_identity(
                c, expected_child_start, **wait_options,
            )
            if not child_result.get("identity_verified"):
                children_identity_mismatch.append(c)
                continue
            if exit_timeout is not None and not child_result.get("exit_confirmed"):
                children_unconfirmed.append(c)
            elif child_result.get("killed"):
                children_killed += 1
        expected_start = (
            t.get("expected_start_time")
            or t.get("start_time")
        )
        terminate_result = procs.terminate_pid_if_identity(
            pid, str(expected_start) if expected_start else None, **wait_options,
        )
        identity_verified = bool(terminate_result.get("identity_verified"))
        killed = bool(terminate_result.get("killed"))
        if exit_timeout is not None:
            killed = killed and bool(terminate_result.get("exit_confirmed"))
        out.append({
            "session_id": t.get("session_id"),
            "pid": pid,
            "worktree_id": t.get("worktree_id"),
            "homing": t.get("homing"),
            "killed": killed,
            "children_killed": children_killed,
            "identity_verified": identity_verified,
            "identity_method": terminate_result.get("method"),
            "children_identity_mismatch": children_identity_mismatch,
            **({"exit_confirmed": bool(terminate_result.get("exit_confirmed")),
                "children_unconfirmed": children_unconfirmed} if exit_timeout is not None else {}),
        })
    return out


def ensure_session_copilot_reaped(
    session_id: str,
    *,
    expected_pid: int | None = None,
    expected_start_time: str | None = None,
    grace: float = 2.0,
    settle: float = 3.0,
    poll_interval: float = 0.3,
) -> dict[str, Any]:
    """Ensure no live Copilot remains bound to *session_id*, reaping an orphan.

    Retiring a mux pane (:func:`sessions.mux_retire_pane`) kills the **pane**,
    which is not the same as killing the Copilot **process**: a swallowed Ctrl-C
    or a hard ``kill-pane`` can leave the Copilot running as an orphan, which the
    mux may later restore as a reappearing pane -- a lingering parallel session
    after a handoff cutover. After a cutover retires the predecessor pane, call
    this with the predecessor session id so "retired" means the process is truly
    gone.

    A graceful quit releases its ``inuse.<pid>.lock`` on its own, so give it a
    brief ``grace`` window to disappear before reaping. If a bound Copilot is
    still alive after that, reap it (and its Copilot children) **precisely** by
    its lock pid -- the successor session's Copilot is a different pid bound to a
    different session and is never touched. Then **block up to ``settle``** for
    the reaped process to actually disappear (termination is not instantaneous),
    so a caller that waits on this can trust ``survivors == 0`` means gone.

    Returns ``{checked, found, reaped, survivors, pids, waited_s}``.
    """
    import time

    started = time.monotonic()
    deadline = started + max(grace, 0.0)
    def _pid_status_without_lock() -> str:
        # Lock-independent verdict for expected_pid: alive/unknown/gone.
        if expected_pid is None or expected_start_time is None:
            return "gone"
        if not (sessions._is_process_alive(expected_pid)
                and sessions._is_copilot_process(expected_pid)):
            return "gone"
        current_start = locks.process_start_time(expected_pid)
        if current_start is None:
            return "unknown"  # can't disprove liveness -- never "gone"
        return "alive" if current_start == str(expected_start_time) else "gone"
    def _matching_bound() -> tuple[list[dict[str, Any]], bool]:
        current = resolve_bound_copilots(session_id=session_id)
        if expected_pid is None:
            return current, True
        exact = [item for item in current if item.get("pid") == expected_pid]
        if not exact:
            status = _pid_status_without_lock()
            if status == "alive":
                fallback = {"session_id": session_id, "pid": expected_pid,
                            "worktree_id": None, "homing": "unknown",
                            "expected_start_time": str(expected_start_time)}
                return [fallback], True
            # "unknown" -> identity_verified=False; "gone" -> the old no-op.
            return [], status != "unknown" and not current
        if expected_start_time is None:
            return [], False
        if locks.process_start_time(expected_pid) != str(expected_start_time):
            return [], False
        return [
            {**item, "expected_start_time": str(expected_start_time)}
            for item in exact
        ], True

    bound, identity_verified = _matching_bound()
    if not identity_verified:
        return {
            "checked": True, "identity_verified": False,
            "found": len(resolve_bound_copilots(session_id=session_id)),
            "reaped": 0, "survivors": 0, "pids": [],
            "waited_s": round(time.monotonic() - started, 2),
        }
    while bound and time.monotonic() < deadline:
        time.sleep(poll_interval)
        bound, identity_verified = _matching_bound()
        if not identity_verified:
            return {
                "checked": True, "identity_verified": False,
                "found": 0, "reaped": 0, "survivors": 0, "pids": [],
                "waited_s": round(time.monotonic() - started, 2),
            }
    if not bound:
        return {
            "checked": True, "identity_verified": True,
            "found": 0, "reaped": 0, "survivors": 0,
            "pids": [], "waited_s": round(time.monotonic() - started, 2),
        }
    pids = [b["pid"] for b in bound]
    reaped = reap_bound_copilots(bound)
    # Block for the reaped process(es) to actually exit before reporting -- a
    # terminate is not instantaneous, so a single immediate snapshot could
    # falsely report a survivor (or a just-alive orphan the caller is waiting
    # out). Poll until gone or the settle budget elapses.
    settle_deadline = time.monotonic() + max(settle, 0.0)
    survivors, identity_verified = _matching_bound()
    while survivors and time.monotonic() < settle_deadline:
        time.sleep(poll_interval)
        survivors, identity_verified = _matching_bound()
    return {
        "checked": True,
        "identity_verified": (
            identity_verified
            and all(item.get("identity_verified", False) for item in reaped)
        ),
        "found": len(bound),
        "reaped": sum(1 for r in reaped if r.get("killed")),
        "survivors": len(survivors),
        "pids": pids,
        "waited_s": round(time.monotonic() - started, 2),
    }


def _mux_reachability(worktree_ids: Iterable[str | None]) -> dict[str, bool | None]:
    """Map each worktree id -> whether its ``wt-<id>`` mux session is reachable
    by the mux control socket (``has-session``/``list-sessions``) -- i.e. a live
    session **Stop** (``kill-session``) can act on.

    Resolved in a **single batched** :func:`sessions.mux_status_many` call (which
    folds every session into one ``list-sessions``), so an ``--all`` / multi-
    worktree scan pays O(1) mux queries, not O(N). A **detached** psmux server
    (Windows: no attached client) is alive but invisible to every control-socket
    verb, so it reads ``False`` only after a confirmed negative observation.
    Errors and missing results remain ``None`` and never authorize reclaim.
    """
    ids = sorted({w for w in worktree_ids if w})
    if not ids:
        return {}
    try:
        status = sessions.mux_status_many(ids)
    except Exception:
        return {w: None for w in ids}
    return {w: status[w].exists if status.get(w) is not None else None for w in ids}


def filter_stop_unreachable(
    found: list[dict[str, Any]], *, table: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The ``bare_only`` reclaim filter, made **reachability-aware**.

    ``bare_only`` means "every bound Copilot that **Stop cannot reach**". A
    ``mux``-homed Copilot is normally left to the graceful ``restart``/Stop path
    -- but *only when its ``wt-<id>`` mux session is actually reachable* by the
    multiplexer control socket. On Windows a **detached** psmux server
    (``psmux server -s wt-<id>`` with no attached client) keeps its Copilot
    alive yet is invisible to ``has-session``/``list-sessions``/``kill-session``/
    ``attach-session``, so Stop *and every other control-socket verb* miss it.
    Such a mux-homed Copilot must stay reclaimable, else the Picker offers
    Reclaim (``mux_live=False``, since the socket can't see the session) yet
    reaps nothing -- stranding the worktree ACTIVE with no lifecycle verb
    (dotfiles #1447).

    Keeps a target when its homing is ``bare``/``unknown`` (never mux-homed),
    OR its ``wt-<id>`` mux is unreachable. Drops only a target homed in a live,
    Stop-able mux -- the Repair-beside-a-healthy-mux case, where preserving the
    mux (and reaping just the stray bare orphan) is the point. A mux-homed
    target with no resolvable worktree id keeps the prior behavior (dropped:
    left to Stop), since reachability can't be checked.
    """
    reach = _mux_reachability(
        f.get("worktree_id") for f in found if f.get("homing") == "mux")
    kept: list[dict[str, Any]] = []
    for f in found:
        if f.get("homing") != "mux":
            kept.append(f)
            continue
        wt = f.get("worktree_id")
        if not wt or reach.get(wt) is not False:
            continue  # healthy, Stop-able mux (or unverifiable) -> preserve
        kept.append(f)  # detached / control-socket-unreachable mux -> reclaimable
    return kept


def teardown_detached_mux(
    targets: list[dict[str, Any]], *, table: dict[int, dict[str, Any]] | None = None,
) -> list[int]:
    """Tear down the **detached** mux server(s) hosting reaped mux-homed targets.

    :func:`reap_bound_copilots` is precise -- it kills the bound Copilot (and its
    Copilot child tree) but never the mux server **ancestor** that hosts the
    pane. For a *reachable* session that server is the operator's live mux
    (Stop's job); for a **detached/unreachable** psmux server (invisible to the
    control socket) nothing else will ever reap it -- ``reap-sessions`` GCs only
    finalized/done worktrees -- so a reclaimed still-ACTIVE worktree would leak
    the server plus its pane shell. This kills those orphaned servers *by pid*
    (best-effort) so a reclaimed detached-mux worktree ends with **zero**
    residue.

    Only servers whose ``wt-<id>`` session is UNREACHABLE are touched (a live,
    Stop-able mux is left alone), and a **nested** mux server the orphan may have
    pre-spawned (e.g. a ``__warm__`` pool server) is skipped along with its
    **entire subtree** -- server and panes both belong to the shared pool, not
    this session. Never tears down the subtree containing this process. Returns
    the killed server pids.
    """
    from . import procs

    table = build_process_table() if table is None else table
    me = os.getpid()
    reach = _mux_reachability(
        t.get("worktree_id") for t in targets if t.get("homing") == "mux")
    killed: list[int] = []
    done: set[int] = set()
    for t in targets:
        if t.get("homing") != "mux":
            continue
        wt = t.get("worktree_id")
        if not wt or reach.get(wt) is not False:
            continue
        for server in mux_ancestors_of(t["pid"], table):
            if server in done:
                continue
            done.add(server)
            subtree = descendants_of(server, table)
            if me == server or me in subtree:
                continue  # never reap our own tree
            # Shield any NESTED mux server (a __warm__ pool server the detached
            # server pre-spawned) AND everything under it -- server + panes are
            # the shared pool's, not this orphan session's.
            protected: set[int] = set()
            for c in subtree:
                if any(mx in table.get(c, {}).get("name", "") for mx in _MUX_NAMES):
                    protected |= {c} | descendants_of(c, table)
            for c in subtree:
                if c not in protected:
                    procs.terminate_pid(c)
            if procs.terminate_pid(server):
                killed.append(server)
    return killed


def clear_lock_residue(
    *,
    worktree_id: str | None = None,
    worktree_path: str | None = None,
    force_pids: set[int] | None = None,
    table: dict[int, dict[str, Any]] | None = None,
    session_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Remove ``inuse.<pid>.lock`` residue for a worktree's session dirs.

    The lock-file counterpart to :func:`reap_bound_copilots`: a *killed* Copilot
    can't run its own on-exit lock cleanup, and a crashed session leaves a
    **stale** lock whose pid is long dead -- either way the ``inuse.<pid>.lock``
    lingers and keeps the worktree looking bound. This sweeps the session-state
    dirs attributable to the worktree and unlinks every lock file that is NOT
    held by a live Copilot, so Reclaim/Repair leave the worktree with **zero**
    residue ("to the point where the pid lock file is removed").

    Removal rule per lock file:

    * pid in ``force_pids`` (a pid this reclaim just terminated -- it may not be
      reaped by the OS yet, so trust the kill) -> remove.
    * pid is NOT a live Copilot process (stale/dead) -> remove.
    * pid IS a live Copilot (a preserved muxed sibling on the same worktree) ->
      **kept** -- never strip a lock out from under a running session.

    Attribution matches :func:`resolve_bound_copilots`: a session dir belongs to
    the worktree when its recorded cwd resolves to ``worktree_id`` (or is at/under
    ``worktree_path``), with a tracking-by-session fallback. Best-effort; a
    per-file ``OSError`` is skipped, never raised. Returns the removed residue as
    ``[{session_id, pid, path}]``.
    """
    force_pids = set(force_pids or [])
    state_dir = sessions._session_state_dir()
    removed: list[dict[str, Any]] = []
    if not state_dir.exists():
        return removed
    if session_ids is None:
        entries = sorted(state_dir.iterdir())
    else:
        from .session_projection import _valid_session_id

        if any(not _valid_session_id(sid) for sid in session_ids):
            raise ValueError("Invalid registered session identity")
        entries = [state_dir / sid for sid in sorted(set(session_ids))]
    for entry in entries:
        if not entry.is_dir():
            continue
        # Cheap gate: skip a dir with no lock file at all before paying for the
        # cwd read + worktree resolution.
        if not any(entry.glob("inuse.*.lock")):
            continue
        cwd = _session_cwd(entry)
        wt = (
            worktree_id if session_ids is not None
            else _resolve_worktree_id_for_cwd(cwd) if cwd else None
        )
        if wt is None:
            try:
                wt = tracking.find_worktree_id_by_session(entry.name)
            except Exception:
                wt = None
        matches = False
        if worktree_id is not None and wt == worktree_id:
            matches = True
        if worktree_path is not None and _cwd_under(cwd, worktree_path):
            matches = True
        if not matches:
            continue
        for lock_file in entry.glob("inuse.*.lock"):
            parts = lock_file.stem.split(".")
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            live = (
                sessions._is_process_alive(pid)
                and sessions._is_copilot_process(pid)
            )
            if live and pid not in force_pids:
                continue
            try:
                lock_file.unlink()
                removed.append({
                    "session_id": entry.name,
                    "pid": pid,
                    "path": str(lock_file),
                })
            except OSError:
                pass
    return removed
