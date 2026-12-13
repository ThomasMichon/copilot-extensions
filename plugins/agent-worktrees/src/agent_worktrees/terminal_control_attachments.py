"""Terminal-agnostic live attachment lease ledger for ``terminal-control-v1``.

Records active local/remote session attachments (registered by lightweight native
shell/PowerShell wrappers and released on exit, with dead-PID reaping as a crash
backstop) so ``status-monitor`` remains the single source of truth for which
terminal pane/tab is attached to which worktree—independent of terminal chrome
or transient ConPTY/SSH process titles.
"""

from __future__ import annotations

import ctypes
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
from typing import Any

from .terminal_control_drivers import KonsoleBackend, backend_supported_ops
from .terminal_control_wezterm import TerminalBackend, TerminalControlError, TerminalPane, WezTermCliBackend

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
    anchor_session: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachment_id": self.attachment_id,
            "origin_env_id": self.origin_env_id,
            "worktree_id": self.worktree_id,
            "machine": self.machine,
            "env": self.env,
            "tab_title": self.tab_title,
            "wrapper_pid": self.wrapper_pid,
            "anchor_driver": self.anchor_driver,
            "anchor_incarnation": self.anchor_incarnation,
            "anchor_pane_id": self.anchor_pane_id,
            "anchor_session": self.anchor_session,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def capture_terminal_anchor(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Capture opaque host-terminal anchor handles from the calling shell environment."""
    env_map = os.environ if env is None else env

    raw_wez_pane = env_map.get("WEZTERM_PANE", "").strip()
    if raw_wez_pane.isdigit():
        sock_raw = env_map.get("WEZTERM_UNIX_SOCKET", "").strip()
        inc = ""
        if sock_raw:
            sock_key = WezTermCliBackend._socket_key(Path(sock_raw))
            if sock_key:
                inc = sock_key
        return {
            "anchor_driver": "wezterm",
            "anchor_incarnation": inc,
            "anchor_pane_id": int(raw_wez_pane),
            "anchor_session": "",
        }

    raw_konsole_session = env_map.get("KONSOLE_DBUS_SESSION", "").strip()
    konsole_match = _KONSOLE_SESSION_PATH_RE.match(raw_konsole_session)
    if konsole_match:
        inc = KonsoleBackend().incarnation() or ""
        return {
            "anchor_driver": "konsole",
            "anchor_incarnation": inc,
            "anchor_pane_id": int(konsole_match.group(1)),
            "anchor_session": raw_konsole_session,
        }

    wt_session = env_map.get("WT_SESSION", "").strip()
    if wt_session:
        return {
            "anchor_driver": "wt",
            "anchor_incarnation": "",
            "anchor_pane_id": None,
            "anchor_session": wt_session[:128],
        }

    if (
        env_map.get("TERM_PROGRAM", "").strip().casefold() == "tabby"
        or env_map.get("TABBY_CONFIG_DIRECTORY", "").strip()
    ):
        return {
            "anchor_driver": "tabby",
            "anchor_incarnation": "",
            "anchor_pane_id": None,
            "anchor_session": "",
        }

    return {
        "anchor_driver": "",
        "anchor_incarnation": "",
        "anchor_pane_id": None,
        "anchor_session": "",
    }


def new_attachment_id() -> str:
    return f"att-{secrets.token_hex(8)}"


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
        anchor_session=str(row[10]),
        created_at=float(row[11]),
        updated_at=float(row[12]),
    )


class _AnchorLock:
    """Weak-referenceable lock wrapper for per-anchor presentation serialization."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


def _anchor_key(att: TerminalAttachment) -> tuple[str, str, int] | None:
    if att.anchor_driver and att.anchor_incarnation and att.anchor_pane_id is not None:
        return (att.anchor_driver, att.anchor_incarnation, att.anchor_pane_id)
    return None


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
        self._anchor_locks_guard = threading.Lock()
        self._anchor_locks: weakref.WeakValueDictionary[tuple[str, str, int], _AnchorLock] = (
            weakref.WeakValueDictionary()
        )

    def get_anchor_lock(self, key: tuple[str, str, int]) -> _AnchorLock:
        with self._anchor_locks_guard:
            holder = self._anchor_locks.get(key)
            if holder is None:
                holder = _AnchorLock()
                self._anchor_locks[key] = holder
            return holder

    def _connect(self) -> sqlite3.Connection:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=3.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 3000")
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
            "anchor_session TEXT NOT NULL, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL)"
        )
        return conn

    @contextmanager
    def _open_conn(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            yield conn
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

    def _prune_dead_memory_locked(self) -> list[TerminalAttachment]:
        dead_ids = [
            att_id for att_id, att in self._memory.items()
            if not self._pid_alive(att.wrapper_pid)
        ]
        reaped: list[TerminalAttachment] = []
        for att_id in dead_ids:
            removed = self._memory.pop(att_id, None)
            if removed is not None:
                reaped.append(removed)
        return reaped

    def current_for_anchor(
        self,
        driver: str,
        incarnation: str,
        pane_id: int,
    ) -> TerminalAttachment | None:
        """Return the current live attachment bound to ``(driver, incarnation, pane_id)``."""
        if self.path is None:
            with self._lock:
                matches = [
                    v for v in self._memory.values()
                    if v.anchor_driver == driver
                    and v.anchor_incarnation == incarnation
                    and v.anchor_pane_id == pane_id
                    and self._pid_alive(v.wrapper_pid)
                ]
                if not matches:
                    return None
                return max(matches, key=lambda v: v.updated_at)
        with self._open_conn() as conn:
            row = conn.execute(
                "SELECT attachment_id, origin_env_id, worktree_id, machine, env, tab_title, "
                "wrapper_pid, anchor_driver, anchor_incarnation, anchor_pane_id, anchor_session, "
                "created_at, updated_at FROM terminal_attachments "
                "WHERE anchor_driver = ? AND anchor_incarnation = ? AND anchor_pane_id = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (driver, incarnation, pane_id),
            ).fetchone()
            if row is None:
                return None
            att = _row_to_attachment(row)
            return att if self._pid_alive(att.wrapper_pid) else None

    def register(
        self,
        attachment: TerminalAttachment,
        *,
        now_wall: float | None = None,
    ) -> TerminalAttachment:
        now = time.time() if now_wall is None else now_wall
        rec = replace(
            attachment,
            created_at=attachment.created_at or now,
            updated_at=now,
        )
        if self.path is None:
            with self._lock:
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

        with self._open_conn() as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if rec.anchor_driver and rec.anchor_incarnation and rec.anchor_pane_id is not None:
                    conn.execute(
                        "DELETE FROM terminal_attachments "
                        "WHERE anchor_driver = ? AND anchor_incarnation = ? AND anchor_pane_id = ?",
                        (rec.anchor_driver, rec.anchor_incarnation, rec.anchor_pane_id),
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO terminal_attachments("
                    "attachment_id, origin_env_id, worktree_id, machine, env, tab_title, "
                    "wrapper_pid, anchor_driver, anchor_incarnation, anchor_pane_id, anchor_session, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rec.attachment_id, rec.origin_env_id, rec.worktree_id, rec.machine,
                        rec.env, rec.tab_title, rec.wrapper_pid, rec.anchor_driver,
                        rec.anchor_incarnation, rec.anchor_pane_id, rec.anchor_session,
                        rec.created_at, rec.updated_at,
                    ),
                )
                conn.execute(
                    "DELETE FROM terminal_attachments WHERE attachment_id IN ("
                    "SELECT attachment_id FROM terminal_attachments ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                    (_MAX_ATTACHMENTS,),
                )
        return rec

    def release(self, attachment_id: str) -> TerminalAttachment | None:
        if self.path is None:
            with self._lock:
                return self._memory.pop(attachment_id, None)
        with self._open_conn() as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT attachment_id, origin_env_id, worktree_id, machine, env, tab_title, "
                    "wrapper_pid, anchor_driver, anchor_incarnation, anchor_pane_id, anchor_session, "
                    "created_at, updated_at FROM terminal_attachments WHERE attachment_id = ?",
                    (attachment_id,),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "DELETE FROM terminal_attachments WHERE attachment_id = ?",
                    (attachment_id,),
                )
                return _row_to_attachment(row)

    def list_live(self) -> tuple[list[TerminalAttachment], list[TerminalAttachment]]:
        """Return ``(live_attachments, reaped_dead_attachments)``."""
        if self.path is None:
            with self._lock:
                reaped = self._prune_dead_memory_locked()
                live = sorted(self._memory.values(), key=lambda a: (a.created_at, a.attachment_id))
                return live, reaped
        with self._open_conn() as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    "SELECT attachment_id, origin_env_id, worktree_id, machine, env, tab_title, "
                    "wrapper_pid, anchor_driver, anchor_incarnation, anchor_pane_id, anchor_session, "
                    "created_at, updated_at FROM terminal_attachments ORDER BY created_at ASC, attachment_id ASC"
                ).fetchall()
                all_atts = [_row_to_attachment(r) for r in rows]
                live_rows: list[TerminalAttachment] = []
                reaped_rows: list[TerminalAttachment] = []
                for item in all_atts:
                    if self._pid_alive(item.wrapper_pid):
                        live_rows.append(item)
                    else:
                        reaped_rows.append(item)
                if reaped_rows:
                    conn.executemany(
                        "DELETE FROM terminal_attachments WHERE attachment_id = ?",
                        [(item.attachment_id,) for item in reaped_rows],
                    )
                return live_rows, reaped_rows


def reap_and_clear_attachments(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
) -> list[TerminalAttachment]:
    """Reap dead attachments and clear their titles; degrade to ``[]`` on store failure."""
    try:
        live_atts, reaped_atts = store.list_live()
    except TerminalControlError:
        return []
    for dead in reaped_atts:
        clear_attachment_title(store, backend, dead)
    return live_atts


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

    enriched: list[TerminalPane] = []
    for pane in panes:
        matched = by_pane.get(pane.pane_id)
        if matched is None:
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
    "anchor_driver", "anchor_incarnation", "anchor_pane_id", "anchor_session",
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


def _maybe_sync_attachment_title(
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    title: str,
) -> bool:
    """Best-effort presentation update via the active driver when anchor matches incarnation."""
    if (
        "set_title" not in backend_supported_ops(backend)
        or not att.anchor_driver
        or att.anchor_driver != backend.name
        or att.anchor_pane_id is None
        or not att.anchor_incarnation
    ):
        return False
    try:
        current_inc = backend.incarnation()
        if current_inc != att.anchor_incarnation:
            return False
        backend.set_tab_title(
            att.anchor_pane_id,
            title,
            expected_incarnation=att.anchor_incarnation,
        )
        return True
    except TerminalControlError:
        return False


def apply_attachment_title(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
) -> bool:
    """Apply *att*'s tab title under its per-anchor lock if *att* still owns that anchor."""
    key = _anchor_key(att)
    if key is None or not att.tab_title:
        return False
    holder = store.get_anchor_lock(key)
    with holder.lock:
        try:
            current = store.current_for_anchor(*key)
        except TerminalControlError:
            return False
        if current is None or current.attachment_id != att.attachment_id:
            return False
        return _maybe_sync_attachment_title(backend, att, title=att.tab_title)


def clear_attachment_title(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
) -> bool:
    """Clear *att*'s anchor tab title under its per-anchor lock only if no live attachment replaced it."""
    key = _anchor_key(att)
    if key is None:
        return False
    holder = store.get_anchor_lock(key)
    with holder.lock:
        try:
            current = store.current_for_anchor(*key)
        except TerminalControlError:
            return False
        if current is not None:
            return False
        return _maybe_sync_attachment_title(backend, att, title="")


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
        att_id = _opt_str(payload.get("attachment_id"), "attachment_id", max_len=128) or new_attachment_id()
        origin = _opt_str(payload.get("origin_env_id"), "origin_env_id", max_len=128).lower()
        machine = _opt_str(payload.get("machine"), "machine", max_len=128)
        env_label = _opt_str(payload.get("env"), "env", max_len=64)
        if not machine and ":" in origin:
            machine, _, env_from_origin = origin.partition(":")
            env_label = env_label or env_from_origin
        tab_title = _opt_str(payload.get("tab_title"), "tab_title", max_len=256)
        att = TerminalAttachment(
            attachment_id=att_id,
            origin_env_id=origin,
            worktree_id=wt_id,
            machine=machine,
            env=env_label,
            tab_title=tab_title,
            wrapper_pid=raw_pid,
            anchor_driver=_opt_str(payload.get("anchor_driver"), "anchor_driver", max_len=64).lower(),
            anchor_incarnation=_opt_str(payload.get("anchor_incarnation"), "anchor_incarnation", max_len=512),
            anchor_pane_id=raw_pane,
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
        released = store.release(att_id)
        title_cleared = False
        if released is not None:
            title_cleared = clear_attachment_title(store, backend, released)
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
    live, reaped = store.list_live()
    for dead in reaped:
        clear_attachment_title(store, backend, dead)
    if wt_filter is not None:
        live = [a for a in live if a.worktree_id == wt_filter]
    if origin_filter is not None:
        live = [a for a in live if a.origin_env_id == origin_filter]
    return {
        "ok": True,
        "contract_version": contract_version,
        "attachments": [a.to_dict() for a in live],
        "reaped_count": len(reaped),
    }
