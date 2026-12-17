"""Correlate the ``acp`` library's own malformed-JSON-RPC log records with the
generic ``ConnectionError``/"Connection closed" they produce.

The third-party ``acp`` (``agent-client-protocol``) package's own
``NdjsonTransport.receive()`` swallows a JSON parse failure with a bare
``logging.exception("Error parsing JSON-RPC message")`` (landing on the ROOT
logger, since it calls the module-level function rather than a named logger)
and just keeps looping -- the actual signal (a truncated/malformed message)
never reaches the caller. By the time the connection then dies, all we see is
an opaque ``ConnectionError("Connection closed")``, indistinguishable from a
transient network drop.

This was the exact signature of a real incident (2026-09-23): GitHub Copilot
CLI 1.0.89-1 wrote exactly one pipe-buffer's worth (64 KiB) of a
``session/new`` response and exited(0) mid-message -- every symptom pointed at
agent-bridge/agent-dispatch until the "Error parsing JSON-RPC message" log
line (already being emitted, just unlinked from the failure) was manually
correlated by timestamp with the "Connection closed" a moment later.

We cannot patch the third-party ``acp`` package's source, so instead we
temporarily capture its own diagnostic log record during a connect attempt and
fold it into whatever exception the attempt raises -- turning a multi-hour
manual log correlation into an immediately actionable error message.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

# The exact message acp's NdjsonTransport.receive() logs on a JSON parse
# failure (see the module docstring above). Matching on it is inherently a
# little fragile -- an upstream wording change would silently stop matching --
# but it's the only signal available without vendoring/patching a third-party
# dependency, and a missed match just falls back to the original generic
# error, never produces a wrong diagnosis.
ACP_PARSE_ERROR_MESSAGE = "Error parsing JSON-RPC message"


@dataclass(frozen=True)
class CapturedParseError:
    """One captured "Error parsing JSON-RPC message" log record."""

    exc_type: str
    exc_message: str


class _ParseErrorCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.records: list[CapturedParseError] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() != ACP_PARSE_ERROR_MESSAGE:
            return
        exc_type = ""
        exc_message = ""
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            exc_type = type(exc).__name__
            exc_message = str(exc)
        self.records.append(CapturedParseError(exc_type=exc_type, exc_message=exc_message))


@contextmanager
def capture_acp_parse_errors() -> Iterator[list[CapturedParseError]]:
    """Capture ``acp``'s own malformed-JSON-RPC log records for the ``with`` block.

    Installs a handler on the root logger (matching where the third-party
    library's bare ``logging.exception(...)`` call lands) for the duration of
    the block, removing it again on exit regardless of outcome. Yields the
    (initially empty, filled in place as records arrive) capture list so the
    caller can inspect it after a failure inside the block -- the list object
    itself stays valid and readable after the ``with`` exits.
    """
    handler = _ParseErrorCaptureHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield handler.records
    finally:
        root.removeHandler(handler)


def describe_truncated_child(records: list[CapturedParseError]) -> str:
    """Render a clear, actionable summary for a captured parse-failure batch.

    Returns ``""`` when ``records`` is empty (nothing to describe) -- callers
    should treat that as "no enrichment available, use the original error".
    """
    if not records:
        return ""
    last = records[-1]
    detail = f" ({last.exc_type}: {last.exc_message})" if last.exc_message else ""
    plural = "s" if len(records) > 1 else ""
    return (
        f"child emitted {len(records)} malformed/truncated JSON-RPC "
        f"message{plural} before the connection closed{detail} -- this is the "
        "signature of the child process writing partial output and exiting "
        "cleanly, not a real transport drop; check for an upstream copilot "
        "CLI regression before assuming a transient network/process issue"
    )


class AcpConnectionClosedError(ConnectionError):
    """Structured diagnostic when a child ACP process closes its connection."""

    def __init__(
        self,
        base_error: str,
        *,
        exit_code: int | None = None,
        stderr_tail: str = "",
        truncation_note: str = "",
        attempts: int | None = None,
    ) -> None:
        self.base_error = (base_error or "Connection closed").strip()
        self.exit_code = exit_code
        self.stderr_tail = (stderr_tail or "").strip()
        self.truncation_note = (truncation_note or "").strip()
        self.attempts = attempts
        parts = [self.base_error]
        if self.exit_code is not None:
            parts.append(f"exit_code={self.exit_code}")
        if self.truncation_note:
            parts.append(self.truncation_note)
        message = " -- ".join(parts)
        if self.stderr_tail:
            message = f"{message}\n{self.stderr_tail}"
        super().__init__(message)

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "reason": "acp_connection_closed",
            "detail": str(self),
            "error": self.base_error,
        }
        if self.exit_code is not None:
            detail["exit_code"] = self.exit_code
        if self.stderr_tail:
            detail["stderr_tail"] = self.stderr_tail
        if self.truncation_note:
            detail["truncation_note"] = self.truncation_note
        if self.attempts is not None:
            detail["attempts"] = self.attempts
        return detail


async def capture_closed_connection(
    exc: ConnectionError,
    *,
    client: Any = None,
    proc: Any = None,
    parse_errors: list[CapturedParseError] | None = None,
    stderr_tail: str = "",
    attempts: int | None = None,
) -> AcpConnectionClosedError:
    """Enrich an ACP ``ConnectionError`` with child exit status and stderr."""
    if proc is not None and getattr(proc, "returncode", None) is None:
        wait = getattr(proc, "wait", None)
        if callable(wait):
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError, TypeError, OSError):
                await asyncio.wait_for(wait(), timeout=0.2)
    stderr_task = getattr(client, "_stderr_task", None) if client is not None else None
    if isinstance(stderr_task, asyncio.Task) and not stderr_task.done():
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.1)

    exit_code: int | None = exc.exit_code if isinstance(exc, AcpConnectionClosedError) else None
    if exit_code is None and client is not None:
        host_code = getattr(client, "host_child_exit_code", None)
        if type(host_code) is int:
            exit_code = host_code
    if exit_code is None and proc is not None:
        proc_code = getattr(proc, "returncode", None)
        if type(proc_code) is int:
            exit_code = proc_code

    tail = stderr_tail or (exc.stderr_tail if isinstance(exc, AcpConnectionClosedError) else "")
    if not tail and client is not None:
        reader = getattr(client, "stderr_tail", None)
        if callable(reader):
            with contextlib.suppress(Exception):
                tail = str(reader() or "")

    truncation = (
        exc.truncation_note if isinstance(exc, AcpConnectionClosedError) and exc.truncation_note
        else describe_truncated_child(parse_errors or [])
    )
    base = exc.base_error if isinstance(exc, AcpConnectionClosedError) else (str(exc) or "Connection closed")
    return AcpConnectionClosedError(
        base,
        exit_code=exit_code,
        stderr_tail=tail,
        truncation_note=truncation,
        attempts=attempts if attempts is not None else (
            exc.attempts if isinstance(exc, AcpConnectionClosedError) else None
        ),
    )


def connection_error_detail(exc: ConnectionError) -> dict[str, Any]:
    """Return a structured HTTP error detail dict for an ACP ``ConnectionError``."""
    if isinstance(exc, AcpConnectionClosedError):
        return exc.to_detail()
    text = str(exc) or "Connection closed"
    return {"reason": "acp_connection_closed", "detail": text, "error": text}


def unwrap_resume_error(
    exc: BaseException,
) -> ConnectionError | TimeoutError | asyncio.TimeoutError | None:
    """Unwrap a ``ConnectionError`` or timeout from a ``ConnectError`` wrapper.

    Pending-cleanup errors (``RemoteSpawnCleanupPendingError`` /
    ``CleanupPendingConnectError``) are never unwrapped so callers retain
    ownership/fences when child teardown is unconfirmed.
    """
    from .connect import ConnectError
    from .session_host.spawner import RemoteSpawnCleanupPendingError

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, RemoteSpawnCleanupPendingError):
            return None
        if isinstance(cur, (ConnectionError, TimeoutError, asyncio.TimeoutError)):
            return cur
        if not isinstance(cur, ConnectError):
            return None
        next_exc = cur.cause if isinstance(cur.cause, BaseException) else cur.__cause__
        cur = next_exc
    return None


async def settle_pending_resume_teardown(session: Any, db: Any) -> None:
    """Settle an earlier failed classic-child teardown before admitting another spawn."""
    pending = getattr(session, "_pending_teardown", None)
    if pending is None:
        return
    pending_client, pending_proc = pending
    await teardown_failed_resume_client(
        pending_client, session=session, db=db, proc=pending_proc,
    )
    setattr(session, "_pending_teardown", None)


async def _terminate_retained_proc(proc: Any) -> None:
    """Retry process-tree termination directly on a retained subprocess."""
    from .acp_client import _terminate_process_tree

    await _terminate_process_tree(proc)


def _proc_still_alive(proc: Any) -> bool:
    return isinstance(proc, asyncio.subprocess.Process) and proc.returncode is None


async def teardown_failed_resume_client(
    client: Any,
    *,
    session: Any,
    db: Any,
    proc: Any = None,
) -> None:
    """Shut down a failed resume client or retain cleanup-pending if unconfirmed.

    If ``client.shutdown()`` raises, is cancelled, or leaves a real spawned
    subprocess alive, retains ``(client, proc)`` on ``session._pending_teardown``
    and marks the session ``STOPPED`` so callers retain workspace ownership and
    launch gates and can retry teardown through the retained process owner.
    """
    import time

    from .session_host.spawner import RemoteSpawnCleanupPendingError
    from .session_state import publish
    from .session_status import SessionStatus

    if client is None and proc is None:
        setattr(session, "_pending_teardown", None)
        publish(session, client=None)
        return
    try:
        if client is not None:
            await client.shutdown()
        if _proc_still_alive(proc):
            await _terminate_retained_proc(proc)
    except asyncio.CancelledError:
        setattr(session, "_pending_teardown", (client, proc))
        publish(session, status=SessionStatus.STOPPED)
        db.update_session_status(session.session_id, SessionStatus.STOPPED.value, time.time())
        raise
    except Exception as shutdown_exc:
        setattr(session, "_pending_teardown", (client, proc))
        publish(session, status=SessionStatus.STOPPED)
        db.update_session_status(session.session_id, SessionStatus.STOPPED.value, time.time())
        if session.event_log:
            session.event_log.append(
                "remote_launch_cleanup_pending",
                {"message": f"ACP child teardown failed: {shutdown_exc}"},
            )
        raise RemoteSpawnCleanupPendingError(
            f"ACP resume teardown failed for {session.session_id}; retaining workspace ownership"
        ) from shutdown_exc
    if _proc_still_alive(proc):
        setattr(session, "_pending_teardown", (client, proc))
        publish(session, status=SessionStatus.STOPPED)
        db.update_session_status(session.session_id, SessionStatus.STOPPED.value, time.time())
        if session.event_log:
            session.event_log.append(
                "remote_launch_cleanup_pending",
                {"message": "ACP child remained alive after teardown"},
            )
        raise RemoteSpawnCleanupPendingError(
            f"ACP resume child remained alive after teardown for {session.session_id}; "
            "retaining workspace ownership"
        )
    setattr(session, "_pending_teardown", None)
    publish(session, client=None)


async def cleanup_interrupted_resume_client(
    client: Any, *, session: Any, db: Any, proc: Any = None,
) -> None:
    """Teardown when an attempt aborts before normal cleanup, retaining failed obligations."""
    import time

    from .session_state import publish
    from .session_status import SessionStatus

    failed = False
    if client is not None or _proc_still_alive(proc):
        try:
            if client is not None:
                await client.shutdown()
            if _proc_still_alive(proc):
                await _terminate_retained_proc(proc)
        except asyncio.CancelledError:
            setattr(session, "_pending_teardown", (client, proc))
            if session.status == SessionStatus.STARTING:
                publish(session, status=SessionStatus.STOPPED)
                db.update_session_status(session.session_id, SessionStatus.STOPPED.value, time.time())
            raise
        except Exception as shutdown_exc:
            failed = True
            setattr(session, "_pending_teardown", (client, proc))
            if session.event_log:
                session.event_log.append(
                    "remote_launch_cleanup_pending",
                    {"message": f"Interrupted ACP child teardown failed: {shutdown_exc}"},
                )
        else:
            if _proc_still_alive(proc):
                failed = True
                setattr(session, "_pending_teardown", (client, proc))
            else:
                setattr(session, "_pending_teardown", None)
    if not failed:
        publish(session, client=None)
    if session.status == SessionStatus.STARTING:
        publish(session, status=SessionStatus.STOPPED)
        db.update_session_status(session.session_id, SessionStatus.STOPPED.value, time.time())
