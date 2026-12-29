"""``suspend`` for :class:`DispatchClient`.

Split out of ``client.py`` to keep that module under its module-size cap
(same pattern as :mod:`agent_dispatch.client_completion_review`) rather than
grow an already-baselined file. Added for Phase 3 of
``efforts/active/agent-dispatch-monitor-and-confirmed-state/README.md``: the
``cooldown_seconds`` override needs a way to distinguish "not passed" (the
server applies its own default cooldown monitor) from an explicit ``None``
(the server suppresses the monitor entirely).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

#: Sentinel default for ``cooldown_seconds`` -- see the module docstring.
_UNSET: Any = object()


class SuspendClientMixin:
    """``suspend``, mixed into ``DispatchClient``.

    Relies on ``self._unwrap`` and ``self._http`` from the composing class.
    """

    if TYPE_CHECKING:
        _http: Any

        def _unwrap(self, resp: Any) -> Any: ...

    def suspend(
        self,
        task_id: str,
        worker_id: str,
        *,
        reason: str,
        expected_status: str | None = None,
        expected_generation: int | None = None,
        expected_owner_session_id: str | None = None,
        reject_pending_steer: bool = True,
        cooldown_seconds: float | None = _UNSET,
    ) -> dict[str, Any]:
        """Park a ``started`` task as dormant while preserving its owner.

        ``cooldown_seconds`` left unset lets the server apply its own
        default cooldown monitor (per *suspension-requires-a-monitor*);
        pass an explicit ``float`` to override its duration, or ``None`` to
        suppress the monitor entirely (only for a caller that has arranged
        its own, more specific wait).
        """
        payload: dict[str, object] = {
            "worker_id": worker_id,
            "reason": reason,
            "expected_status": expected_status,
            "expected_generation": expected_generation,
            "expected_owner_session_id": expected_owner_session_id,
            "reject_pending_steer": reject_pending_steer,
        }
        if cooldown_seconds is not _UNSET:
            payload["cooldown_seconds"] = cooldown_seconds
        return dict(self._unwrap(self._http.post(f"/tasks/{task_id}/suspend", json=payload)))

    def request_refresh(
        self,
        task_id: str,
        *,
        reason: str = "runtime/guidance refresh",
        grace_seconds: float = 300.0,
        request_id: str | None = None,
        sender: str = "operator",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Request (or preview with ``dry_run=True``) a Pass-1 cooperative refresh for ``task_id``."""
        payload: dict[str, object] = {
            "reason": reason,
            "grace_seconds": grace_seconds,
            "sender": sender,
            "dry_run": dry_run,
        }
        if request_id is not None:
            payload["request_id"] = request_id
        return dict(self._unwrap(self._http.post(f"/tasks/{task_id}/refresh", json=payload)))

    def get_refresh(self, task_id: str) -> dict[str, Any]:
        """Fetch the active/latest cooperative refresh request for ``task_id``."""
        return dict(self._unwrap(self._http.get(f"/tasks/{task_id}/refresh")))

    def suspend_for_update(
        self,
        task_id: str,
        worker_id: str | None,
        *,
        refresh_id: str,
        reason: str = "ready for runtime/guidance refresh",
        expected_attempt: int | None = None,
        expected_attachment_id: int | None = None,
    ) -> dict[str, Any]:
        """Acknowledge a cooperative refresh via the capability-gated ``suspend-for-update`` route."""
        payload: dict[str, object] = {
            "refresh_id": refresh_id,
            "reason": reason,
        }
        if worker_id is not None:
            payload["worker_id"] = worker_id
        if expected_attempt is not None:
            payload["expected_attempt"] = expected_attempt
        if expected_attachment_id is not None:
            payload["expected_attachment_id"] = expected_attachment_id
        return dict(
            self._unwrap(self._http.post(f"/tasks/{task_id}/suspend-for-update", json=payload))
        )
