"""Reusable title-cache publisher for the WezTerm ``worktree-manager`` bridge.

Maintains a single atomic JSON snapshot cache file so WezTerm's
``update-status`` callback stays strictly cache-only (zero periodic Python
interpreter spawns) while live tab titles still track worktree state changes.
"""

from __future__ import annotations

import json
import os
import re
import select
import socket
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import harness_state, terminal_bridge

_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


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
    compact_entries: list[dict[str, str]] = []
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
            compact_entries.append({
                "origin_env_id": str(item.get("origin_env_id") or "").strip().lower(),
                "worktree_id": wt_id,
                "machine_tag": badge,
                "tab_title": tab_title,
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
        frame.get("type") == "done"
        or frame.get("done") is True
        or frame.get("event") in {"ready", "snapshot_done", "done"}
    ):
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") == "done"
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
    if frame.get("type") in {"closed", "shutdown", "unavailable"} or frame.get("event") in {"closed", "shutdown", "unavailable"}:
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") in {"closed", "shutdown", "unavailable"}
            or nested.get("event") in {"closed", "shutdown", "unavailable"}
        ):
            return True
    return False


def _is_commit_barrier(frame: dict[str, Any]) -> bool:
    if (
        frame.get("type") in {"commit", "done"}
        or frame.get("event") in {"commit", "delta", "change", "snapshot_done", "done"}
    ):
        return True
    for key in ("result", "event", "frame"):
        nested = frame.get(key)
        if isinstance(nested, dict) and (
            nested.get("type") in {"commit", "done"}
            or nested.get("event") in {"commit", "delta", "change", "snapshot_done", "done"}
        ):
            return True
    return False


class _PersistentFeedClient:
    """Keeps one ``worktrees-feed`` TCP subscription open across heartbeats and periodic refreshes."""

    def __init__(self, project: str, *, runtime_home: Path | None) -> None:
        self._project = project
        self._runtime_home = runtime_home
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

    def _read_next_frame(self, *, deadline: float, stop_event: threading.Event | None) -> tuple[str, dict[str, Any] | None]:
        """Returns ``('frame', obj)``, ``('timeout', None)``, or ``('eof', None)``."""
        sock = self._sock
        if sock is None:
            return "eof", None
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return "timeout", None
            if b"\n" not in self._buf:
                rem = min(0.5, max(0.05, deadline - time.monotonic()))
                readable, _, _ = select.select([sock], [], [], rem)
                if not readable:
                    continue
                try:
                    chunk = sock.recv(65536)
                except OSError:
                    return "eof", None
                if not chunk:
                    return "eof", None
                self._buf.extend(chunk)
                if len(self._buf) > terminal_bridge._MAX_FRAME_BYTES:
                    return "eof", None
                continue
            raw_line, _, rest = self._buf.partition(b"\n")
            self._buf = bytearray(rest)
            try:
                decoded = json.loads(raw_line.decode("utf-8"))
            except (UnicodeError, ValueError):
                return "eof", None
            if not isinstance(decoded, dict):
                return "eof", None
            return "frame", decoded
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
                    token, "worktrees-feed", {"contract_version": 1, "project": self._project},
                )
            )
            # Drain multipart initial publication through its {"type":"done"} barrier once per connection.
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
) -> dict[str, Any]:
    """Run the reusable single-process title-cache publisher for *project*."""
    target = out_path if out_path is not None else default_title_cache_path(project, home_dir=home_dir)
    reader = snapshot_reader if snapshot_reader is not None else terminal_bridge.read_warm_snapshot
    sleeper = sleep_fn if sleep_fn is not None else _bounded_sleep
    writes = 0
    iterations = 0
    last_sig: str | None = None
    last_ok = False
    write_failed = False
    periodic_interval = max(0.05, float(interval_s))
    reconnect_backoff = min(periodic_interval, 1.0)
    feed = _PersistentFeedClient(project, runtime_home=runtime_home)

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            iterations += 1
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
            last_ok = read_ok and not write_failed

            if once or (max_iterations is not None and iterations >= max_iterations):
                break

            if not read_ok:
                feed.close()
                sleeper(reconnect_backoff, stop_event)
                reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
                continue

            if feed._sock is None:
                if not feed.connect(timeout_s=periodic_interval, stop_event=stop_event):
                    sleeper(reconnect_backoff, stop_event)
                    reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
                    continue

            outcome = feed.wait_for_commit_or_interval(interval_s=periodic_interval, stop_event=stop_event)
            if outcome == "disconnected":
                sleeper(reconnect_backoff, stop_event)
                reconnect_backoff = min(300.0, reconnect_backoff * 2.0)
            else:
                reconnect_backoff = min(periodic_interval, 1.0)
    finally:
        feed.close()

    result: dict[str, Any] = {
        "ok": last_ok,
        "path": str(target),
        "writes": writes,
        "iterations": iterations,
    }
    if write_failed:
        result["error"] = {
            "code": "write-failed",
            "message": f"failed to write title cache to {target}",
        }
    return result
