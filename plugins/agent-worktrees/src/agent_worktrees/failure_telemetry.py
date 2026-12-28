"""Content-free failure telemetry helpers for agent-worktrees CLI and daemon paths.

Records use only the closed ``worktrees.lifecycle.v2`` enum vocabulary validated
through ``process_telemetry.stage_projection``. Names, paths, repositories,
branches, URLs, command lines, and raw error text are never admitted.

Local retained emission is strictly opt-in via ``<install dir>/telemetry.json``
containing ``{"retained_spool": {"directory": "<absolute-dir>"}}`` with a
preprovisioned non-symlink ``retained/`` directory. All writes are fail-open and
bounded so telemetry never alters product behavior or exit codes.
"""

from __future__ import annotations

import json
import threading
import time
from contextvars import ContextVar, Token
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from process_telemetry.buffer import BufferedSink

SOURCE = "agent-worktrees"
SOURCE_SCHEMA_V2 = "worktrees.lifecycle.v2"
CONFIG_FILENAME = "telemetry.json"
RETAINED_FILENAME = "agent-worktrees-telemetry.jsonl"
_MAX_RETAINED_FILE_BYTES = 16 * 1024 * 1024
_DEFAULT_DAEMON_COOLDOWN_S = 60.0
_DAEMON_CONFIG_REFRESH_S = 60.0

V1_STAGES: frozenset[str] = frozenset({
    "account_resolution", "claim", "lease", "worktree_create", "session_bind",
})
V2_EXTRA_STAGES: frozenset[str] = frozenset({
    "worktree_resume", "worktree_init", "worktree_update",
    "worktree_rollback", "marketplace_reconcile", "roster_publish",
})
V1_FAILURE_REASONS: frozenset[str] = frozenset({
    "interrupted", "other", "claim_busy", "lease_conflict",
    "snapshot_timeout", "account_unresolved",
})
V2_EXTRA_FAILURE_REASONS: frozenset[str] = frozenset({
    "native_seed_timeout", "setup_script_failed", "git_index_lock",
    "rollback_journal_error", "marketplace_fetch_failed", "lock_busy",
    "project_cleanup_pending", "update_failed",
})
V2_FAILURE_REASONS: frozenset[str] = V1_FAILURE_REASONS | V2_EXTRA_FAILURE_REASONS

_recorded_failure_reason: ContextVar[str | None] = ContextVar(
    "aw_telemetry_failure_reason", default=None,
)
_daemon_lock = threading.Lock()
_daemon_last_emitted: dict[tuple[str, str], float] = {}
_daemon_writer: BufferedSink | None = None
_daemon_writer_config: Path | None = None
_daemon_writer_target: Path | None = None
_daemon_writer_checked_at: float | None = None
_cli_inflight_lock = threading.Lock()
_cli_inflight_thread: threading.Thread | None = None
_DEFAULT_CLI_TIMEOUT_S = 0.25


def note_failure_reason(reason: str) -> str | None:
    """Record a closed v2 failure reason for the active invocation."""
    if reason not in V2_FAILURE_REASONS:
        return None
    current = _recorded_failure_reason.get()
    if current is None or reason != "other":
        _recorded_failure_reason.set(reason)
    return reason


def current_failure_reason() -> str | None:
    """Return the active invocation's closed failure reason, if any."""
    return _recorded_failure_reason.get()


def reset_failure_reason() -> Token[str | None]:
    """Start a clean failure-reason context for one instrumented invocation."""
    return _recorded_failure_reason.set(None)


def restore_failure_reason(token: Token[str | None]) -> None:
    """Restore the prior failure-reason context."""
    _recorded_failure_reason.reset(token)


def _retained_spool_target(config_path: Path | None = None) -> Path | None:
    """Resolve the preprovisioned retained spool path, or None when unconfigured."""
    try:
        if config_path is None:
            from .config import install_dir

            config_path = install_dir() / CONFIG_FILENAME
        if config_path.is_symlink() or not config_path.is_file():
            return None
        with config_path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return None
        data = json.loads(raw.decode("utf-8"))
        if type(data) is not dict or "retained_spool" not in data:
            return None
        from process_telemetry.configured_spool import retained_directory

        directory = retained_directory(data)
        if str(directory).startswith(("\\\\", "//")):
            return None
        namespace = directory / "retained"
        if namespace.is_symlink() or not namespace.is_dir():
            return None
        target = namespace / RETAINED_FILENAME
        if target.is_symlink() or (target.exists() and not target.is_file()):
            return None
        return target
    except Exception:
        return None


def _append_projected_to_target(
    target: Path, event: dict[str, Any], *, ts_ms: int | None = None,
) -> bool:
    try:
        if target.is_symlink() or (target.exists() and not target.is_file()):
            return False
        if target.exists() and target.stat().st_size >= _MAX_RETAINED_FILE_BYTES:
            return False
        from process_telemetry.append import append_bytes
        from process_telemetry.stage_projection import for_schema

        offered, project = for_schema(SOURCE_SCHEMA_V2)
        projected = project(offered(event))
        record: dict[str, Any] = {
            "ts": int(time.time() * 1000) if ts_ms is None else int(ts_ms),
            "source": SOURCE,
            "source_schema": SOURCE_SCHEMA_V2,
            **projected,
        }
        line = json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
        append_bytes(target, line.encode("utf-8"))
        return True
    except Exception:
        return False


def emit_retained_event(
    event: dict[str, Any],
    *,
    config_path: Path | None = None,
    ts_ms: int | None = None,
    timeout_seconds: float = _DEFAULT_CLI_TIMEOUT_S,
) -> bool:
    """Validate and append one closed ``worktrees.lifecycle.v2`` event with bounded latency; fail open."""
    global _cli_inflight_thread
    result = [False]

    def _run() -> None:
        try:
            target = _retained_spool_target(config_path)
            if target is not None:
                result[0] = _append_projected_to_target(target, event, ts_ms=ts_ms)
        except Exception:
            result[0] = False

    try:
        with _cli_inflight_lock:
            if _cli_inflight_thread is not None and _cli_inflight_thread.is_alive():
                return False
            worker = threading.Thread(target=_run, name="aw-failure-telemetry", daemon=True)
            _cli_inflight_thread = worker
            worker.start()
        worker.join(timeout=max(0.0, timeout_seconds))
        if worker.is_alive():
            return False
        with _cli_inflight_lock:
            if _cli_inflight_thread is worker:
                _cli_inflight_thread = None
        return result[0]
    except Exception:
        return False


def _drain_and_close_writer(writer: BufferedSink, timeout: float = 0.25) -> None:
    try:
        writer.drain(min(0.25, max(0.0, timeout)))
    except Exception:
        pass
    writer.close()
    writer.join(timeout=max(0.0, min(5.0, timeout)))


def init_daemon_writer(
    config_path: Path | None = None,
    *,
    refresh_seconds: float = _DAEMON_CONFIG_REFRESH_S,
) -> BufferedSink | None:
    """Initialize the owned bounded daemon writer off the sweep thread.

    Starts a background ``BufferedSink`` only when retained telemetry is
    explicitly opted in via ``telemetry.json``. Subsequent configuration checks
    run exclusively on the background worker thread, never on the caller's sweep.
    """
    global _daemon_writer, _daemon_writer_config, _daemon_writer_target, _daemon_writer_checked_at
    target = _retained_spool_target(config_path)
    stale_writer: BufferedSink | None = None
    with _daemon_lock:
        if _daemon_writer is not None and not _daemon_writer.closed:
            stale_writer = _daemon_writer
        _daemon_writer = None
        _daemon_writer_config = config_path
        _daemon_writer_target = target
        _daemon_writer_checked_at = time.monotonic()
        if target is not None:
            try:
                from process_telemetry.buffer import BufferedSink

                state: dict[str, Any] = {"target": target, "checked_at": time.monotonic()}

                def _sink(event: dict[str, Any]) -> None:
                    now_worker = time.monotonic()
                    if (now_worker - float(state["checked_at"])) >= refresh_seconds:
                        state["target"] = _retained_spool_target(config_path)
                        state["checked_at"] = now_worker
                    current_target: Path | None = state["target"]
                    if current_target is not None:
                        _append_projected_to_target(current_target, event)

                writer = BufferedSink(_sink, capacity=32, batch_size=8, max_bytes=4096)
                writer.start()
                _daemon_writer = writer
            except Exception:
                _daemon_writer = None
        active = _daemon_writer
    if stale_writer is not None:
        _drain_and_close_writer(stale_writer, timeout=0.25)
    return active


def emit_daemon_failure(
    stage: str,
    reason: str,
    *,
    outcome: str = "failure",
    cooldown_seconds: float = _DEFAULT_DAEMON_COOLDOWN_S,
    monotonic: Any = None,
) -> bool:
    """Enqueue one rate-limited daemon failure with zero filesystem I/O on the sweep thread."""
    if stage not in (V1_STAGES | V2_EXTRA_STAGES) or reason not in V2_FAILURE_REASONS:
        return False
    now = time.monotonic() if monotonic is None else float(monotonic())
    key = (stage, reason)
    with _daemon_lock:
        writer = _daemon_writer
        if writer is None or writer.closed:
            return False
        last = _daemon_last_emitted.get(key)
        if last is not None and (now - last) < cooldown_seconds:
            return False
        try:
            if writer.offer({
                "kind": "stage", "stage": stage, "outcome": outcome,
                "reason": reason, "attempt": 1,
            }) != "accepted":
                return False
        except Exception:
            return False
        _daemon_last_emitted[key] = now
    return True


def flush_daemon_writer(timeout: float = 2.0) -> None:
    """Drain, close, and join the owned daemon writer (intended for shutdown/tests)."""
    global _daemon_writer, _daemon_writer_config, _daemon_writer_target, _daemon_writer_checked_at
    with _daemon_lock:
        writer = _daemon_writer
        _daemon_writer = None
        _daemon_writer_config = None
        _daemon_writer_target = None
        _daemon_writer_checked_at = None
    if writer is not None:
        _drain_and_close_writer(writer, timeout=timeout)


def clear_daemon_cooldowns() -> None:
    """Reset in-process daemon cooldowns (intended for tests)."""
    flush_daemon_writer(timeout=2.0)
    with _daemon_lock:
        _daemon_last_emitted.clear()
