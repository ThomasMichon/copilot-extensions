"""Periodic renewal for a Connection Owner tenant hold during an active SSH run."""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from typing import Any

log = logging.getLogger("agent-codespaces")

DEFAULT_RENEW_INTERVAL = 60.0
_STOP_JOIN_TIMEOUT = 5.0


class OwnerHoldLease:
    """Manage one Connection Owner tenant hold, its renewal loop, and release.

    Starts a daemon renewal thread once :meth:`acquire` places the hold, calling
    ``heartbeat(codespace, tenant)`` every ``interval`` seconds so a long-running
    SSH operation keeps its tenant live past ``connection_owner.DEFAULT_TTL``.

    :meth:`close` is idempotent: it stops and joins the renewal thread before
    releasing ONLY this tenant (preserving other tenants and pins). Renewal
    errors and vanished holds/tenants are surfaced explicitly via logging and
    stderr rather than silently ignored.
    """

    def __init__(
        self,
        codespace: str,
        tenant: str,
        *,
        interval: float | None = None,
        hold_fn: Callable[[str, str], Any] | None = None,
        heartbeat_fn: Callable[[str, str], Any] | None = None,
        release_fn: Callable[[str, str], Any] | None = None,
        on_failure: Callable[[str], None] | None = None,
    ) -> None:
        effective_interval = DEFAULT_RENEW_INTERVAL if interval is None else interval
        if effective_interval <= 0:
            raise ValueError("interval must be positive")
        self.codespace = codespace
        self.tenant = tenant
        self.interval = effective_interval
        self._hold_fn = hold_fn
        self._heartbeat_fn = heartbeat_fn
        self._release_fn = release_fn
        self._on_failure = on_failure
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._held = False
        self._closed = False
        self.renewals = 0
        self.failures = 0
        self.last_error: str | None = None
        self.lost = False

    def _emit_failure(self, message: str) -> None:
        self.last_error = message
        log.warning("%s", message)
        if self._on_failure is not None:
            self._on_failure(message)
        else:
            print(f"[WARN] {message}", file=sys.stderr)

    def _release_tenant(self) -> None:
        from . import connection_owner as _owner

        release_fn = self._release_fn or _owner.release
        try:
            release_fn(self.codespace, self.tenant)
        except Exception as exc:
            log.warning(
                "Owner release for %s (tenant=%s) failed: %s",
                self.codespace, self.tenant, exc,
            )

    def acquire(self) -> bool:
        """Place the initial hold and start periodic renewal. Returns True on success."""
        with self._state_lock:
            if self._closed or self._held:
                return False
        from . import connection_owner as _owner

        hold_fn = self._hold_fn or _owner.hold
        try:
            hold_fn(self.codespace, self.tenant)
        except Exception as exc:
            log.warning(
                "Owner hold for %s failed (%s) -- owning the relay directly instead",
                self.codespace, exc,
            )
            return False
        with self._state_lock:
            if self._closed:
                # Closed while acquire() was placing the hold: release immediately.
                release_now = True
            else:
                release_now = False
                self._held = True
                thread = threading.Thread(
                    target=self._renew_loop,
                    name=f"owner-hold-renew-{self.tenant}",
                    daemon=True,
                )
                try:
                    thread.start()
                except Exception:
                    self._thread = None
                    raise
                self._thread = thread
        if release_now:
            self._release_tenant()
            return False
        log.info(
            "Deferring credential relay for %s to the Connection Owner (tenant=%s)",
            self.codespace, self.tenant,
        )
        return True

    def _renew_once(self) -> bool:
        """Execute one renewal tick. Returns False if the tenant is gone and renewal should stop."""
        from . import connection_owner as _owner

        heartbeat_fn = self._heartbeat_fn or _owner.heartbeat
        try:
            updated = heartbeat_fn(self.codespace, self.tenant)
        except Exception as exc:
            if self._stop.is_set():
                return False
            self.failures += 1
            self._emit_failure(
                f"Connection Owner hold renewal for '{self.codespace}' "
                f"(tenant='{self.tenant}') failed: {exc}"
            )
            return True
        if self._stop.is_set():
            return False
        tenants = getattr(updated, "tenants", None) if updated is not None else None
        if updated is None or (isinstance(tenants, dict) and self.tenant not in tenants):
            self.failures += 1
            self.lost = True
            self._emit_failure(
                f"Connection Owner hold for '{self.codespace}' (tenant='{self.tenant}') "
                "is no longer active; credential relay may be torn down."
            )
            return False
        self.renewals += 1
        return True

    def _renew_loop(self) -> None:
        while not self._stop.wait(self.interval):
            if not self._renew_once():
                return

    def close(self, *, join_timeout: float = _STOP_JOIN_TIMEOUT) -> None:
        """Stop renewal and release this tenant (idempotent; preserves other tenants/pins)."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            held = self._held
            self._held = False
            thread = self._thread
            self._thread = None
        self._stop.set()
        if (
            thread is not None
            and thread.ident is not None
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=join_timeout)
        if held:
            self._release_tenant()
