"""Remote host ownership seen by inherited-session retirement.

A remote Host record probe can register a Host and take a target lock for a
session after it was started, so retiring a session while such a probe is in
flight would orphan that ownership. This mixin marks the probe candidates for
the probe's duration and answers whether anything still binds a session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .session_host_recovery import _SessionHostRecoveryMixin as _Base
    from .session_manager import Session
else:
    _Base = object


class _RemoteProbeCustodyMixin(_Base):
    if TYPE_CHECKING:
        _sessions: dict[str, Session]
        _host_index: Any
        _container_lock_sessions: dict[str, str]
        _codespace_lock_sessions: dict[str, str]

    async def _recover_remote_host_records(
        self,
        *,
        allow_wake: bool = False,
        session_ids: set[str] | None = None,
        timeout_seconds: float = 120.0,
    ) -> int:
        probed = [] if self._host_index is None else [
            session for session in self._sessions.values()
            if (session_ids is None or session.session_id in session_ids)
            and (session.acp_session_id or _container_name(session))
        ]
        for session in probed:
            session._remote_recovery_probes += 1
        try:
            return await super()._recover_remote_host_records(
                allow_wake=allow_wake, session_ids=session_ids, timeout_seconds=timeout_seconds,
            )
        finally:
            for session in probed:
                session._remote_recovery_probes -= 1

    def _holds_remote_ownership(self, session: Session) -> bool:
        """Whether a host probe, Host record or target lock still binds this session."""
        sid = session.session_id
        return bool(
            session._remote_recovery_probes
            or (self._host_index is not None and self._host_index.get(sid) is not None)
            or sid in self._container_lock_sessions or sid in self._codespace_lock_sessions
        )


def _container_name(session: Session) -> bool:
    container = session.target.container
    return isinstance(container, dict) and bool(container.get("name"))
