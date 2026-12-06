"""Local command evidence; callers own message shaping and operation semantics."""
from __future__ import annotations

import contextvars
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from typing import Any, TextIO, cast

from agent_procutil import python_cache_permissions as permissions
from agent_procutil._daemon_instance_owner import open_private
from agent_procutil.diagnostics import safe_diagnostic_text
from single_instance_lease.operation import OperationLock, OperationLockedError

from .diagnostic_logs import MAINTENANCE_SECONDS, MAX_BYTES, DiagnosticLog

SCHEMA = "command-error.v1"
TRACE_SCHEMA = "command-trace.v1"
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\Z")
_PHASES = {"entry", "parser", "application", "child", "completion"}
_TRACE_LINKS = {"attempt_id", "resolution_id", "operation_id", "launch_id", "worktree_id"}
_CURRENT: contextvars.ContextVar[CommandErrorRecorder | None] = contextvars.ContextVar(
    "command_error_recorder", default=None,
)


def _context() -> contextvars.ContextVar[CommandErrorRecorder | None]:
    # Installed SDK and the private archive share context, not package imports.
    return cast(
        contextvars.ContextVar[CommandErrorRecorder | None],
        sys.__dict__.setdefault("_command_error_context", _CURRENT),
    )


def default_directory() -> Path:
    """Return the user-local fallback without inspecting or creating a runtime."""
    return Path.home() / ".copilot-extensions" / "logs" / "diagnostics" / "commands"


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("command evidence requires a fixed identifier")
    return value


def _prepare(directory: Path) -> None:
    missing = []
    current = directory
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        current = current.parent
    permissions.check_ancestors(current)
    permissions.check(current, ancestor=True)
    for path in reversed(missing):
        permissions.mkdir(path)
    permissions.check(directory, private=True)


@contextmanager
def _custody(path: Path, *, wait_seconds: float = 2.0) -> Iterator[None]:
    permissions.check(path.parent, private=True)
    lock = OperationLock(path)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            lock.acquire()
            break
        except OperationLockedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.005)
    try:
        active = path.parent / "command-errors.jsonl"
        try:
            fd = open_private(active, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            permissions.check_file(active)
        else:
            os.close(fd)
        yield
    finally:
        lock.release()


class CommandErrorRecorder:
    """Append explicit safe causes using existing diagnostic retention/custody.

    ``message`` is producer-shaped diagnostic text, never an arbitrary stream,
    exception representation, argument vector or request body. Redaction is
    defense in depth, not permission to supply those excluded inputs.
    """

    def __init__(
        self, command: str, source: str, *, directory: Path | None = None,
        correlation_id: str | None = None,
        lock_wait_seconds: float = 2.0, diagnostic_stream: TextIO | None = None,
    ) -> None:
        if (
            type(lock_wait_seconds) not in (int, float)
            or not math.isfinite(lock_wait_seconds) or not 0 <= lock_wait_seconds <= 2.0
        ):
            raise ValueError("command evidence lock wait must be within its two-second bound")
        self.command = _identifier(command)
        self.source = _identifier(source)
        self.directory = (directory if directory is not None else default_directory()).absolute()
        self.correlation_id = _identifier(correlation_id or uuid.uuid4().hex)
        self.lock_wait_seconds = float(lock_wait_seconds)
        self.diagnostic_stream = diagnostic_stream
        parent = current_recorder()
        self.parent_id = parent.correlation_id if parent else None
        self.last_error: str | None = None
        self._store: DiagnosticLog | None = None
        self._warned = False
        self._locks = {os.getpid(): threading.RLock()}
        self._trace_sequences: dict[int, Iterator[int]] = {}

    def _degraded(self, error: Exception) -> None:
        self.last_error = type(error).__name__
        if not self._warned:
            self._warned = True
            try:
                print(
                    f"{self.command}: command evidence unavailable ({self.last_error}); "
                    "inspect command-error discovery",
                    file=(
                        sys.stderr if self.diagnostic_stream is None else self.diagnostic_stream
                    ),
                )
            except Exception:
                pass

    def _writer(self) -> DiagnosticLog:
        if self._store is None:
            self._store = DiagnosticLog(
                "command-errors", self.directory, service=self.command,
                custody=lambda path: _custody(path, wait_seconds=self.lock_wait_seconds),
                initial_maintenance=False, create_parent=False, file_mode=0o600,
                file_opener=open_private,
                discovery_hint="inspect command-error discovery",
                diagnostic_stream=self.diagnostic_stream,
            )
        return self._store

    def _process_lock(self) -> AbstractContextManager[object]:
        pid = os.getpid()
        lock = self._locks.get(pid)
        if lock is None:
            # A fork must not wait on a lock held by a vanished parent thread.
            lock = self._locks.setdefault(pid, threading.RLock())
        return lock

    def record(
        self, code: str, message: str, *, phase: str = "application",
        exit_code: int | None = None, completeness: str = "producer-shaped",
        observed_at: float | None = None,
    ) -> bool:
        """Record one error without changing the primary result on write failure."""
        with self._process_lock():
            return self._record(
                code, message, phase=phase, exit_code=exit_code, completeness=completeness,
                observed_at=observed_at,
            )

    def _record(
        self, code: str, message: str, *, phase: str, exit_code: int | None,
        completeness: str,
        observed_at: float | None,
    ) -> bool:
        try:
            _identifier(code)
            if phase not in _PHASES or type(exit_code) not in (int, type(None)):
                raise ValueError("invalid command error phase or result")
            if completeness not in {"producer-shaped", "metadata-only", "incomplete"}:
                raise ValueError("invalid command error completeness")
            if observed_at is not None and (
                type(observed_at) not in (int, float) or not math.isfinite(observed_at)
            ):
                raise ValueError("invalid command observation time")
            timestamp = (
                datetime.now(timezone.utc) if observed_at is None
                else datetime.fromtimestamp(observed_at, timezone.utc)
            ).isoformat()
            event: dict[str, Any] = {
                "schema": SCHEMA, "ts": timestamp,
                "command": self.command, "source": self.source, "phase": phase,
                "code": code, "message": safe_diagnostic_text(message, 1600),
                "exit_code": exit_code, "correlation_id": self.correlation_id,
                "completeness": completeness, "pid": os.getpid(),
            }
            if self.parent_id:
                event["parent_id"] = self.parent_id
            return self._persist(event)
        except Exception as error:
            self._degraded(error)
            return False

    def _persist(self, event: dict[str, Any]) -> bool:
        if self._store is None:
            _prepare(self.directory)
        store = self._writer()
        store.last_error = None
        store.write_event(event)
        self.last_error = store.last_error
        return self.last_error is None

    def record_trace(
        self, event: str, code: str, message: str, *, phase: str,
        exit_code: int | None = None, elapsed_ms: float | None = None,
        links: dict[str, str] | None = None, observed_at: float | None = None,
        completeness: str = "producer-shaped",
    ) -> bool:
        """Retain an explicit producer scope, not process or backend acceptance.

        Call from an existing off-callback writer. No worker starts here; the
        same private custody and elapsed retention own errors and traces.
        Messages and links must exclude arguments, prompts and request content.
        """
        return self._record_trace(
            event, code, message, phase=phase, exit_code=exit_code,
            elapsed_ms=elapsed_ms, links=links, observed_at=observed_at,
            completeness=completeness, sequence=None,
        )

    def _record_trace(
        self, event: str, code: str, message: str, *, phase: str,
        exit_code: int | None, elapsed_ms: float | None,
        links: dict[str, str] | None, observed_at: float | None,
        completeness: str, sequence: int | None,
    ) -> bool:
        with self._process_lock():
            try:
                _identifier(code)
                if event not in {"start", "stage", "finish", "unknown"} or phase not in _PHASES:
                    raise ValueError("invalid command trace boundary")
                if type(exit_code) not in (int, type(None)):
                    raise ValueError("invalid command trace result")
                if event not in {"finish", "unknown"} and exit_code is not None:
                    raise ValueError("command trace result requires an observed outcome")
                if elapsed_ms is not None and (
                    type(elapsed_ms) not in (int, float)
                    or not math.isfinite(elapsed_ms) or elapsed_ms < 0
                ):
                    raise ValueError("invalid command trace duration")
                if observed_at is not None and (
                    type(observed_at) not in (int, float) or not math.isfinite(observed_at)
                ):
                    raise ValueError("invalid command trace time")
                if completeness not in {"producer-shaped", "metadata-only", "incomplete"}:
                    raise ValueError("invalid command trace completeness")
                if links is not None and (
                    type(links) is not dict or set(links) - _TRACE_LINKS
                ):
                    raise ValueError("invalid command trace links")
                safe_links = {key: _identifier(value) for key, value in (links or {}).items()}
                pid = os.getpid()
                if sequence is None:
                    sequence = self._reserve_trace_sequence()
                elif type(sequence) is not int or sequence < 0:
                    raise ValueError("invalid reserved command trace sequence")
                timestamp = (
                    datetime.now(timezone.utc) if observed_at is None
                    else datetime.fromtimestamp(observed_at, timezone.utc)
                ).isoformat()
                record: dict[str, Any] = {
                    "schema": TRACE_SCHEMA, "ts": timestamp,
                    "command": self.command, "source": self.source,
                    "correlation_id": self.correlation_id, "pid": pid,
                    "sequence": sequence, "event": event, "phase": phase,
                    "code": code, "message": safe_diagnostic_text(message, 1600),
                    "exit_code": exit_code, "elapsed_ms": elapsed_ms,
                    "completeness": completeness, **safe_links,
                }
                if self.parent_id:
                    record["parent_id"] = self.parent_id
                return self._persist(record)
            except Exception as error:
                self._degraded(error)
                return False

    def _reserve_trace_sequence(self) -> int:
        # Native CPython counter advances are shared by direct and queued
        # producers without waiting for a persistence-held recorder lock.
        return next(self._trace_sequences.setdefault(os.getpid(), count()))

    def maintain(self, *, force: bool = False) -> None:
        """Bound startup maintenance; explicit force requests the full history.

        A fresh recorder can maintain existing storage. Absent storage stays
        absent. Record emission and read-only discovery never call this method.
        """
        with self._process_lock():
            self._maintain(force=force)

    def _maintain(self, *, force: bool) -> None:
        try:
            if not os.path.lexists(self.directory):
                return
            permissions.check_ancestors(self.directory)
            permissions.check(self.directory, private=True)
            marker = self.directory / ".command-errors-maintenance"
            now = time.time()

            def due() -> bool:
                try:
                    permissions.check_file(marker)
                    elapsed = now - marker.stat().st_mtime
                    return elapsed >= MAINTENANCE_SECONDS or elapsed < -MAINTENANCE_SECONDS
                except FileNotFoundError:
                    return True

            if not force and not due():
                return
            with _custody(
                self.directory / ".command-errors.lock", wait_seconds=self.lock_wait_seconds,
            ):
                if not force and not due():
                    return
                if marker.exists():
                    permissions.check_file(marker)
                fd = open_private(marker, os.O_CREAT | os.O_RDWR)
                try:
                    previous = os.read(fd, 128).decode("ascii", errors="replace")
                    os.utime(marker, None)
                    selected = None if force else self._maintenance_path(previous)
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.ftruncate(fd, 0)
                    if selected is not None:
                        os.write(fd, selected.name.encode("ascii"))
                finally:
                    os.close(fd)
            store = self._writer()
            if force:
                store.maintain(force=True)
            elif selected is not None:
                store.maintain_path(selected, max_bytes=MAX_BYTES + 65536)
            self.last_error = store.last_error
        except Exception as error:
            self._degraded(error)

    def _maintenance_path(self, previous: str) -> Path | None:
        pattern = re.compile(r"command-errors(?:\.\d{8}T\d{12}Z-[0-9a-f]{32})?\.jsonl")
        names = []
        with os.scandir(self.directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 256:
                    raise OverflowError("command maintenance inventory exceeds budget")
                if pattern.fullmatch(entry.name):
                    names.append(entry.name)
        if not names:
            return None
        names.sort()
        return self.directory / next((name for name in names if name > previous), names[0])

    @contextmanager
    def activate(self) -> Iterator[CommandErrorRecorder]:
        """Make explicit producer reports available inside this invocation."""
        context = _context()
        token = context.set(self)
        try:
            yield self
        finally:
            context.reset(token)


def current_recorder() -> CommandErrorRecorder | None:
    """Return only the current in-process invocation, without discovery."""
    return _context().get() or cast(
        CommandErrorRecorder | None, getattr(sys, "_command_error_recorder", None),
    )


def recent_errors(
    directory: Path | None = None, *, limit: int = 20, max_bytes: int = 262144,
    max_files: int = 16,
) -> dict[str, Any]:
    """Read bounded tails and inventory without creating storage or taking locks."""
    return _recent(directory, limit=limit, max_bytes=max_bytes, max_files=max_files)


def recent_traces(
    directory: Path | None = None, *, limit: int = 20, max_bytes: int = 262144,
    max_files: int = 16, command: str | None = None, correlation_id: str | None = None,
    attempt_id: str | None = None, launch_id: str | None = None,
) -> dict[str, Any]:
    """Inspect opted-in traces; missing terminal evidence never implies success."""
    filters = {
        key: _identifier(value) for key, value in (
            ("command", command), ("correlation_id", correlation_id),
            ("attempt_id", attempt_id), ("launch_id", launch_id),
        ) if value is not None
    }
    return _recent(
        directory, limit=limit, max_bytes=max_bytes, max_files=max_files,
        trace_filters=filters,
    )


def _recent(
    directory: Path | None, *, limit: int, max_bytes: int, max_files: int,
    trace_filters: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not 1 <= limit <= 1000 or not 1 <= max_files <= 128 or not 1 <= max_bytes <= 4194304:
        raise ValueError("command discovery bounds exceeded")
    tracing = trace_filters is not None
    schema = TRACE_SCHEMA if tracing else SCHEMA
    directory = (directory if directory is not None else default_directory()).absolute()
    result: dict[str, Any] = {
        "schema": "command-trace-discovery.v1" if tracing else "command-error-discovery.v1",
        "directory": str(directory),
        "exists": False, "records": [], "truncated": False, "unavailable": [],
        "write_health": "unknown-from-discovery",
    }
    if tracing:
        result.update(
            trace_schema=TRACE_SCHEMA, coverage="explicit-producer-scopes",
            missing_completion="unknown", filters=trace_filters,
        )
    if not os.path.lexists(directory):
        return result
    try:
        permissions.check_ancestors(directory)
        permissions.check(directory, private=True)
        result["exists"] = True
        active = directory / "command-errors.jsonl"
        paths = [active] if os.path.lexists(active) else []
        pattern = re.compile(r"command-errors(?:\.\d{8}T\d{12}Z-[0-9a-f]{32})?\.jsonl\Z")
        # Bound inventory work as well as result size.
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 256:
                    result["truncated"] = True
                    # Do not present an arbitrary prefix as the newest archives.
                    paths = [active] if os.path.lexists(active) else []
                    result["unavailable"].append({"reason": "archive-inventory-truncated"})
                    break
                if entry.name != active.name and pattern.fullmatch(entry.name):
                    paths.append(Path(entry.path))
        paths.sort(key=lambda path: (path == active, path.name), reverse=True)
        result["truncated"] |= len(paths) > max_files
        remaining = max_bytes
        records = []
        lines_read = 0
        for path in paths[:max_files]:
            if not remaining:
                result["truncated"] = True
                break
            try:
                permissions.check_file(path)
                with path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size
                    take = min(size, remaining)
                    stream.seek(size - take)
                    data = stream.read(take)
                remaining -= take
                if take < size:
                    result["truncated"] = True
                    data = data.partition(b"\n")[2]
                for line in reversed(data.splitlines()):
                    lines_read += 1
                    if lines_read > 4096:
                        result["truncated"] = True
                        break
                    try:
                        event = json.loads(line)
                        if event.get("schema") == schema and all(
                            event.get(key) == value for key, value in (trace_filters or {}).items()
                        ):
                            records.append(event)
                    except (ValueError, AttributeError):
                        result["unavailable"].append({"file": path.name, "reason": "invalid-record"})
            except Exception as error:
                result["unavailable"].append({"file": path.name, "reason": type(error).__name__})
            if lines_read > 4096:
                break
        records.sort(key=lambda event: str(event.get("ts", "")), reverse=True)
        result["truncated"] |= len(records) > limit
        result["records"] = records[:limit]
    except Exception as error:
        result["unavailable"].append({"reason": type(error).__name__})
    return result
