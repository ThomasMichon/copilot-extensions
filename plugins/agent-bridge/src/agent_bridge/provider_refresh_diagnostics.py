"""Safe public diagnostics and durable events for provider refresh failures."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
import logging
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from packaging.version import InvalidVersion, Version

if TYPE_CHECKING:
    from .db import Database
    from .session_manager import ProviderTargetRefreshError, Session

BRIDGE_VERSION_KEY = "bridge_version"
_REMEDIATION = "agent-bridge service restart"
_FLUSH_TIMEOUT_S = 2.0
_MAX_PENDING_PERSISTS = 4
log = logging.getLogger("agent-bridge")


class RefreshDiagnosticsPersister:
    """Bounded single-worker owner for refresh-failure event persistence."""

    def __init__(self, *, closed: bool = False) -> None:
        self._lock = threading.Lock()
        self._closed = closed
        self._executor: ThreadPoolExecutor | None = None
        self._inflight = 0

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def submit(self, work: Callable[[], None]) -> Future[None] | None:
        with self._lock:
            if self._closed or self._inflight >= _MAX_PENDING_PERSISTS:
                return None
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="bridge-refresh-diag",
                )
            self._inflight += 1
            executor = self._executor

        def _run() -> None:
            try:
                work()
            finally:
                with self._lock:
                    self._inflight = max(0, self._inflight - 1)

        try:
            return executor.submit(_run)
        except Exception:
            with self._lock:
                self._inflight = max(0, self._inflight - 1)
            return None

    def shutdown(self) -> None:
        """Stop new submissions, cancel queued jobs, and settle any running job."""
        with self._lock:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        with self._lock:
            self._inflight = 0


_PERSISTERS_LOCK = threading.Lock()
_PERSISTERS: WeakKeyDictionary[Any, RefreshDiagnosticsPersister] = WeakKeyDictionary()


def _persister_for(db: Database | None) -> RefreshDiagnosticsPersister | None:
    if db is None:
        return None
    with _PERSISTERS_LOCK:
        persister = _PERSISTERS.get(db)
        if persister is None:
            persister = RefreshDiagnosticsPersister()
            _PERSISTERS[db] = persister
        return persister


def shutdown_refresh_diagnostics(db: Database | None) -> None:
    """Stop admissions, cancel queued refresh diagnostics, and settle running work."""
    if db is None:
        return
    with _PERSISTERS_LOCK:
        persister = _PERSISTERS.get(db)
        if persister is None:
            _PERSISTERS[db] = RefreshDiagnosticsPersister(closed=True)
            return
    persister.shutdown()


def detect_version_skew(
    overrides: dict[str, Any] | None, *, running_version: str,
    install_root: Path | None = None,
) -> tuple[str, str] | None:
    """Find a newer persisted version or a different effective selected slot."""
    from .install_paths import install_dir
    from .serving_reconcile import ServingReconcileError
    from .source_start import _normalized_ordinary_version, _ordinary_selection_skew

    persisted = overrides.get(BRIDGE_VERSION_KEY) if isinstance(overrides, dict) else None
    if isinstance(persisted, str) and persisted.strip():
        persisted_clean = persisted.strip()
        if len(persisted_clean) <= 200 and not any(ord(ch) < 32 for ch in persisted_clean):
            try:
                if Version(_normalized_ordinary_version(persisted_clean)) > Version(
                    _normalized_ordinary_version(running_version),
                ):
                    return running_version, persisted_clean
            except InvalidVersion:
                pass

    try:
        expected = _ordinary_selection_skew(
            install_root if install_root is not None else install_dir(), running_version,
        )
    except (OSError, ServingReconcileError):
        return None
    if expected is None or len(expected) > 200 or any(ord(ch) < 32 for ch in expected):
        return None
    return running_version, expected


async def record_and_build_refresh_error(
    session: Session, *, reason: str, internal_message: str,
    overrides: dict[str, Any] | None = None, install_root: Path | None = None,
    db: Database | None = None, cause: Exception | None = None,
    flush_timeout: float | None = None,
) -> ProviderTargetRefreshError:
    """Keep local failure details out of the public error and the session event."""
    from . import __version__
    from .session_manager import ProviderTargetRefreshError

    skew = detect_version_skew(overrides, running_version=__version__, install_root=install_root)
    public_message = None
    event = {"reason": reason}
    if skew is not None:
        running, expected = skew
        public_message = (
            f"Daemon version skew: running agent-bridge {running} cannot safely refresh "
            f"a session expecting {expected}; run '{_REMEDIATION}' to activate the current version."
        )
        log.warning(
            "Provider target refresh refused for session %s (%s) due to version skew "
            "(running=%s, expected=%s, reason=%s): %s",
            session.session_id, session.agent_name, running, expected, reason, internal_message,
            exc_info=cause,
        )
        event = {
            "reason": "version_skew",
            "detail_reason": reason,
            "running_version": running,
            "expected_version": expected,
            "remediation": _REMEDIATION,
        }
    else:
        log.warning(
            "Provider target refresh failed for session %s (%s) [reason=%s]: %s",
            session.session_id, session.agent_name, reason, internal_message, exc_info=cause,
        )
    def _persist_event() -> None:
        try:
            if session.event_log is not None:
                session.event_log.append("provider_target_refresh_failed", event)
                if db is not None:
                    db.flush(session_id=session.session_id)
        except Exception:
            log.debug(
                "Could not persist provider refresh failure for session %s",
                session.session_id,
                exc_info=True,
            )

    if session.event_log is not None:
        owner_db = db if db is not None else getattr(session.event_log, "_db", None)
        persister = _persister_for(owner_db)
        if persister is None:
            _persist_event()
        else:
            future = persister.submit(_persist_event)
            if future is None:
                log.debug(
                    "Skipped provider refresh failure persistence for session %s "
                    "(diagnostic writer closed or queue full)",
                    session.session_id,
                )
            else:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(asyncio.wrap_future(future)),
                        timeout=_FLUSH_TIMEOUT_S if flush_timeout is None else flush_timeout,
                    )
                except Exception:
                    log.debug(
                        "Timed out waiting to persist provider refresh failure for session %s",
                        session.session_id,
                        exc_info=True,
                    )
    return ProviderTargetRefreshError(internal_message, public_message=public_message)
