"""``BridgeClient.restart_worktree`` -- a thin wrapper over ``POST
/api/v1/worktrees/{id}/restart``.

Extracted out of ``client.py`` (at its grandfathered module-size ceiling)
into its own mixin, mirroring this plugin's own precedent for landing new
capability in a fresh same-package module rather than compacting prose to
fit a shrinking ceiling.

This is the missing half of the reclaim sequence (agent-bridge-cold-resume
Phase 3, #6744): stopping a worktree's interactive CLI via
``agent-worktrees restart`` directly (not through this route) never expires
its live-session registration, so the terminated CLI's stale row can keep
the atomic ownership guard (#2879) refusing a later ``resume``/``reclaim``
until its heartbeat naturally lapses. This route already does that
invalidation server-side (see ``routes/worktrees.py``'s own ``#2906``
comment) -- callers that need to stop-then-force-resume a worktree (e.g.
``agent_dispatch.bridge_reclaim``) must go through here, not straight to
``agent-worktrees``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol


class _SupportsRequest(Protocol):
    _timeout: int

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = ...,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = ...,
        request_timeout: float | None = ...,
        allow_retry: bool = ...,
    ) -> dict[str, Any] | None: ...

    def daemon_supports(self, min_version: int) -> bool: ...

    def daemon_protocol(self, *, refresh: bool = ...) -> tuple[int, int]: ...

    def _require_remote_operations(self) -> None: ...

    @staticmethod
    def _remote_path(host: str, suffix: str) -> str: ...


if TYPE_CHECKING:
    _Base = _SupportsRequest
else:
    _Base = object


class WorktreeRestartMixin(_Base):
    """Mixin supplying ``BridgeClient.restart_worktree``."""

    def restart_worktree(
        self,
        worktree_id: str,
        *,
        force: bool = False,
        expected_holder: str | None = None,
        request_timeout: float | None = None,
    ) -> dict[str, Any]:
        """POST /api/v1/worktrees/{id}/restart -- stop the worktree's
        interactive (mux-launched) Copilot in place (graceful, then a hard
        mux kill-session; ``force=true`` skips the graceful quit), keeping
        the worktree on disk. On success this also **expires any
        live-session registration** for it (#2906) -- see the module
        docstring. ``expected_holder``, when given, fences that
        invalidation to only that session id, so a genuinely different
        claimant that registers while this call is in flight is left
        untouched (#2906 race hardening).

        ``expected_holder`` is protocol-16 behavior (the daemon ignores an
        unrecognized query param rather than rejecting it): a v15 daemon
        would silently run its old *unfenced* invalidation, so this fails
        closed -- refuses the whole call, rather than silently downgrading
        -- when the daemon doesn't advertise protocol 16, instead of
        blind-sending a fence the daemon can't honor.

        Returns ``{worktree_id, agent_name, had_session, method, ok}``
        (``method``: none | graceful | hard | failed), or ``{"ok": False,
        "error": ...}`` on the fail-closed refusal above.
        """
        from .client import BridgeClientError
        from .client_protocol_floor import request_after_protocol_check

        def unsupported() -> dict[str, Any]:
            return {"ok": False, "error": (
                "the hosting Agent Bridge does not support "
                "expected_holder-fenced restart (protocol 16 required) "
                "-- refusing rather than sending an unfenced restart "
                "the daemon would silently run instead"
            )}

        request = self._request
        if expected_holder:
            if not self.daemon_supports(16):
                return unsupported()
            request = request_after_protocol_check(self, 16)
        params: dict[str, Any] = {}
        if force:
            params["force"] = "true"
        if expected_holder:
            params["expected_holder"] = expected_holder
        try:
            return request(
                "POST",
                f"/api/v1/worktrees/{worktree_id}/restart",
                params=params or None,
                request_timeout=request_timeout,
            ) or {}
        except BridgeClientError as exc:
            if expected_holder and exc.status == 426:
                return unsupported()
            raise
