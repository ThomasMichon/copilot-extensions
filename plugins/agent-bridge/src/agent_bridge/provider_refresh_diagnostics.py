"""Safe public diagnostics and durable events for provider refresh failures."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.version import InvalidVersion, Version

if TYPE_CHECKING:
    from .db import Database
    from .session_manager import ProviderTargetRefreshError, Session

BRIDGE_VERSION_KEY = "bridge_version"
_REMEDIATION = "agent-bridge service restart"
_FLUSH_TIMEOUT_S = 2.0
log = logging.getLogger("agent-bridge")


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
        if session.event_log is not None:
            session.event_log.append("provider_target_refresh_failed", event)
            if db is not None:
                db.flush(session_id=session.session_id)

    try:
        if session.event_log is not None:
            await asyncio.wait_for(
                asyncio.to_thread(_persist_event),
                timeout=_FLUSH_TIMEOUT_S if flush_timeout is None else flush_timeout,
            )
    except Exception:
        log.debug(
            "Could not persist provider refresh failure for session %s", session.session_id, exc_info=True,
        )
    return ProviderTargetRefreshError(internal_message, public_message=public_message)
