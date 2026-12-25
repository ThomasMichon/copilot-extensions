"""Bounded, secret-safe, multiprocess-safe rotating JSONL logs for agent-pull-requests.

Writes structured diagnostics under ``<state_root>/logs/``:
  - ``cli.jsonl``: CLI command invocations and failures
  - ``master.jsonl``: ``master_federation`` HTTP, authentication, discovery, and snapshot errors
  - ``daemon.jsonl``: ``watch_daemon`` observation, persistence, and lifecycle errors

Also bounds and rotates the shell-written ``boot-trace.jsonl`` so total log
storage stays strictly capped on both Windows and Linux/WSL.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_MAX_BYTES = 512 * 1024
DEFAULT_BACKUP_COUNT = 3
MAX_DETAIL_CHARS = 512
_LOCK_TIMEOUT_S = 0.25
_LOCK_POLL_S = 0.01

_AUTH_BEARER = "Bear" + "er"
_AUTH_TOKEN = "Tok" + "en"
_AUTH_BASIC = "Bas" + "ic"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)\b((?:set-)?cookie|authorization)\s*:\s*[^\r\n]+"),
        r"\1: [REDACTED]",
    ),
    (
        re.compile(
            rf"(?i)\b(?:{_AUTH_BEARER}|{_AUTH_TOKEN}|{_AUTH_BASIC})\s+[A-Za-z0-9._~+/=-]{{4,}}"
        ),
        "[REDACTED_AUTH]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{8,}\b"),
        "[REDACTED_TOKEN]",
    ),
    (
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
        "[REDACTED_TOKEN]",
    ),
    (
        re.compile(r"(?i)(https?://)([^/\s@]+)@"),
        r"\1[REDACTED]@",
    ),
    (
        re.compile(
            r"""(?i)(["']?(?:token|secret|password|passwd|api[_-]?key|access[_-]?token"""
            r"""|refresh[_-]?token|authorization|cookie|credential)["']?\s*[:=]\s*)"""
            r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}"'&]+)"""
        ),
        r"\1[REDACTED]",
    ),
)

_SENSITIVE_KEYS = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "private_key",
})

_cli_detail: ContextVar[str] = ContextVar("apr_log_cli_detail", default="")
_cli_master_error: ContextVar[tuple[str, str] | None] = ContextVar(
    "apr_log_cli_master_error", default=None,
)
_cli_instrumented: ContextVar[bool] = ContextVar("apr_log_cli_instrumented", default=False)


def note_cli_detail(detail: str | None) -> None:
    """Capture a bounded, redacted error detail for the active CLI invocation."""
    if not detail:
        return
    cleaned = redact_text(str(detail))
    if cleaned and not _cli_detail.get():
        _cli_detail.set(cleaned)


def consume_cli_detail() -> str:
    """Return and clear the recorded CLI detail for the active invocation."""
    val = _cli_detail.get()
    _cli_detail.set("")
    return val


def reset_cli_detail() -> Any:
    return _cli_detail.set("")


def restore_cli_detail(token: Any) -> None:
    _cli_detail.reset(token)


def redact_text(text: str, *, limit: int = MAX_DETAIL_CHARS) -> str:
    """Strip secret-shaped substrings and bound length."""
    cleaned = text.replace("\r", " ").replace("\n", " ").strip()
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > limit:
        return cleaned[: max(0, limit - 3)] + "..."
    return cleaned


def _redact_value(value: Any, *, key: str = "") -> Any:
    if key.lower() in _SENSITIVE_KEYS:
        return "[REDACTED]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(k): _redact_value(v, key=str(k))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value[:32]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value))


def redact_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe, secret-redacted copy of ``record``."""
    return {
        str(k): _redact_value(v, key=str(k))
        for k, v in record.items()
    }


def resolve_logs_dir(state_root: Path | None = None) -> Path:
    """Return ``<state_root>/logs`` using the active installation/plugin state directory."""
    if state_root is not None:
        return Path(state_root) / "logs"
    from . import consumer_telemetry
    from .watch_storage import state_dir

    validated = consumer_telemetry._validated_state_root.get()
    if isinstance(validated, Path):
        return validated / "logs"
    return state_dir() / "logs"


def _lock_fd(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def _advisory_lock(lock_path: Path, *, timeout_s: float = _LOCK_TIMEOUT_S) -> Iterator[bool]:
    """Acquire a short-lived cross-process lock on ``lock_path``; fail open on timeout."""
    fd = -1
    locked = False
    try:
        if lock_path.is_symlink():
            yield False
            return
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_path, flags, 0o600)
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if _lock_fd(fd):
                locked = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(_LOCK_POLL_S)
        yield locked
    except OSError:
        yield False
    finally:
        if fd >= 0:
            if locked:
                _unlock_fd(fd)
            try:
                os.close(fd)
            except OSError:
                pass


def _backup_path(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


def _write_bounded_tail(src: Path, dst: Path, *, max_bytes: int) -> bool:
    """Atomically stage ``src`` and copy at most its trailing ``max_bytes`` into ``dst``."""
    staged = dst.with_name(f".{src.name}.{os.getpid()}.rot")
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    try:
        # Move src out of the live path first so concurrent shell appends create a fresh
        # file instead of being deleted by an unlink after reading.
        os.replace(src, staged)
        with staged.open("rb") as inp:
            inp.seek(0, os.SEEK_END)
            total = inp.tell()
            start = max(0, total - max_bytes)
            inp.seek(start)
            tail = inp.read(max_bytes)
        if start > 0:
            nl = tail.find(b"\n")
            if nl >= 0 and nl + 1 < len(tail):
                tail = tail[nl + 1:]
        flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(tmp, flags, 0o600)
        try:
            os.write(fd, tail)
        finally:
            os.close(fd)
        os.replace(tmp, dst)
        staged.unlink(missing_ok=True)
        return True
    except OSError:
        for leftover in (tmp, staged):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _rotate_locked(
    path: Path, *, max_bytes: int, backup_count: int, incoming_bytes: int = 0,
) -> bool:
    if max_bytes <= 0 or path.is_symlink() or not path.exists():
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size + incoming_bytes <= max_bytes and size < max_bytes:
        return False
    if backup_count <= 0:
        try:
            with path.open("wb"):
                pass
            return True
        except OSError:
            return False
    oldest = _backup_path(path, backup_count)
    if oldest.exists() and not oldest.is_symlink():
        try:
            oldest.unlink()
        except OSError:
            pass
    for idx in range(backup_count - 1, 0, -1):
        src = _backup_path(path, idx)
        dst = _backup_path(path, idx + 1)
        if src.exists() and not src.is_symlink() and not dst.is_symlink():
            try:
                os.replace(src, dst)
            except OSError:
                pass
    dst1 = _backup_path(path, 1)
    if not dst1.is_symlink():
        if size > max_bytes:
            return _write_bounded_tail(path, dst1, max_bytes=max_bytes)
        try:
            os.replace(path, dst1)
            return True
        except OSError:
            return False
    return False


def rotate_file_if_needed(
    path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> bool:
    """Rotate ``path`` if it meets or exceeds ``max_bytes``. Fail-open on OS errors."""
    try:
        if path.is_symlink() or not path.exists():
            return False
        if path.stat().st_size < max_bytes:
            return False
        lock_path = path.with_name(f"{path.name}.lock")
        with _advisory_lock(lock_path) as acquired:
            if not acquired:
                return False
            return _rotate_locked(path, max_bytes=max_bytes, backup_count=backup_count)
    except OSError:
        return False


def rotate_boot_trace(
    state_root: Path | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> bool:
    """Bound and rotate ``<state_root>/logs/boot-trace.jsonl``."""
    try:
        return rotate_file_if_needed(
            resolve_logs_dir(state_root) / "boot-trace.jsonl",
            max_bytes=max_bytes,
            backup_count=backup_count,
        )
    except Exception:
        return False


def append_jsonl(
    logs_dir: Path,
    filename: str,
    record: Mapping[str, Any],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> bool:
    """Append one redacted JSONL entry under ``logs_dir/filename`` with bounded rotation."""
    if os.environ.get("AGENT_PULL_REQUESTS_DISABLE_LOGS", "").strip().lower() in {
        "1", "true", "yes",
    }:
        return False
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(logs_dir, 0o700)
            except OSError:
                pass
        target = logs_dir / filename
        if target.is_symlink():
            return False
        envelope: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "pid": os.getpid(),
            **redact_record(record),
        }
        encoded = (
            json.dumps(envelope, separators=(",", ":"), ensure_ascii=True) + "\n"
        ).encode("utf-8")
        if max_bytes <= 0 or len(encoded) > max_bytes:
            return False
        lock_path = target.with_name(f"{filename}.lock")
        with _advisory_lock(lock_path) as acquired:
            if not acquired:
                return False
            _rotate_locked(
                target,
                max_bytes=max_bytes,
                backup_count=backup_count,
                incoming_bytes=len(encoded),
            )
            if target.exists():
                try:
                    if target.stat().st_size + len(encoded) > max_bytes:
                        return False
                except OSError:
                    return False
            flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_BINARY", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(target, flags, 0o600)
            try:
                os.write(fd, encoded)
            finally:
                os.close(fd)
        return True
    except Exception:
        return False


def log_cli_event(
    *,
    action: str,
    outcome: str,
    reason: str,
    exit_code: int,
    duration_ms: int,
    detail: str = "",
    state_root: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> bool:
    """Append a bounded CLI invocation/failure record to ``cli.jsonl``."""
    payload: dict[str, Any] = {
        "stream": "cli",
        "action": action,
        "outcome": outcome,
        "reason": reason,
        "exit_code": int(exit_code),
        "duration_ms": max(0, int(duration_ms)),
    }
    if detail:
        payload["detail"] = detail
    logs_dir = resolve_logs_dir(state_root)
    rotate_file_if_needed(
        logs_dir / "boot-trace.jsonl", max_bytes=max_bytes, backup_count=backup_count,
    )
    return append_jsonl(
        logs_dir, "cli.jsonl", payload, max_bytes=max_bytes, backup_count=backup_count,
    )


def log_master_event(
    *,
    event: str,
    code: str = "",
    detail: str = "",
    target: str = "",
    url_host: str = "",
    status: int | None = None,
    state_root: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> bool:
    """Append a bounded master-federation diagnostic record to ``master.jsonl``."""
    payload: dict[str, Any] = {"stream": "master", "event": event}
    if code:
        payload["code"] = code
    if target:
        payload["target"] = target
    if url_host:
        payload["url_host"] = url_host
    if status is not None:
        payload["status"] = int(status)
    if detail:
        payload["detail"] = detail
    return append_jsonl(
        resolve_logs_dir(state_root),
        "master.jsonl",
        payload,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def note_master_error(*, code: str, detail: str, message: str) -> None:
    """Record a master failure reason in memory (never blocking exception construction on disk)."""
    from . import consumer_telemetry

    consumer_telemetry.note_failure_reason(code)
    note_cli_detail(message)
    _cli_master_error.set((code, detail))


def log_daemon_event(
    *,
    event: str,
    key: str = "",
    code: str = "",
    detail: str = "",
    state_root: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> bool:
    """Append a bounded watch-daemon error/lifecycle record to ``daemon.jsonl``."""
    payload: dict[str, Any] = {"stream": "daemon", "event": event}
    if key:
        payload["key"] = key
    if code:
        payload["code"] = code
    if detail:
        payload["detail"] = detail
    return append_jsonl(
        resolve_logs_dir(state_root),
        "daemon.jsonl",
        payload,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


class AsyncDaemonLogSink:
    """Bounded, non-blocking background writer so resident pollers never wait on disk I/O."""

    def __init__(self, *, state_root: Path | None = None, max_queued: int = 64) -> None:
        import queue
        import threading

        self._state_root = state_root
        self._queue: queue.Queue[dict[str, str] | None] = queue.Queue(maxsize=max_queued)
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="apr-daemon-log-writer", daemon=True,
        )
        self._thread.start()

    def offer(self, *, event: str, key: str = "", code: str = "", detail: str = "") -> bool:
        if self._closed:
            return False
        try:
            self._queue.put_nowait({
                "event": event, "key": key, "code": code, "detail": detail,
            })
            return True
        except Exception:
            return False

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            log_daemon_event(
                event=item["event"],
                key=item["key"],
                code=item["code"],
                detail=item["detail"],
                state_root=self._state_root,
            )

    def close(self, *, timeout_s: float = 0.5) -> None:
        import queue

        if self._closed:
            return
        self._closed = True
        # Guarantee shutdown sentinel insertion even when saturated by dropping optional
        # queued diagnostics rather than leaving the writer thread blocked in get().
        for _ in range(self._queue.maxsize + 4):
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass
        self._thread.join(timeout=timeout_s)


_NON_TELEMETRY_CLI_ACTIONS = frozenset({
    "serve", "stop", "restart", "watch", "version", "master",
    "subscribe", "subscriptions", "workspace", "report", "attention", "attribution",
})


def instrument_cli(main: Any) -> Any:
    """Wrap a CLI entry point to emit one bounded ``cli.jsonl`` record per run."""

    def run() -> int:
        if _cli_instrumented.get():
            result = main()
            return 0 if result is None else (result if type(result) is int else 1)
        from . import consumer_telemetry

        classified = consumer_telemetry.classify(sys.argv[1:])
        raw_head = sys.argv[1] if len(sys.argv) > 1 else ""
        action = (
            classified
            if classified is not None
            else (raw_head if raw_head in _NON_TELEMETRY_CLI_ACTIONS else "cli")
        )
        started = time.monotonic()
        code, interrupted = 1, False
        caught_exc: BaseException | None = None
        inst_tok = _cli_instrumented.set(True)
        detail_tok = reset_cli_detail()
        master_tok = _cli_master_error.set(None)
        try:
            result = main()
            code = 0 if result is None else (result if type(result) is int else 1)
            return int(code)
        except SystemExit as exc:
            code = 0 if exc.code is None else (exc.code if type(exc.code) is int else 1)
            raise
        except KeyboardInterrupt:
            interrupted = True
            code = 130
            raise
        except BaseException as exc:
            caught_exc = exc
            raise
        finally:
            try:
                duration_ms = int((time.monotonic() - started) * 1000)
                if interrupted or code == 130:
                    outcome, reason = "failure", "interrupted"
                elif code == 0:
                    outcome, reason = "success", "none"
                else:
                    recorded = consumer_telemetry.current_failure_reason()
                    if recorded is None and caught_exc is not None:
                        recorded = consumer_telemetry.classify_failure_reason(exc=caught_exc)
                    outcome, reason = "failure", recorded or "other"
                detail = consume_cli_detail()
                if not detail and caught_exc is not None:
                    detail = f"{type(caught_exc).__name__}: {caught_exc}"
                master_err = _cli_master_error.get()
                if (
                    os.environ.get("AGENT_PULL_REQUESTS_HOME", "").strip()
                    or not os.environ.get("PYTEST_CURRENT_TEST")
                ):
                    if master_err is not None and code != 0:
                        log_master_event(event="error", code=master_err[0], detail=master_err[1])
                    log_cli_event(
                        action=action,
                        outcome=outcome,
                        reason=reason,
                        exit_code=code,
                        duration_ms=duration_ms,
                        detail=detail,
                    )
            except BaseException:  # noqa: S110 - logging must never alter CLI exit or exception
                pass
            finally:
                _cli_master_error.reset(master_tok)
                restore_cli_detail(detail_tok)
                _cli_instrumented.reset(inst_tok)

    return run
