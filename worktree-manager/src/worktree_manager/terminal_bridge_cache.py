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

from agent_procutil.daemon_instances import admit_daemon_instance

from . import harness_state, mux_daemon_process, terminal_bridge, terminal_bridge_sync

DEFAULT_CLOSE_COOLDOWN_S = terminal_bridge_sync.DEFAULT_CLOSE_COOLDOWN_S
_auto_open_mux_signature = terminal_bridge_sync.auto_open_mux_signature
_sync_auto_open_tabs = terminal_bridge_sync.sync_auto_open_tabs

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
    # Keep operation-key generation DB shared across footprints so mixed-version
    # Manager clients calling the same terminal service never diverge generations.
    base = (
        Path(override).expanduser()
        if override
        else (harness_state.home() / ".worktree-manager")  # footprint-path: allow shared-operation-key-gen-db
    )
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
    base = (
        Path(override).expanduser()
        if override
        else (home_dir or harness_state.home()) / ".worktree-manager"  # footprint-path: allow wezterm-lua-reader-compat
    )
    return base / "terminal-bridge-cache" / f"{safe_project}.json"


def compact_title_cache_payload(project: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Project a full snapshot into a compact title + sort-rank cache document for Lua."""
    raw_entries = snapshot.get("entries")
    valid_entries = [
        item for item in raw_entries
        if isinstance(item, dict)
        and str(item.get("worktree_id") or "").strip()
        and str(item.get("tab_title") or "").strip()
    ] if isinstance(raw_entries, list) else []
    valid_entries.sort(key=terminal_bridge.agent_sort_key)
    compact_entries: list[dict[str, Any]] = []
    for rank, item in enumerate(valid_entries, start=1):
        wt_id = str(item.get("worktree_id") or "").strip()
        tab_title = str(item.get("tab_title") or "").strip()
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
            "interface": str(item.get("interface") or "cli").strip().lower(),
            "sort_rank": rank,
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
    close_cooldown_s: float = DEFAULT_CLOSE_COOLDOWN_S,
    pane_probe_interval_s: float | None = None,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    upgrade_check_interval_s: float = 15.0,
    upgrade_checker: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Run the reusable single-process title-cache publisher (and optional reactive tab auto-opener)."""
    from . import runtime_identity, watch_cache_cutover

    target = out_path if out_path is not None else default_title_cache_path(project, home_dir=home_dir)
    reader = snapshot_reader if snapshot_reader is not None else terminal_bridge.read_warm_snapshot
    sleeper = sleep_fn if sleep_fn is not None else _bounded_sleep
    writes = 0
    auto_opened = 0
    iterations = 0
    last_sig: str | None = None
    last_ok = False
    write_failed = False
    cutover_outcome: dict[str, Any] | None = None
    periodic_interval = max(0.05, float(interval_s))
    reconnect_backoff = min(periodic_interval, 1.0)
    mirror_backoff = min(periodic_interval, 1.0)
    mirror_next_retry_at = 0.0
    cache_default_home = runtime_home is None and snapshot_reader is None
    cached_home: Path | None = None
    last_open_targets: dict[tuple[str, str], bool] = {}
    user_closed_targets: dict[tuple[str, str], Any] = {}
    last_auto_open_mux_sig: str | None = None
    last_auto_open_title_sig: str | None = None
    last_auto_open_checked_at = 0.0
    terminal_state: dict[str, Any] = {
        "available": True, "had_errors": False, "next_cooldown_expiry": None,
    }
    sync_retry_backoff = min(periodic_interval, 1.0)
    sync_next_retry_at = 0.0
    title_sync_interval = max(30.0, periodic_interval)
    pane_probe_interval = (
        max(0.05, float(pane_probe_interval_s))
        if pane_probe_interval_s is not None
        else max(30.0, periodic_interval)
    )
    upgrade_interval = max(0.05, float(upgrade_check_interval_s))
    next_upgrade_check_at = 0.0
    upgrade_backoff = upgrade_interval
    effective_upgrade_checker: Callable[[], dict[str, Any] | None] | None = upgrade_checker
    ready_marker_publisher: Callable[[], None] | None = None
    ready_marker_published = False
    resolved_out_path = target.expanduser().resolve()
    auto_open_state_ref: tuple[Path, str] | None = None
    current_slot = runtime_identity.running_slot() if (not once and max_iterations is None) else None
    if current_slot is not None:
        manager_root = current_slot.parent.parent
        marker_key = watch_cache_cutover.watch_cache_key(project, resolved_out_path)
        auto_open_state_ref = (manager_root, marker_key)
        if auto_open:
            restored_open, restored_closed = watch_cache_cutover.load_auto_open_state(
                manager_root, marker_key, close_cooldown_s=close_cooldown_s,
            )
            last_open_targets.update(restored_open)
            user_closed_targets.update(restored_closed)
    if effective_upgrade_checker is None and current_slot is not None:
        from .self_install import current_version

        manager_root = current_slot.parent.parent
        slot_name = current_slot.name
        explicit_prev = os.environ.pop(watch_cache_cutover.ACTIVATING_FROM_ENV_VAR, "").strip()
        pending_activation_prev: list[str | None] = [
            explicit_prev if explicit_prev and explicit_prev != slot_name else None
        ]
        pending_activation_deadline: float | None = (
            time.monotonic() + max(0.0, float(watch_cache_cutover.DEFAULT_ACTIVATION_GRACE_S))
            if pending_activation_prev[0] is not None
            else None
        )
        watch_args = watch_cache_cutover.build_watch_cache_args(
            project=project,
            out_path=resolved_out_path,
            interval_s=interval_s,
            auto_open=auto_open,
            include_remote=include_remote,
            close_cooldown_s=close_cooldown_s,
        )
        marker_key = watch_cache_cutover.watch_cache_key(project, resolved_out_path)
        raw_aw_home = os.environ.get("AGENT_WORKTREES_HOME", "").strip()
        source_aw_home = (
            str(runtime_home.expanduser().resolve())
            if runtime_home is not None
            else (str(Path(raw_aw_home).expanduser().resolve()) if raw_aw_home else "")
        )

        def _publish_ready_marker(
            r: Path = manager_root,
            k: str = marker_key,
            v: str = slot_name,
            a: list[str] = watch_args,
            out_p: Path = resolved_out_path,
            aw_home: str = source_aw_home,
        ) -> None:
            watch_cache_cutover.record_watch_cache_marker(
                r,
                k,
                pid=os.getpid(),
                version=v,
                watch_args=a,
                out_path=out_p,
                agent_worktrees_home=aw_home,
                ready=True,
            )

        def _default_upgrade_checker(
            r: Path = manager_root,
            v: str = slot_name,
            a: list[str] = watch_args,
            out_p: Path = resolved_out_path,
            aw_home: str = source_aw_home,
            pending_prev: list[str | None] = pending_activation_prev,
            pending_deadline: float | None = pending_activation_deadline,
        ) -> dict[str, Any] | None:
            cur_sel = current_version(r)
            if cur_sel == v or (
                pending_deadline is not None and time.monotonic() >= pending_deadline
            ):
                pending_prev[0] = None
            return watch_cache_cutover.maybe_cutover_self(
                root=r,
                running_version=v,
                project=project,
                out_path=out_p,
                watch_args=a,
                agent_worktrees_home=aw_home,
                pending_activation_prev=pending_prev[0],
                pending_activation_deadline=pending_deadline,
            )

        ready_marker_publisher = _publish_ready_marker
        effective_upgrade_checker = _default_upgrade_checker
        next_upgrade_check_at = time.monotonic() + upgrade_interval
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
                    next_cd = terminal_state.get("next_cooldown_expiry")
                    cooldown_due = isinstance(next_cd, (int, float)) and now_mono >= next_cd
                    pane_probe_due = (
                        bool(terminal_state["available"])
                        and bool(last_open_targets)
                        and (now_mono - last_auto_open_checked_at) >= pane_probe_interval
                    )
                    if mux_changed or title_sync_due or reprobe_due or retry_due or cooldown_due or pane_probe_due:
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
                            close_cooldown_s=close_cooldown_s,
                        )
                        if auto_open_state_ref is not None:
                            watch_cache_cutover.save_auto_open_state(
                                auto_open_state_ref[0],
                                auto_open_state_ref[1],
                                last_open_targets=last_open_targets,
                                user_closed_targets=user_closed_targets,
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

            if last_ok and not ready_marker_published and ready_marker_publisher is not None:
                ready_marker_publisher()
                ready_marker_published = True

            if once or (max_iterations is not None and iterations >= max_iterations):
                break

            if effective_upgrade_checker is not None:
                now_upg = time.monotonic()
                if now_upg >= next_upgrade_check_at:
                    try:
                        cutover_outcome = effective_upgrade_checker()
                    except Exception:
                        cutover_outcome = None
                        next_upgrade_check_at = now_upg + upgrade_backoff
                        upgrade_backoff = min(300.0, upgrade_backoff * 2.0)
                    else:
                        if cutover_outcome is not None:
                            last_ok = True
                            break
                        upgrade_backoff = upgrade_interval
                        next_upgrade_check_at = now_upg + upgrade_interval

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
            wait_interval = periodic_interval
            next_cd_wait = terminal_state.get("next_cooldown_expiry")
            if isinstance(next_cd_wait, (int, float)):
                rem_cd = max(0.05, next_cd_wait - time.monotonic())
                wait_interval = min(wait_interval, rem_cd)
            outcome = _wait_any_feed(active_feeds, interval_s=wait_interval, stop_event=stop_event)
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
    if cutover_outcome is not None:
        result["cutover"] = cutover_outcome
    if write_failed:
        result["error"] = {
            "code": "write-failed",
            "message": f"failed to write title cache to {target}",
        }
    return result


def run_watch_cache_resident(
    project: str,
    *,
    out_path: Path | None = None,
    interval_s: float = 5.0,
    auto_open: bool = False,
    include_remote: bool = False,
    close_cooldown_s: float = DEFAULT_CLOSE_COOLDOWN_S,
) -> dict[str, Any]:
    """Admitted resident entrypoint for ``worktree-manager terminal watch-cache``."""
    with admit_daemon_instance(
        "worktree-manager-watch-cache",
        source=Path(__file__).resolve(),
        runtime_root=mux_daemon_process.selected_root(None),
        purpose="production",
    ):
        return watch_title_cache(
            project,
            out_path=out_path,
            interval_s=interval_s,
            once=False,
            auto_open=auto_open,
            include_remote=include_remote,
            close_cooldown_s=close_cooldown_s,
        )
