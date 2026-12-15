"""Reusable title-cache publisher for the WezTerm ``worktree-manager`` bridge.

Maintains a single atomic JSON snapshot cache file so WezTerm's
``update-status`` callback stays strictly cache-only (zero periodic Python
interpreter spawns) while live tab titles still track worktree state changes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import socket
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import harness_state, terminal_bridge

_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_OPEN_LOCKS_GUARD = threading.Lock()
_OPEN_TARGET_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}
_OPEN_FALLBACK_GEN: dict[str, int] = {}


def _target_lock(target: tuple[str, str, str]) -> threading.Lock:
    with _OPEN_LOCKS_GUARD:
        lock = _OPEN_TARGET_LOCKS.get(target)
        if lock is None:
            lock = threading.Lock()
            _OPEN_TARGET_LOCKS[target] = lock
        return lock


def _default_open_coord_db() -> Path:
    override = os.environ.get("WORKTREE_MANAGER_HOME", "").strip()
    base = Path(override).expanduser() if override else (harness_state.home() / ".worktree-manager")
    return base / "terminal-bridge-cache" / "open-coordination.sqlite3"


def _read_or_cas_generation(
    db_path: Path,
    base_key: str,
    *,
    expected_gen: int | None = None,
) -> int:
    """Read current replacement generation, or CAS-advance ``expected_gen -> expected_gen + 1``."""
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS open_generations ("
                "base_key TEXT PRIMARY KEY, gen INTEGER NOT NULL)"
            )
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT gen FROM open_generations WHERE base_key = ?", (base_key,),
                ).fetchone()
                current = int(row[0]) if row is not None else 0
                if expected_gen is None:
                    return current
                if current == expected_gen:
                    nxt = current + 1
                    conn.execute(
                        "INSERT OR REPLACE INTO open_generations(base_key, gen) VALUES (?, ?)",
                        (base_key, nxt),
                    )
                    return nxt
                return current
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        with _OPEN_LOCKS_GUARD:
            current = _OPEN_FALLBACK_GEN.get(base_key, 0)
            if expected_gen is None:
                return current
            if current == expected_gen:
                nxt = current + 1
                _OPEN_FALLBACK_GEN[base_key] = nxt
                return nxt
            return current


def _stable_creation_title(tab_title: str, worktree_id: str, origin_env_id: str) -> str:
    """Build a glyph/pulse-free ID-first creation title so concurrent opens share one key and fingerprint."""
    extracted = terminal_bridge.extract_machine_badge(tab_title)
    if extracted:
        return terminal_bridge.format_stable_tab_title(worktree_id, badge=extracted)
    origin_machine, _, origin_env = (origin_env_id or "").partition(":")
    if origin_machine:
        return terminal_bridge.format_stable_tab_title(
            worktree_id, machine=origin_machine, env=origin_env,
        )
    return worktree_id


def open_tab_coordinated(
    *,
    project: str,
    origin_env_id: str,
    worktree_id: str,
    argv: Sequence[str],
    tab_title: str,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]],
    entry: Mapping[str, Any] | None = None,
    duplicate_wt_ids: set[str] | frozenset[str] = frozenset(),
    duplicate_tags_for_wt: Mapping[str, set[str]] | None = None,
    explicit_origin: bool = False,
    coord_db_path: Path | None = None,
) -> dict[str, Any]:
    """Coordinate concurrent ``open`` and ``stale-receipt`` replacement retries per target."""
    key_origin = (origin_env_id or "local").strip().lower()
    creation_title = _stable_creation_title(tab_title, worktree_id, key_origin)
    digest = hashlib.sha256(
        json.dumps(
            {
                "project": project,
                "origin_env_id": key_origin,
                "worktree_id": worktree_id,
                "argv": list(argv),
                "tab_title": creation_title,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()[:24]
    base_key = f"wt-open:{digest}"
    db_path = coord_db_path if coord_db_path is not None else _default_open_coord_db()
    target = (project, key_origin, worktree_id)

    def _key_for(gen: int) -> str:
        return base_key if gen == 0 else f"{base_key}:r{gen}"

    def _apply_live_title(result: dict[str, Any]) -> dict[str, Any]:
        pane_id = result.get("pane_id")
        if result.get("ok") is True and type(pane_id) is int and tab_title and tab_title != creation_title:
            title_res = terminal_caller({"op": "set_title", "pane_id": pane_id, "title": tab_title})
            if title_res.get("ok") is not True:
                err = title_res.get("error")
                if isinstance(err, Mapping) and err.get("code") == "unsupported-op":
                    return {**result, "title_applied": False, "unsupported_ops": ["set_title"]}
                return {
                    **result,
                    "ok": False,
                    "title_applied": False,
                    "error": err or {
                        "code": "title-update-failed",
                        "message": f"opened pane {pane_id}, but updating tab title failed",
                    },
                }
            return {**result, "title_applied": True}
        return result

    with _target_lock(target):
        observed_gen = _read_or_cas_generation(db_path, base_key)
        payload: dict[str, Any] = {
            "op": "open",
            "argv": list(argv),
            "tab_title": creation_title,
            "worktree_id": worktree_id,
            "operation_key": _key_for(observed_gen),
        }
        res = terminal_caller(payload)
        raw_err = res.get("error")
        err_map: Mapping[str, Any] = raw_err if isinstance(raw_err, Mapping) else {}
        if res.get("ok") is True:
            return _apply_live_title(res)
        if err_map.get("code") != "stale-receipt":
            return res

        # Rediscover live panes inside the per-target boundary before advancing generation.
        listed = terminal_caller({"op": "list", "worktree_id": worktree_id})
        raw_panes = (
            listed.get("panes")
            if isinstance(listed, Mapping) and listed.get("ok") is True
            else None
        )
        if isinstance(raw_panes, list) and entry is not None:
            for pane in raw_panes:
                if (
                    isinstance(pane, Mapping)
                    and terminal_bridge.pane_matches_entry(
                        pane,
                        entry,
                        duplicate_wt_ids=duplicate_wt_ids,
                        duplicate_tags_for_wt=duplicate_tags_for_wt,
                        explicit_origin=explicit_origin,
                    )
                    and type(pane.get("pane_id")) is int
                ):
                    return _apply_live_title({"ok": True, "pane_id": pane["pane_id"], "replayed": True})

        # CAS-advance generation so concurrent stale-receipt callers converge on one shared key.
        next_gen = _read_or_cas_generation(db_path, base_key, expected_gen=observed_gen)
        return _apply_live_title(terminal_caller({**payload, "operation_key": _key_for(next_gen)}))


def default_title_cache_path(project: str, *, home_dir: Path | None = None) -> Path:
    """Return the canonical worktree-manager title-cache JSON path for *project*."""
    safe_project = project.strip()
    if not _SAFE_PROJECT_RE.fullmatch(safe_project):
        raise ValueError(f"invalid project: {project!r}")
    override = os.environ.get("WORKTREE_MANAGER_HOME", "").strip()
    base = Path(override).expanduser() if override else ((home_dir or harness_state.home()) / ".worktree-manager")
    return base / "terminal-bridge-cache" / f"{safe_project}.json"


def compact_title_cache_payload(project: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Project a full snapshot into a compact title-only cache document for Lua."""
    raw_entries = snapshot.get("entries")
    compact_entries: list[dict[str, Any]] = []
    if isinstance(raw_entries, list):
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            wt_id = str(item.get("worktree_id") or "").strip()
            tab_title = str(item.get("tab_title") or "").strip()
            if not wt_id or not tab_title:
                continue
            badge = terminal_bridge.format_machine_tag(
                str(item.get("machine") or ""),
                str(item.get("env") or ""),
            ).strip("[]").lower()
            status = str(item.get("status") or "").strip().lower()
            state = str(item.get("state") or "").strip().lower()
            is_final = (
                status in terminal_bridge._TERMINAL_STATES
                or state in terminal_bridge._TERMINAL_STATES
            )
            compact_entries.append({
                "origin_env_id": str(item.get("origin_env_id") or "").strip().lower(),
                "worktree_id": wt_id,
                "machine_tag": badge,
                "tab_title": tab_title,
                "status": status,
                "is_final": is_final,
            })
    return {
        "version": 1,
        "project": project,
        "entries": compact_entries,
    }


def _title_signature(compact_doc: dict[str, Any]) -> str:
    return json.dumps(compact_doc.get("entries") or [], separators=(",", ":"), ensure_ascii=False)


def write_title_cache(
    project: str,
    snapshot: dict[str, Any],
    *,
    path: Path | None = None,
    home_dir: Path | None = None,
) -> Path | None:
    """Atomically write the compact title-only cache JSON; returns ``None`` on IO error."""
    target = path if path is not None else default_title_cache_path(project, home_dir=home_dir)
    compact = compact_title_cache_payload(project, snapshot)
    payload = json.dumps(compact, separators=(",", ":"), ensure_ascii=False)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".wt-cache-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target
    except OSError:
        return None


def _is_feed_error(frame: dict[str, Any]) -> bool:
    if frame.get("ok") is False or "error" in frame:
        return True
    result = frame.get("result")
    return isinstance(result, dict) and (result.get("ok") is False or "error" in result)


def _is_initial_done(frame: dict[str, Any]) -> bool:
    if (
        frame.get("type") in {"done", "snapshot"}
        or frame.get("done") is True
        or frame.get("event") in {"ready", "snapshot_done", "done"}
    ):
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") in {"done", "snapshot"}
            or nested.get("done") is True
            or nested.get("event") in {"ready", "snapshot_done", "done"}
        ):
            return True
    return False


def _is_heartbeat_frame(frame: dict[str, Any]) -> bool:
    if frame.get("type") in {"heartbeat", "ping", "keepalive"} or frame.get("event") in {"heartbeat", "ping", "keepalive"}:
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") in {"heartbeat", "ping", "keepalive"}
            or nested.get("event") in {"heartbeat", "ping", "keepalive"}
        ):
            return True
    return False


def _is_shutdown_frame(frame: dict[str, Any]) -> bool:
    if frame.get("type") in {"closed", "shutdown", "unavailable", "going-away"} or frame.get("event") in {"closed", "shutdown", "unavailable", "going-away"}:
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") in {"closed", "shutdown", "unavailable", "going-away"}
            or nested.get("event") in {"closed", "shutdown", "unavailable", "going-away"}
        ):
            return True
    return False


def _is_commit_barrier(frame: dict[str, Any]) -> bool:
    if (
        frame.get("type") in {"commit", "done", "snapshot", "delta"}
        or frame.get("event") in {"commit", "delta", "change", "snapshot_done", "done"}
    ):
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") in {"commit", "done", "snapshot", "delta"}
            or nested.get("event") in {"commit", "delta", "change", "snapshot_done", "done"}
        ):
            return True
    return False


class _PersistentFeedClient:
    """Keeps one resident ``worktrees-feed`` or ``fleet-mirror-feed`` TCP subscription open."""

    def __init__(
        self,
        project: str,
        *,
        runtime_home: Path | None,
        action: str = "worktrees-feed",
    ) -> None:
        self._project = project
        self._runtime_home = runtime_home
        self._action = action
        self._max_frame_bytes = (
            terminal_bridge._MAX_SNAPSHOT_BYTES
            if action == "fleet-mirror-feed"
            else terminal_bridge._MAX_FRAME_BYTES
        )
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf.clear()

    def _read_buffered_frame(self) -> tuple[str, dict[str, Any] | None]:
        """Parse one complete newline-delimited JSON frame from ``self._buf`` if available."""
        if b"\n" not in self._buf:
            return "need-more", None
        raw_line, _, rest = self._buf.partition(b"\n")
        self._buf = bytearray(rest)
        try:
            decoded = json.loads(raw_line.decode("utf-8"))
        except (UnicodeError, ValueError):
            return "eof", None
        if not isinstance(decoded, dict):
            return "eof", None
        return "frame", decoded

    def _recv_into_buffer(self) -> bool:
        sock = self._sock
        if sock is None:
            return False
        try:
            chunk = sock.recv(65536)
        except OSError:
            return False
        if not chunk:
            return False
        self._buf.extend(chunk)
        return len(self._buf) <= self._max_frame_bytes

    def _read_next_frame(self, *, deadline: float, stop_event: threading.Event | None) -> tuple[str, dict[str, Any] | None]:
        """Returns ``('frame', obj)``, ``('timeout', None)``, or ``('eof', None)``."""
        sock = self._sock
        if sock is None:
            return "eof", None
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return "timeout", None
            buffered_status, buffered_frame = self._read_buffered_frame()
            if buffered_status != "need-more":
                return buffered_status, buffered_frame
            rem = min(0.5, max(0.05, deadline - time.monotonic()))
            readable, _, _ = select.select([sock], [], [], rem)
            if not readable:
                continue
            if not self._recv_into_buffer():
                return "eof", None
        return "timeout", None

    def connect(self, *, timeout_s: float, stop_event: threading.Event | None) -> bool:
        from zdd import routing

        self.close()
        root = self._runtime_home if self._runtime_home is not None else terminal_bridge._default_runtime_home()
        if root is None:
            return False
        try:
            endpoint = routing.read_active_endpoint(root / "status-monitor-routing")
            token_path = root / "status-monitor-control.token"
            if (
                endpoint is None
                or endpoint.client_host not in {"127.0.0.1", "::1"}
                or not token_path.is_file()
            ):
                return False
            token = token_path.read_text(encoding="utf-8").strip()
            if not token:
                return False
            sock = socket.create_connection((endpoint.client_host, endpoint.port), timeout=0.5)
            self._sock = sock
            sock.sendall(
                terminal_bridge._request_bytes(
                    token, self._action, {"contract_version": 1, "project": self._project},
                )
            )
            # Drain multipart initial publication through its done/snapshot barrier once per connection.
            deadline = time.monotonic() + max(0.5, min(timeout_s, 5.0))
            while True:
                status, frame = self._read_next_frame(deadline=deadline, stop_event=stop_event)
                if status != "frame" or frame is None or _is_feed_error(frame):
                    self.close()
                    return False
                if _is_initial_done(frame):
                    return True
        except Exception:
            self.close()
            return False

    def drain_ready_event(self) -> str:
        """Consume all currently buffered frames on this feed and return ``'commit'``, ``'disconnected'``, or ``'idle'``."""
        saw_commit = False
        while True:
            status, frame = self._read_buffered_frame()
            if status == "need-more":
                return "commit" if saw_commit else "idle"
            if status == "eof" or frame is None or _is_feed_error(frame) or _is_shutdown_frame(frame):
                self.close()
                return "disconnected"
            if _is_heartbeat_frame(frame):
                continue
            if _is_commit_barrier(frame):
                saw_commit = True

    def wait_for_commit_or_interval(
        self, *, interval_s: float, stop_event: threading.Event | None,
    ) -> str:
        """Wait on the open feed, ignoring heartbeats. Returns ``'commit'``, ``'interval'``, or ``'disconnected'``."""
        if self._sock is None:
            return "disconnected"
        deadline = time.monotonic() + max(0.05, float(interval_s))
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return "interval"
            status, frame = self._read_next_frame(deadline=deadline, stop_event=stop_event)
            if status == "timeout":
                return "interval"
            if status == "eof" or frame is None or _is_feed_error(frame) or _is_shutdown_frame(frame):
                self.close()
                return "disconnected"
            if _is_heartbeat_frame(frame):
                continue
            # Drain multipart transaction frames (header/row/delete/order) until commit/done barrier.
            if _is_commit_barrier(frame):
                return "commit"
        return "interval"


def _wait_any_feed(
    feeds: Sequence[_PersistentFeedClient],
    *,
    interval_s: float,
    stop_event: threading.Event | None,
) -> str:
    """Wait across one or more connected feed sockets; wakes immediately on any commit."""
    connected = [f for f in feeds if f._sock is not None]
    if not connected:
        return "disconnected"
    if len(connected) == 1:
        return connected[0].wait_for_commit_or_interval(interval_s=interval_s, stop_event=stop_event)
    deadline = time.monotonic() + max(0.05, float(interval_s))
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return "interval"
        for f in connected:
            if b"\n" in f._buf:
                ev = f.drain_ready_event()
                if ev in {"commit", "disconnected"}:
                    return ev
        sock_to_feed: dict[socket.socket, _PersistentFeedClient] = {
            f._sock: f for f in connected if f._sock is not None
        }
        if not sock_to_feed:
            return "disconnected"
        rem = min(0.5, max(0.05, deadline - time.monotonic()))
        try:
            readable, _, _ = select.select(list(sock_to_feed), [], [], rem)
        except OSError:
            for f in connected:
                f.close()
            return "disconnected"
        if not readable:
            continue
        for sock in readable:
            feed = sock_to_feed[sock]
            if not feed._recv_into_buffer():
                feed.close()
                return "disconnected"
            ev = feed.drain_ready_event()
            if ev in {"commit", "disconnected"}:
                return ev
    return "interval"


def _auto_open_mux_signature(snapshot: Mapping[str, Any], *, include_remote: bool) -> str:
    """Stable digest of mux-roster, attach-readiness & source-availability fields for reactive tab auto-open."""
    raw_entries = snapshot.get("entries")
    rows: list[tuple[str, str, bool, bool, bool, bool]] = []
    if isinstance(raw_entries, list):
        for entry in raw_entries:
            if not isinstance(entry, Mapping):
                continue
            wt_id = str(entry.get("worktree_id") or "").strip()
            if not wt_id:
                continue
            is_local = bool(entry.get("is_local", True))
            if not is_local and not include_remote:
                continue
            origin = str(entry.get("origin_env_id") or "").strip().lower()
            status = str(entry.get("status") or "").strip().lower()
            state = str(entry.get("state") or "").strip().lower()
            is_terminal = status in terminal_bridge._TERMINAL_STATES or state in terminal_bridge._TERMINAL_STATES
            raw_attach = entry.get("attach_argv")
            attach_ready = isinstance(raw_attach, list) and len(raw_attach) > 0
            rows.append((origin, wt_id, is_local, bool(entry.get("mux_live", False)), is_terminal, attach_ready))
    rows.sort()
    payload = {
        "local_available": bool(snapshot.get("local_available", True)),
        "mirror_available": bool(snapshot.get("mirror_available", True)),
        "rows": rows,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _sync_auto_open_tabs(
    project: str,
    snapshot: Mapping[str, Any],
    *,
    include_remote: bool,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]],
    last_open_targets: dict[tuple[str, str], bool],
    user_closed_targets: dict[tuple[str, str], bool],
    terminal_state: dict[str, bool] | None = None,
) -> int:
    """Auto-open tabs for newly active live mux sessions while respecting user-closed tabs."""
    raw_entries = snapshot.get("entries")
    entries: list[Mapping[str, Any]] = (
        [e for e in raw_entries if isinstance(e, Mapping)]
        if isinstance(raw_entries, list)
        else []
    )
    local_available = bool(snapshot.get("local_available", True))
    mirror_available = bool(snapshot.get("mirror_available", True))
    panes_resp = terminal_caller({"op": "list"})
    if panes_resp.get("ok") is not True or not isinstance(panes_resp.get("panes"), list):
        # Never cold-launch a terminal in the background when no terminal window is active
        # or when the active driver is open-only (unsupported-op).
        if terminal_state is not None:
            terminal_state["available"] = False
            terminal_state["had_errors"] = False
        return 0
    if terminal_state is not None:
        terminal_state["available"] = True
        terminal_state["had_errors"] = False
    panes: list[Mapping[str, Any]] = [p for p in panes_resp["panes"] if isinstance(p, Mapping)]

    dup_wt_ids, dup_tags = terminal_bridge._origin_collision_sets(entries)
    current_open: dict[tuple[str, str], bool] = {}
    current_live_mux: dict[tuple[str, str], bool] = {}
    for entry in entries:
        wt_id = str(entry.get("worktree_id") or "").strip()
        if not wt_id:
            continue
        is_local = bool(entry.get("is_local", True))
        if not is_local and not include_remote:
            continue
        status = str(entry.get("status") or "").strip().lower()
        state = str(entry.get("state") or "").strip().lower()
        origin = str(entry.get("origin_env_id") or "").strip().lower()
        key = (origin, wt_id)
        is_terminal = status in terminal_bridge._TERMINAL_STATES or state in terminal_bridge._TERMINAL_STATES
        if not is_terminal and bool(entry.get("mux_live", False)):
            current_live_mux[key] = is_local
        if any(
            terminal_bridge.pane_matches_entry(
                p, entry, duplicate_wt_ids=dup_wt_ids, duplicate_tags_for_wt=dup_tags,
            )
            for p in panes
        ):
            current_open[key] = is_local

    # Targets that disappeared from open panes while their mux stayed live were closed by the operator.
    for vanished, van_is_local in list(last_open_targets.items()):
        if vanished not in current_open and vanished in current_live_mux:
            user_closed_targets[vanished] = van_is_local
    # Re-arm auto-open only when the owning source is available and the mux stopped,
    # or when the operator reopened the tab directly.
    for suppressed, sup_is_local in list(user_closed_targets.items()):
        if suppressed in current_open:
            user_closed_targets.pop(suppressed, None)
            continue
        source_avail = local_available if sup_is_local else mirror_available
        if source_avail and suppressed not in current_live_mux:
            user_closed_targets.pop(suppressed, None)

    plan = terminal_bridge.plan_tab_reconcile(
        entries, panes, include_remote=include_remote, startup_only=False,
    )
    filtered_open = tuple(
        item for item in plan.open_background_mux
        if (str(item.get("origin_env_id") or "").strip().lower(), str(item.get("worktree_id") or "").strip())
        not in user_closed_targets
    )
    opened_count = 0
    newly_opened: dict[tuple[str, str], bool] = {}
    if filtered_open or plan.update_titles:
        active_candidates_by_window: dict[int | None, list[int]] = {}
        all_active_panes: list[int] = []
        if filtered_open:
            for pane in panes:
                if pane.get("is_active") is True and type(pane.get("pane_id")) is int:
                    pid = pane["pane_id"]
                    raw_wid = pane.get("window_id")
                    wid = raw_wid if type(raw_wid) is int else None
                    active_candidates_by_window.setdefault(wid, []).append(pid)
                    all_active_panes.append(pid)
        # Only restore focus for a window when exactly one pane/tab reports is_active=True
        # (WezTerm cli list marks each tab's active pane is_active=True, which is ambiguous across tabs).
        active_pane_by_window: dict[int | None, int] = {
            wid: pids[0]
            for wid, pids in active_candidates_by_window.items()
            if len(pids) == 1
        }
        unique_fallback_pane: int | None = all_active_panes[0] if len(all_active_panes) == 1 else None
        filtered_plan = terminal_bridge.TabReconcilePlan(
            open_background_mux=filtered_open,
            open_parked_recovery=(),
            update_titles=plan.update_titles,
            stale_final_tabs=plan.stale_final_tabs,
            duplicate_wt_ids=plan.duplicate_wt_ids,
            duplicate_tags_for_wt=plan.duplicate_tags_for_wt,
        )
        outcome = terminal_bridge.apply_tab_reconcile(
            filtered_plan, project=project, dry_run=False, terminal_caller=terminal_caller,
        )
        raw_errors = outcome.get("errors")
        if terminal_state is not None:
            terminal_state["had_errors"] = bool(
                outcome.get("ok") is not True
                or (isinstance(raw_errors, list) and len(raw_errors) > 0)
            )
        planned_locality = {
            (str(item.get("origin_env_id") or "").strip().lower(), str(item.get("worktree_id") or "").strip()): bool(item.get("is_local", True))
            for item in filtered_open
        }
        affected_windows: set[int | None] = set()
        raw_applied = outcome.get("applied")
        if isinstance(raw_applied, list):
            for rec in raw_applied:
                if isinstance(rec, Mapping) and rec.get("action") == "background-mux":
                    opened_count += 1
                    nested_res = rec.get("result")
                    raw_rec_wid = (
                        nested_res.get("window_id")
                        if isinstance(nested_res, Mapping) and nested_res.get("window_id") is not None
                        else rec.get("window_id")
                    )
                    affected_windows.add(raw_rec_wid if type(raw_rec_wid) is int else None)
                    wt_opened = str(rec.get("worktree_id") or "").strip()
                    origin_opened = str(rec.get("origin_env_id") or "").strip().lower()
                    if wt_opened:
                        pair = (origin_opened, wt_opened)
                        newly_opened[pair] = planned_locality.get(pair, True)
        open_errored = isinstance(raw_errors, list) and any(
            isinstance(err, Mapping) and err.get("action") == "background-mux"
            for err in raw_errors
        )
        if filtered_open and (opened_count > 0 or open_errored):
            if open_errored and not affected_windows:
                affected_windows.add(None)
            restored: set[int] = set()
            for wid in affected_windows:
                restore_pid = (
                    active_pane_by_window.get(wid)
                    if wid is not None
                    else unique_fallback_pane
                )
                if restore_pid is not None and restore_pid not in restored:
                    restored.add(restore_pid)
                    try:
                        terminal_caller({"op": "focus", "pane_id": restore_pid})
                    except Exception:
                        pass
    # Preserve last-open history for targets whose snapshot source is temporarily unavailable
    # so a tab closed during an outage is still recognized as manually closed on recovery.
    retained_unavailable = {
        key: is_loc
        for key, is_loc in last_open_targets.items()
        if not (local_available if is_loc else mirror_available)
    }
    last_open_targets.clear()
    last_open_targets.update(retained_unavailable)
    last_open_targets.update(current_open)
    last_open_targets.update(newly_opened)
    return opened_count


def _bounded_sleep(seconds: float, stop_event: threading.Event | None) -> None:
    if stop_event is not None:
        stop_event.wait(timeout=max(0.05, seconds))
    else:
        time.sleep(max(0.05, seconds))


def watch_title_cache(
    project: str,
    *,
    out_path: Path | None = None,
    runtime_home: Path | None = None,
    home_dir: Path | None = None,
    interval_s: float = 5.0,
    once: bool = False,
    max_iterations: int | None = None,
    stop_event: threading.Event | None = None,
    snapshot_reader: Callable[..., dict[str, Any]] | None = None,
    sleep_fn: Callable[[float, threading.Event | None], None] | None = None,
    auto_open: bool = False,
    include_remote: bool = False,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the reusable single-process title-cache publisher (and optional reactive tab auto-opener)."""
    target = out_path if out_path is not None else default_title_cache_path(project, home_dir=home_dir)
    reader = snapshot_reader if snapshot_reader is not None else terminal_bridge.read_warm_snapshot
    sleeper = sleep_fn if sleep_fn is not None else _bounded_sleep
    writes = 0
    auto_opened = 0
    iterations = 0
    last_sig: str | None = None
    last_ok = False
    write_failed = False
    periodic_interval = max(0.05, float(interval_s))
    reconnect_backoff = min(periodic_interval, 1.0)
    mirror_backoff = min(periodic_interval, 1.0)
    mirror_next_retry_at = 0.0
    cache_default_home = runtime_home is None and snapshot_reader is None
    cached_home: Path | None = None
    last_open_targets: dict[tuple[str, str], bool] = {}
    user_closed_targets: dict[tuple[str, str], bool] = {}
    last_auto_open_mux_sig: str | None = None
    last_auto_open_title_sig: str | None = None
    last_auto_open_checked_at = 0.0
    terminal_state: dict[str, bool] = {"available": True, "had_errors": False}
    sync_retry_backoff = min(periodic_interval, 1.0)
    sync_next_retry_at = 0.0
    title_sync_interval = max(30.0, periodic_interval)
    feed = _PersistentFeedClient(project, runtime_home=runtime_home)
    mirror_feed: _PersistentFeedClient | None = None
    if include_remote:
        try:
            mirror_feed = _PersistentFeedClient(
                project, runtime_home=runtime_home, action="fleet-mirror-feed",
            )
        except TypeError:
            mirror_feed = None

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            iterations += 1
            if cache_default_home:
                if cached_home is None:
                    cached_home = terminal_bridge._default_runtime_home()
                effective_home = cached_home
                feed._runtime_home = effective_home
                if mirror_feed is not None:
                    mirror_feed._runtime_home = effective_home
                snap = (
                    reader(project, runtime_home=effective_home)
                    if effective_home is not None
                    else {"ok": False, "entries": []}
                )
            else:
                effective_home = runtime_home
                snap = reader(project, runtime_home=runtime_home)
            read_ok = bool(snap.get("ok"))
            write_failed = False
            if read_ok:
                compact = compact_title_cache_payload(project, snap)
                sig = _title_signature(compact)
                if sig != last_sig or not target.is_file():
                    if write_title_cache(project, snap, path=target) is not None:
                        writes += 1
                        last_sig = sig
                    else:
                        write_failed = True
                if auto_open:
                    mux_sig = _auto_open_mux_signature(snap, include_remote=include_remote)
                    now_mono = time.monotonic()
                    mux_changed = mux_sig != last_auto_open_mux_sig
                    title_sync_due = (
                        sig != last_auto_open_title_sig
                        and (now_mono - last_auto_open_checked_at) >= title_sync_interval
                    )
                    reprobe_due = (
                        not terminal_state["available"]
                        and (now_mono - last_auto_open_checked_at) >= title_sync_interval
                    )
                    retry_due = (
                        terminal_state["had_errors"]
                        and now_mono >= sync_next_retry_at
                    )
                    if mux_changed or title_sync_due or reprobe_due or retry_due:
                        bound_home = effective_home

                        def _default_term_caller(payload: dict[str, Any]) -> dict[str, Any]:
                            return terminal_bridge.call_resident_terminal_control(
                                payload, runtime_home=bound_home, timeout=5.0,
                            )

                        t_caller = terminal_caller if terminal_caller is not None else _default_term_caller
                        auto_opened += _sync_auto_open_tabs(
                            project,
                            snap,
                            include_remote=include_remote,
                            terminal_caller=t_caller,
                            last_open_targets=last_open_targets,
                            user_closed_targets=user_closed_targets,
                            terminal_state=terminal_state,
                        )
                        last_auto_open_checked_at = now_mono
                        last_auto_open_mux_sig = mux_sig
                        last_auto_open_title_sig = sig
                        if terminal_state["had_errors"]:
                            sync_next_retry_at = now_mono + sync_retry_backoff
                            sync_retry_backoff = min(300.0, sync_retry_backoff * 2.0)
                        else:
                            sync_retry_backoff = min(periodic_interval, 1.0)
                            sync_next_retry_at = 0.0
            last_ok = read_ok and not write_failed

            if once or (max_iterations is not None and iterations >= max_iterations):
                break

            if not read_ok:
                feed.close()
                if mirror_feed is not None:
                    mirror_feed.close()
                cached_home = None
                sleeper(reconnect_backoff, stop_event)
                reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
                continue

            if feed._sock is None:
                if not feed.connect(timeout_s=periodic_interval, stop_event=stop_event):
                    cached_home = None
                    sleeper(reconnect_backoff, stop_event)
                    reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
                    continue
            if mirror_feed is not None and mirror_feed._sock is None and time.monotonic() >= mirror_next_retry_at:
                # Best-effort remote mirror feed with independent backoff so mirror outages
                # never block local updates or spin on repeated connect failures.
                if mirror_feed.connect(timeout_s=min(periodic_interval, 2.0), stop_event=stop_event):
                    mirror_backoff = min(periodic_interval, 1.0)
                    mirror_next_retry_at = 0.0
                else:
                    mirror_next_retry_at = time.monotonic() + mirror_backoff
                    mirror_backoff = min(300.0, mirror_backoff * 2.0)

            active_feeds = [feed] + ([mirror_feed] if mirror_feed is not None and mirror_feed._sock is not None else [])
            outcome = _wait_any_feed(active_feeds, interval_s=periodic_interval, stop_event=stop_event)
            if outcome == "disconnected":
                if feed._sock is None:
                    cached_home = None
                    if mirror_feed is not None:
                        mirror_feed.close()
                    sleeper(reconnect_backoff, stop_event)
                    reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
                else:
                    # Only optional mirror_feed dropped; apply mirror-specific backoff so
                    # fast mirror disconnects never spin, while continuing to wait on local feed.
                    mirror_next_retry_at = time.monotonic() + mirror_backoff
                    mirror_backoff = min(300.0, mirror_backoff * 2.0)
                    reconnect_backoff = min(periodic_interval, 1.0)
                    local_outcome = feed.wait_for_commit_or_interval(
                        interval_s=periodic_interval, stop_event=stop_event,
                    )
                    if local_outcome == "disconnected":
                        cached_home = None
                        sleeper(reconnect_backoff, stop_event)
                        reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
            else:
                reconnect_backoff = min(periodic_interval, 1.0)
                if mirror_feed is not None and mirror_feed._sock is not None:
                    mirror_backoff = min(periodic_interval, 1.0)
    finally:
        feed.close()
        if mirror_feed is not None:
            mirror_feed.close()

    result: dict[str, Any] = {
        "ok": last_ok,
        "path": str(target),
        "writes": writes,
        "iterations": iterations,
    }
    if auto_open:
        result["auto_opened"] = auto_opened
    if write_failed:
        result["error"] = {
            "code": "write-failed",
            "message": f"failed to write title cache to {target}",
        }
    return result
