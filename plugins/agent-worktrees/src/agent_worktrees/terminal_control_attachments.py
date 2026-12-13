"""Terminal-agnostic live attachment lease ledger for ``terminal-control-v1``.

Records active local/remote session attachments (registered by lightweight native
shell/PowerShell wrappers and released on exit, with dead-PID reaping as a crash
backstop) so ``status-monitor`` remains the single source of truth for which
terminal pane/tab is attached to which worktree—independent of terminal chrome
or transient ConPTY/SSH process titles.
"""

from __future__ import annotations

import ctypes
import inspect
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .terminal_control_drivers import KonsoleBackend, backend_supported_ops
from .terminal_control_wezterm import (
    TerminalBackend, TerminalControlError, TerminalPane, WezTermCliBackend,
    infer_worktree_id,
)

_KONSOLE_SESSION_PATH_RE = re.compile(r"^/Sessions/(\d+)$")
_MAX_ATTACHMENTS = 512
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def is_pid_alive(pid: int) -> bool:
    """Return ``True`` when OS process *pid* is alive, ``False`` when confirmed gone."""
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) means the process exists under another privilege level.
            return err == 5
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return int(code.value) == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class TerminalAttachment:
    """One live attachment lease binding a wrapper process & terminal anchor to a worktree."""

    attachment_id: str
    origin_env_id: str
    worktree_id: str
    machine: str
    env: str
    tab_title: str
    wrapper_pid: int
    anchor_driver: str = ""
    anchor_incarnation: str = ""
    anchor_pane_id: int | None = None
    anchor_tab_id: int | None = None
    anchor_session: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachment_id": self.attachment_id, "origin_env_id": self.origin_env_id,
            "worktree_id": self.worktree_id, "machine": self.machine, "env": self.env,
            "tab_title": self.tab_title, "wrapper_pid": self.wrapper_pid,
            "anchor_driver": self.anchor_driver, "anchor_incarnation": self.anchor_incarnation,
            "anchor_pane_id": self.anchor_pane_id, "anchor_tab_id": self.anchor_tab_id,
            "anchor_session": self.anchor_session, "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def capture_terminal_anchor(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Capture opaque host-terminal anchor handles from the calling shell environment."""
    env_map = os.environ if env is None else env
    raw_wez_pane = env_map.get("WEZTERM_PANE", "").strip()
    if raw_wez_pane.isdigit():
        sock_raw = env_map.get("WEZTERM_UNIX_SOCKET", "").strip()
        inc = (WezTermCliBackend._socket_key(Path(sock_raw)) or "") if sock_raw else ""
        return {"anchor_driver": "wezterm", "anchor_incarnation": inc, "anchor_pane_id": int(raw_wez_pane), "anchor_session": ""}
    raw_konsole_session = env_map.get("KONSOLE_DBUS_SESSION", "").strip()
    konsole_match = _KONSOLE_SESSION_PATH_RE.match(raw_konsole_session)
    if konsole_match:
        return {
            "anchor_driver": "konsole", "anchor_incarnation": KonsoleBackend().incarnation() or "",
            "anchor_pane_id": int(konsole_match.group(1)), "anchor_session": raw_konsole_session,
        }
    wt_session = env_map.get("WT_SESSION", "").strip()
    if wt_session:
        return {"anchor_driver": "wt", "anchor_incarnation": "", "anchor_pane_id": None, "anchor_session": wt_session[:128]}
    if env_map.get("TERM_PROGRAM", "").strip().casefold() == "tabby" or env_map.get("TABBY_CONFIG_DIRECTORY", "").strip():
        return {"anchor_driver": "tabby", "anchor_incarnation": "", "anchor_pane_id": None, "anchor_session": ""}
    return {"anchor_driver": "", "anchor_incarnation": "", "anchor_pane_id": None, "anchor_session": ""}


def new_attachment_id() -> str:
    return f"att-{secrets.token_hex(8)}"


_SELECT_COLS = (
    "attachment_id, origin_env_id, worktree_id, machine, env, tab_title, "
    "wrapper_pid, anchor_driver, anchor_incarnation, anchor_pane_id, anchor_tab_id, "
    "anchor_session, created_at, updated_at"
)


def _row_to_attachment(row: tuple[Any, ...]) -> TerminalAttachment:
    return TerminalAttachment(
        attachment_id=str(row[0]),
        origin_env_id=str(row[1]),
        worktree_id=str(row[2]),
        machine=str(row[3]),
        env=str(row[4]),
        tab_title=str(row[5]),
        wrapper_pid=int(row[6]),
        anchor_driver=str(row[7]),
        anchor_incarnation=str(row[8]),
        anchor_pane_id=int(row[9]) if row[9] is not None else None,
        anchor_tab_id=int(row[10]) if row[10] is not None else None,
        anchor_session=str(row[11]),
        created_at=float(row[12]),
        updated_at=float(row[13]),
    )


class _AnchorLock:
    """Weak-referenceable lock wrapper for per-tab/per-pane presentation serialization."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_TitleLockKey = tuple[str, str, str, int]


def _title_scope_key(att: TerminalAttachment) -> _TitleLockKey | None:
    if not (att.anchor_driver and att.anchor_incarnation):
        return None
    if att.anchor_tab_id is not None:
        return ("tab", att.anchor_driver, att.anchor_incarnation, att.anchor_tab_id)
    if att.anchor_pane_id is not None:
        return ("pane", att.anchor_driver, att.anchor_incarnation, att.anchor_pane_id)
    return None


def _same_owner_and_anchor(a: TerminalAttachment, b: TerminalAttachment) -> bool:
    return (
        a.wrapper_pid == b.wrapper_pid
        and a.anchor_driver == b.anchor_driver
        and a.anchor_incarnation == b.anchor_incarnation
        and a.anchor_pane_id == b.anchor_pane_id
        and a.anchor_session == b.anchor_session
    )


class TerminalAttachmentStore:
    """SQLite-backed (or in-memory) lease store for live terminal attachments."""

    def __init__(
        self,
        path: Path | None,
        *,
        pid_alive: Callable[[int], bool] = is_pid_alive,
    ) -> None:
        self.path = path
        self._pid_alive = pid_alive
        self._lock = threading.Lock()
        self._memory: dict[str, TerminalAttachment] = {}
        self._schema_ready = False
        self._anchor_locks_guard = threading.Lock()
        self._anchor_locks: weakref.WeakValueDictionary[_TitleLockKey, _AnchorLock] = (
            weakref.WeakValueDictionary()
        )

    def get_anchor_lock(self, key: _TitleLockKey) -> _AnchorLock:
        with self._anchor_locks_guard:
            holder = self._anchor_locks.get(key)
            if holder is None:
                holder = _AnchorLock()
                self._anchor_locks[key] = holder
            return holder

    @contextmanager
    def acquire_title_lock(
        self,
        key: _TitleLockKey,
        *,
        deadline: float | None = None,
    ) -> Iterator[bool]:
        """Acquire the per-tab/per-pane title lock within *deadline*, pinning its holder alive."""
        holder = self.get_anchor_lock(key)
        with _acquire_lock(holder.lock, deadline) as acquired:
            yield acquired

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS terminal_attachments ("
            "attachment_id TEXT PRIMARY KEY, "
            "origin_env_id TEXT NOT NULL, "
            "worktree_id TEXT NOT NULL, "
            "machine TEXT NOT NULL, "
            "env TEXT NOT NULL, "
            "tab_title TEXT NOT NULL, "
            "wrapper_pid INTEGER NOT NULL, "
            "anchor_driver TEXT NOT NULL, "
            "anchor_incarnation TEXT NOT NULL, "
            "anchor_pane_id INTEGER, "
            "anchor_tab_id INTEGER, "
            "anchor_session TEXT NOT NULL, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL)"
        )
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(terminal_attachments)").fetchall()}
        if "anchor_tab_id" not in cols:
            conn.execute("ALTER TABLE terminal_attachments ADD COLUMN anchor_tab_id INTEGER")
        self._schema_ready = True

    def _connect(self, *, timeout_s: float | None = None, write: bool = True) -> sqlite3.Connection:
        assert self.path is not None
        wait_s = 3.0 if timeout_s is None else max(0.05, min(3.0, float(timeout_s)))
        if write or not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=wait_s, isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout = {int(wait_s * 1000)}")
        if write or not self._schema_ready:
            self._ensure_schema(conn)
        return conn

    @contextmanager
    def _open_conn(
        self,
        *,
        deadline: float | None = None,
        write: bool = True,
    ) -> Iterator[sqlite3.Connection]:
        timeout_s: float | None = None
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.02:
                raise TerminalControlError(
                    "terminal attachment store deadline exhausted",
                    code="timeout",
                )
            timeout_s = rem
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect(timeout_s=timeout_s, write=write)
            yield conn
        except TerminalControlError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise TerminalControlError(
                f"terminal attachment store unavailable: {exc}",
                code="unavailable",
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _is_live(self, att: TerminalAttachment) -> bool:
        return att.wrapper_pid > 0 and self._pid_alive(att.wrapper_pid)

    def _prune_dead_memory_locked(self) -> list[TerminalAttachment]:
        dead_ids = [
            att_id for att_id, att in self._memory.items()
            if not self._is_live(att)
        ]
        reaped: list[TerminalAttachment] = []
        for att_id in dead_ids:
            removed = self._memory.pop(att_id, None)
            if removed is not None:
                reaped.append(removed)
        return reaped

    def live_for_title_scope(
        self,
        driver: str,
        incarnation: str,
        *,
        pane_id: int | None,
        tab_id: int | None,
        deadline: float | None = None,
    ) -> list[TerminalAttachment]:
        """Return live attachments sharing a tab (or pane) title scope, newest first."""
        if self.path is None:
            with self._lock:
                matches = [
                    v for v in self._memory.values()
                    if v.anchor_driver == driver
                    and v.anchor_incarnation == incarnation
                    and (
                        (tab_id is not None and v.anchor_tab_id == tab_id)
                        or (pane_id is not None and v.anchor_pane_id == pane_id)
                    )
                    and self._is_live(v)
                ]
                return sorted(matches, key=lambda v: (v.updated_at, v.attachment_id), reverse=True)
        if not self.path.exists():
            return []
        with self._open_conn(deadline=deadline, write=False) as conn:
            conds: list[str] = []
            params: list[Any] = [driver, incarnation]
            if tab_id is not None:
                conds.append("anchor_tab_id = ?")
                params.append(tab_id)
            if pane_id is not None:
                conds.append("anchor_pane_id = ?")
                params.append(pane_id)
            if not conds:
                return []
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} FROM terminal_attachments "
                f"WHERE anchor_driver = ? AND anchor_incarnation = ? AND ({' OR '.join(conds)}) "
                "ORDER BY updated_at DESC, attachment_id DESC",
                tuple(params),
            ).fetchall()
            atts = [_row_to_attachment(r) for r in rows]
            return [a for a in atts if self._is_live(a)]

    def register(
        self,
        attachment: TerminalAttachment,
        *,
        now_wall: float | None = None,
        deadline: float | None = None,
    ) -> TerminalAttachment:
        now = time.time() if now_wall is None else now_wall
        rec = replace(
            attachment,
            created_at=attachment.created_at or now,
            updated_at=now,
        )
        if self.path is None:
            with self._lock:
                existing = self._memory.get(rec.attachment_id)
                if (
                    existing is not None
                    and existing.wrapper_pid > 0
                    and not _same_owner_and_anchor(existing, rec)
                ):
                    raise TerminalControlError(
                        f"attachment_id {rec.attachment_id!r} is already bound to a different owner or terminal anchor",
                        code="invalid-request",
                    )
                self._prune_dead_memory_locked()
                # Replace any older attachment bound to the exact same terminal pane anchor.
                if rec.anchor_driver and rec.anchor_incarnation and rec.anchor_pane_id is not None:
                    stale_ids = [
                        k for k, v in self._memory.items()
                        if v.anchor_driver == rec.anchor_driver
                        and v.anchor_incarnation == rec.anchor_incarnation
                        and v.anchor_pane_id == rec.anchor_pane_id
                    ]
                    for k in stale_ids:
                        self._memory.pop(k, None)
                self._memory[rec.attachment_id] = rec
                if len(self._memory) > _MAX_ATTACHMENTS:
                    oldest = sorted(self._memory.values(), key=lambda x: x.updated_at)[: len(self._memory) - _MAX_ATTACHMENTS]
                    for item in oldest:
                        self._memory.pop(item.attachment_id, None)
            return rec

        with self._open_conn(deadline=deadline, write=True) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                existing_row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM terminal_attachments WHERE attachment_id = ?",
                    (rec.attachment_id,),
                ).fetchone()
                if existing_row is not None:
                    existing_att = _row_to_attachment(existing_row)
                    if existing_att.wrapper_pid > 0 and not _same_owner_and_anchor(existing_att, rec):
                        raise TerminalControlError(
                            f"attachment_id {rec.attachment_id!r} is already bound to a different owner or terminal anchor",
                            code="invalid-request",
                        )
                if rec.anchor_driver and rec.anchor_incarnation and rec.anchor_pane_id is not None:
                    conn.execute(
                        "DELETE FROM terminal_attachments "
                        "WHERE anchor_driver = ? AND anchor_incarnation = ? AND anchor_pane_id = ?",
                        (rec.anchor_driver, rec.anchor_incarnation, rec.anchor_pane_id),
                    )
                conn.execute(
                    f"INSERT OR REPLACE INTO terminal_attachments({_SELECT_COLS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rec.attachment_id, rec.origin_env_id, rec.worktree_id, rec.machine,
                        rec.env, rec.tab_title, rec.wrapper_pid, rec.anchor_driver,
                        rec.anchor_incarnation, rec.anchor_pane_id, rec.anchor_tab_id,
                        rec.anchor_session, rec.created_at, rec.updated_at,
                    ),
                )
                conn.execute(
                    "DELETE FROM terminal_attachments WHERE attachment_id IN ("
                    "SELECT attachment_id FROM terminal_attachments ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                    (_MAX_ATTACHMENTS,),
                )
        return rec

    def mark_released(
        self,
        attachment_id: str,
        *,
        deadline: float | None = None,
    ) -> TerminalAttachment | None:
        """Transition a live attachment to non-live pending-cleanup (``wrapper_pid=0``)."""
        if self.path is None:
            with self._lock:
                cur = self._memory.get(attachment_id)
                if cur is None or cur.wrapper_pid <= 0:
                    return None
                self._memory[attachment_id] = replace(cur, wrapper_pid=0)
                return cur
        if not self.path.exists():
            return None
        with self._open_conn(deadline=deadline, write=True) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM terminal_attachments "
                    "WHERE attachment_id = ? AND wrapper_pid > 0",
                    (attachment_id,),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "UPDATE terminal_attachments SET wrapper_pid = 0 WHERE attachment_id = ?",
                    (attachment_id,),
                )
                return _row_to_attachment(row)

    def release(self, attachment_id: str, *, deadline: float | None = None) -> TerminalAttachment | None:
        if self.path is None:
            with self._lock:
                return self._memory.pop(attachment_id, None)
        if not self.path.exists():
            return None
        with self._open_conn(deadline=deadline, write=True) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM terminal_attachments WHERE attachment_id = ?",
                    (attachment_id,),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "DELETE FROM terminal_attachments WHERE attachment_id = ?",
                    (attachment_id,),
                )
                return _row_to_attachment(row)

    def delete_dead(
        self,
        dead_rows: Sequence[TerminalAttachment],
        *,
        deadline: float | None = None,
    ) -> None:
        """Delete confirmed-dead attachment rows after their presentation cleanup completes."""
        if not dead_rows:
            return
        if self.path is None:
            with self._lock:
                for item in dead_rows:
                    cur = self._memory.get(item.attachment_id)
                    if cur is not None and cur.wrapper_pid == item.wrapper_pid:
                        self._memory.pop(item.attachment_id, None)
            return
        if not self.path.exists():
            return
        with self._open_conn(deadline=deadline, write=True) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    "DELETE FROM terminal_attachments WHERE attachment_id = ? AND wrapper_pid = ?",
                    [(item.attachment_id, item.wrapper_pid) for item in dead_rows],
                )

    def list_live(
        self,
        *,
        deadline: float | None = None,
        delete_dead: bool = True,
    ) -> tuple[list[TerminalAttachment], list[TerminalAttachment]]:
        """Return ``(live_attachments, dead_attachments)`` without writing unless deleting dead rows."""
        if self.path is None:
            with self._lock:
                if delete_dead:
                    reaped = self._prune_dead_memory_locked()
                    live = sorted(self._memory.values(), key=lambda a: (a.created_at, a.attachment_id))
                    return live, reaped
                all_mem = sorted(self._memory.values(), key=lambda a: (a.created_at, a.attachment_id))
                live = [a for a in all_mem if self._is_live(a)]
                dead = [a for a in all_mem if not self._is_live(a)]
                return live, dead
        if not self.path.exists():
            return [], []
        with self._open_conn(deadline=deadline, write=False) as conn:
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} FROM terminal_attachments ORDER BY created_at ASC, attachment_id ASC"
            ).fetchall()
        all_atts = [_row_to_attachment(r) for r in rows]
        live_rows: list[TerminalAttachment] = []
        reaped_rows: list[TerminalAttachment] = []
        for item in all_atts:
            if self._is_live(item):
                live_rows.append(item)
            else:
                reaped_rows.append(item)
        if delete_dead and reaped_rows:
            self.delete_dead(reaped_rows, deadline=deadline)
        return live_rows, reaped_rows


def _reap_dead_attachments(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    dead_atts: Sequence[TerminalAttachment],
    *,
    deadline: float | None = None,
) -> list[TerminalAttachment]:
    """Clear dead/released leases' titles within *deadline*, deleting each row only once done."""
    cleaned: list[TerminalAttachment] = []
    for dead in dead_atts:
        if deadline is not None and deadline - time.monotonic() < 0.1:
            break
        done, _ = _clear_attachment_title_checked(store, backend, dead, deadline=deadline)
        if done:
            cleaned.append(dead)
    if cleaned:
        try:
            store.delete_dead(cleaned, deadline=deadline)
        except TerminalControlError:
            pass
    return cleaned


def reap_and_clear_attachments(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    *,
    deadline: float | None = None,
) -> list[TerminalAttachment]:
    """Reap dead attachments and clear their titles within *deadline*; retain unhandled rows for retry."""
    try:
        live_atts, dead_atts = store.list_live(deadline=deadline, delete_dead=False)
    except TerminalControlError:
        return []
    if dead_atts:
        _reap_dead_attachments(store, backend, dead_atts, deadline=deadline)
    return live_atts


def list_panes_snapshot(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    *,
    timeout_s: float | None = None,
) -> tuple[list[TerminalPane], str | None]:
    """Reap dead leases, list backend panes within one monotonic budget, and enrich."""
    deadline = (time.monotonic() + timeout_s) if timeout_s is not None else None
    live_atts = reap_and_clear_attachments(store, backend, deadline=deadline)
    list_timeout = timeout_s
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem < 0.05:
            raise TerminalControlError("operation budget exhausted before listing terminal panes", code="timeout")
        list_timeout = rem
    with_inc = getattr(backend, "list_panes_with_incarnation", None)
    panes, serving_inc = (
        with_inc(timeout_s=list_timeout) if callable(with_inc)
        else (backend.list_panes(timeout_s=list_timeout), backend.incarnation())
    )
    return enrich_panes_with_attachments(
        panes, live_atts, backend_name=backend.name, serving_incarnation=serving_inc,
    ), serving_inc


def enrich_panes_with_attachments(
    panes: Sequence[TerminalPane],
    attachments: Sequence[TerminalAttachment],
    *,
    backend_name: str,
    serving_incarnation: str | None,
) -> list[TerminalPane]:
    """Attach authoritative ``status-monitor`` worktree metadata onto live driver panes.

    Matches strictly by ``(backend_name, serving_incarnation, pane_id)`` so panes from
    different mux instances or drivers can never collide.
    """
    if not panes or not attachments or not serving_incarnation:
        return list(panes)
    by_pane: dict[int, TerminalAttachment] = {}
    for att in attachments:
        if (
            att.anchor_driver == backend_name
            and att.anchor_incarnation == serving_incarnation
            and att.anchor_pane_id is not None
        ):
            by_pane[att.anchor_pane_id] = att
    if not by_pane:
        return list(panes)

    tab_owned_wt: dict[int, set[str]] = {}
    for pane in panes:
        matched = by_pane.get(pane.pane_id)
        if matched is not None and pane.tab_id is not None:
            tab_owned_wt.setdefault(pane.tab_id, set()).add(matched.worktree_id)

    enriched: list[TerminalPane] = []
    for pane in panes:
        matched = by_pane.get(pane.pane_id)
        if matched is None:
            owned_on_tab = tab_owned_wt.get(pane.tab_id) if pane.tab_id is not None else None
            if owned_on_tab and pane.worktree_from_tab_title and pane.worktree_id in owned_on_tab:
                # Suppress only identity inferred from a shared tab title owned by a sibling lease.
                pane = replace(
                    pane,
                    worktree_id=infer_worktree_id(cwd=pane.cwd, title=pane.title),
                    machine=None if pane.machine_from_tab_title else pane.machine,
                )
            enriched.append(pane)
            continue
        if matched.machine:
            env_short = {"windows": "win", "linux": "lin", "wsl": "WSL"}.get(matched.env.lower(), matched.env)
            machine_label: str | None = f"{matched.machine}/{env_short}" if env_short else matched.machine
        else:
            machine_label = pane.machine
        enriched.append(
            replace(
                pane,
                worktree_id=matched.worktree_id,
                machine=machine_label,
                origin_env_id=matched.origin_env_id or pane.origin_env_id,
                tab_title=pane.tab_title or matched.tab_title,
            )
        )
    return enriched


_ATTACH_REGISTER_FIELDS = frozenset({
    "contract_version", "op", "attachment_id", "origin_env_id", "worktree_id",
    "machine", "env", "tab_title", "wrapper_pid",
    "anchor_driver", "anchor_incarnation", "anchor_pane_id", "anchor_tab_id", "anchor_session",
})
_ATTACH_RELEASE_FIELDS = frozenset({"contract_version", "op", "attachment_id"})
_ATTACH_LIST_FIELDS = frozenset({"contract_version", "op", "worktree_id", "origin_env_id"})


def _opt_str(value: Any, name: str, *, max_len: int = 256) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value or "\n" in value or "\r" in value:
        raise TerminalControlError(f"invalid {name}: expected single-line string")
    text = value.strip()
    if len(text) > max_len:
        raise TerminalControlError(f"invalid {name}: exceeds {max_len} characters")
    return text


@contextmanager
def _acquire_lock(lock: threading.Lock, deadline: float | None) -> Iterator[bool]:
    """Acquire *lock* within *deadline* without overrunning short-budget requests."""
    if deadline is None:
        lock.acquire()
        acquired = True
    else:
        rem = deadline - time.monotonic()
        acquired = rem >= 0.05 and lock.acquire(timeout=rem)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


_TitleSyncOutcome = Literal["applied", "obsolete", "transient"]
_OBSOLETE_TITLE_ERRORS = frozenset({"stale-target", "not-found", "unsupported-op"})


def _maybe_sync_attachment_title(
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    title: str,
    deadline: float | None = None,
) -> _TitleSyncOutcome:
    """Attempt a presentation update; distinguish applied, permanently obsolete, and transient errors."""
    if (
        "set_title" not in backend_supported_ops(backend)
        or not att.anchor_driver
        or att.anchor_driver != backend.name
        or att.anchor_pane_id is None
        or not att.anchor_incarnation
    ):
        return "obsolete"
    rem: float | None = None
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem < 0.05:
            return "transient"
    try:
        fn = backend.set_tab_title
        kwargs: dict[str, Any] = {"expected_incarnation": att.anchor_incarnation}
        if rem is not None and "timeout_s" in inspect.signature(fn).parameters:
            kwargs["timeout_s"] = rem
        fn(att.anchor_pane_id, title, **kwargs)
        return "applied"
    except TerminalControlError as exc:
        return "obsolete" if exc.code in _OBSOLETE_TITLE_ERRORS else "transient"


def _resolve_anchor_tab_id(
    backend: TerminalBackend,
    *,
    driver: str,
    incarnation: str,
    pane_id: int | None,
) -> int | None:
    if (
        pane_id is None
        or not driver
        or not incarnation
        or driver != backend.name
    ):
        return None
    # Konsole sessions are 1:1 with tabs (tab_id == pane_id); skip expensive full session listing.
    if driver == "konsole":
        return pane_id
    if "list" not in backend_supported_ops(backend):
        return None
    try:
        if backend.incarnation() != incarnation:
            return None
        for pane in backend.list_panes():
            if pane.pane_id == pane_id:
                return pane.tab_id
    except TerminalControlError:
        return None
    return None


def apply_attachment_title(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> bool:
    """Apply the latest stored tab title under its tab-scoped lock if *att* still owns the title."""
    key = _title_scope_key(att)
    if key is None or not att.tab_title:
        return False
    with store.acquire_title_lock(key, deadline=deadline) as acquired:
        if not acquired:
            return False
        try:
            live = store.live_for_title_scope(
                att.anchor_driver,
                att.anchor_incarnation,
                pane_id=att.anchor_pane_id,
                tab_id=att.anchor_tab_id,
                deadline=deadline,
            )
        except TerminalControlError:
            return False
        titled = [item for item in live if item.tab_title]
        if not titled or titled[0].attachment_id != att.attachment_id:
            return False
        current = titled[0]
        return _maybe_sync_attachment_title(backend, current, title=current.tab_title, deadline=deadline) == "applied"


def _clear_attachment_title_checked(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> tuple[bool, bool]:
    """Return ``(done, title_cleared)``; ``done=False`` retains pending cleanup for retry."""
    key = _title_scope_key(att)
    if key is None or "set_title" not in backend_supported_ops(backend) or att.anchor_driver != backend.name:
        return True, False
    with store.acquire_title_lock(key, deadline=deadline) as acquired:
        if not acquired:
            return False, False
        try:
            survivors = store.live_for_title_scope(
                att.anchor_driver,
                att.anchor_incarnation,
                pane_id=att.anchor_pane_id,
                tab_id=att.anchor_tab_id,
                deadline=deadline,
            )
        except TerminalControlError:
            return False, False
        if deadline is not None and deadline - time.monotonic() < 0.05:
            return False, False
        if survivors:
            keeper = next((item for item in survivors if item.tab_title), None)
            if keeper is not None and att.tab_title:
                outcome = _maybe_sync_attachment_title(
                    backend, keeper, title=keeper.tab_title, deadline=deadline,
                )
                return (outcome != "transient"), False
            return True, False
        outcome = _maybe_sync_attachment_title(backend, att, title="", deadline=deadline)
        return (outcome != "transient"), (outcome == "applied")


def clear_attachment_title(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> bool:
    """Clear tab title under tab lock when empty, or restore a surviving split-pane attachment's title."""
    _, title_cleared = _clear_attachment_title_checked(store, backend, att, deadline=deadline)
    return title_cleared


def dispatch_attach_op(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    payload: Mapping[str, Any],
    *,
    contract_version: int,
) -> dict[str, Any]:
    """Handle ``attach_register``, ``attach_release``, and ``attach_list`` operations."""
    op = str(payload.get("op") or "")
    if op == "attach_register":
        if set(payload) - _ATTACH_REGISTER_FIELDS:
            raise TerminalControlError("unexpected fields for attach_register")
        wt_id = _opt_str(payload.get("worktree_id"), "worktree_id", max_len=128)
        if not wt_id:
            raise TerminalControlError("attach_register requires worktree_id")
        raw_pid = payload.get("wrapper_pid")
        if type(raw_pid) is not int or raw_pid <= 0:
            raise TerminalControlError("attach_register requires positive integer wrapper_pid")
        raw_pane = payload.get("anchor_pane_id")
        if raw_pane is not None and (type(raw_pane) is not int or raw_pane < 0):
            raise TerminalControlError("invalid anchor_pane_id: expected non-negative integer")
        raw_tab = payload.get("anchor_tab_id")
        if raw_tab is not None and (type(raw_tab) is not int or raw_tab < 0):
            raise TerminalControlError("invalid anchor_tab_id: expected non-negative integer")
        att_id = _opt_str(payload.get("attachment_id"), "attachment_id", max_len=128) or new_attachment_id()
        origin = _opt_str(payload.get("origin_env_id"), "origin_env_id", max_len=128).lower()
        machine = _opt_str(payload.get("machine"), "machine", max_len=128)
        env_label = _opt_str(payload.get("env"), "env", max_len=64)
        if not machine and ":" in origin:
            machine, _, env_from_origin = origin.partition(":")
            env_label = env_label or env_from_origin
        tab_title = _opt_str(payload.get("tab_title"), "tab_title", max_len=256)
        anchor_driver = _opt_str(payload.get("anchor_driver"), "anchor_driver", max_len=64).lower()
        anchor_inc = _opt_str(payload.get("anchor_incarnation"), "anchor_incarnation", max_len=512)
        anchor_tab_id = (
            raw_tab
            if raw_tab is not None
            else _resolve_anchor_tab_id(
                backend, driver=anchor_driver, incarnation=anchor_inc, pane_id=raw_pane,
            )
        )
        att = TerminalAttachment(
            attachment_id=att_id,
            origin_env_id=origin,
            worktree_id=wt_id,
            machine=machine,
            env=env_label,
            tab_title=tab_title,
            wrapper_pid=raw_pid,
            anchor_driver=anchor_driver,
            anchor_incarnation=anchor_inc,
            anchor_pane_id=raw_pane,
            anchor_tab_id=anchor_tab_id,
            anchor_session=_opt_str(payload.get("anchor_session"), "anchor_session", max_len=256),
        )
        stored = store.register(att)
        title_applied = apply_attachment_title(store, backend, stored) if stored.tab_title else False
        return {
            "ok": True,
            "contract_version": contract_version,
            "attachment": stored.to_dict(),
            "title_applied": title_applied,
        }

    if op == "attach_release":
        if set(payload) - _ATTACH_RELEASE_FIELDS:
            raise TerminalControlError("unexpected fields for attach_release")
        att_id = _opt_str(payload.get("attachment_id"), "attachment_id", max_len=128)
        if not att_id:
            raise TerminalControlError("attach_release requires attachment_id")
        released = store.mark_released(att_id)
        title_cleared = False
        if released is not None:
            done, title_cleared = _clear_attachment_title_checked(store, backend, released)
            if done:
                try:
                    store.delete_dead([replace(released, wrapper_pid=0)])
                except TerminalControlError:
                    pass
        return {
            "ok": True,
            "contract_version": contract_version,
            "attachment_id": att_id,
            "released": released is not None,
            "title_cleared": title_cleared,
        }

    if set(payload) - _ATTACH_LIST_FIELDS:
        raise TerminalControlError("unexpected fields for attach_list")
    wt_filter = _opt_str(payload.get("worktree_id"), "worktree_id", max_len=128) or None
    origin_filter = _opt_str(payload.get("origin_env_id"), "origin_env_id", max_len=128).lower() or None
    live, dead = store.list_live(delete_dead=False)
    cleaned = _reap_dead_attachments(store, backend, dead) if dead else []
    if wt_filter is not None:
        live = [a for a in live if a.worktree_id == wt_filter]
    if origin_filter is not None:
        live = [a for a in live if a.origin_env_id == origin_filter]
    return {
        "ok": True,
        "contract_version": contract_version,
        "attachments": [a.to_dict() for a in live],
        "reaped_count": len(cleaned),
    }
