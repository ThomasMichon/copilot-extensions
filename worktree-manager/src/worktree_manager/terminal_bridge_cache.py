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


def _title_signature(snapshot: dict[str, Any]) -> str:
    entries = snapshot.get("entries")
    compact: list[tuple[str, str, str]] = []
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict):
                compact.append((
                    str(item.get("origin_env_id") or ""),
                    str(item.get("worktree_id") or ""),
                    str(item.get("tab_title") or ""),
                ))
    return json.dumps(compact, separators=(",", ":"), ensure_ascii=False)


def write_title_cache(
    project: str,
    snapshot: dict[str, Any],
    *,
    path: Path | None = None,
    home_dir: Path | None = None,
) -> Path | None:
    """Atomically write *snapshot* to the title-cache JSON file; best-effort on IO errors."""
    target = path if path is not None else default_title_cache_path(project, home_dir=home_dir)
    payload = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False)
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


def _wait_for_monitor_change(
    project: str,
    *,
    runtime_home: Path | None,
    timeout_s: float,
    stop_event: threading.Event | None,
) -> bool:
    """Wait for a push delta on ``worktrees-feed`` for *project*; return False on rejection/EOF."""
    from zdd import routing

    root = runtime_home if runtime_home is not None else terminal_bridge._default_runtime_home()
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
        deadline = time.monotonic() + max(0.2, float(timeout_s))
        with socket.create_connection((endpoint.client_host, endpoint.port), timeout=0.5) as sock:
            sock.sendall(
                terminal_bridge._request_bytes(
                    token, "worktrees-feed", {"contract_version": 1, "project": project},
                )
            )
            # Drain multipart initial publication through its done barrier before waiting for deltas.
            initial_complete = False
            buf = bytearray()
            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    return False
                if b"\n" not in buf:
                    rem = min(0.5, max(0.05, deadline - time.monotonic()))
                    readable, _, _ = select.select([sock], [], [], rem)
                    if not readable:
                        continue
                    chunk = sock.recv(65536)
                    if not chunk:
                        return False
                    buf.extend(chunk)
                    if len(buf) > terminal_bridge._MAX_FRAME_BYTES:
                        return False
                    continue
                raw_line, _, rest = buf.partition(b"\n")
                buf = bytearray(rest)
                try:
                    decoded = json.loads(raw_line.decode("utf-8"))
                except (UnicodeError, ValueError):
                    return False
                if not isinstance(decoded, dict) or _is_feed_error(decoded):
                    return False
                if not initial_complete:
                    if _is_initial_done(decoded):
                        initial_complete = True
                    continue
                return True
    except Exception:
        return False
    return False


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
    base_interval = max(0.05, float(interval_s))
    backoff = base_interval

    while True:
        if stop_event is not None and stop_event.is_set():
            break
        iterations += 1
        snap = reader(project, runtime_home=runtime_home)
        last_ok = bool(snap.get("ok"))
        if last_ok:
            sig = _title_signature(snap)
            if sig != last_sig:
                if write_title_cache(project, snap, path=target) is not None:
                    writes += 1
                    last_sig = sig
        else:
            backoff = min(300.0, backoff * 2.0)

        if once or (max_iterations is not None and iterations >= max_iterations):
            break
        if last_ok:
            got_delta = _wait_for_monitor_change(
                project,
                runtime_home=runtime_home,
                timeout_s=backoff,
                stop_event=stop_event,
            )
            if got_delta:
                backoff = base_interval
            else:
                # Subscription rejected, EOF, or unavailable: back off instead of tight-looping.
                sleeper(backoff, stop_event)
                backoff = min(300.0, backoff * 2.0)
        else:
            sleeper(backoff, stop_event)

    return {
        "ok": last_ok,
        "path": str(target),
        "writes": writes,
        "iterations": iterations,
    }
