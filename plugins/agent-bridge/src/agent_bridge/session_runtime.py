"""Session-manager construction and effective runtime policy boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from .db import Database
from .models import ServiceConfig

if TYPE_CHECKING:
    from .consumer_telemetry import ConsumerTelemetry
    from .session_manager import SessionManager
    from .session_snapshot import SessionSnapshot


class _SessionRuntimePolicyMixin:
    _consumer_telemetry: ConsumerTelemetry

    def effective_runtime_settings(self) -> dict[str, Any]:
        """Copy the manager's current policy, not a reloaded config's defaults.

        Called synchronously on the owning event loop by private capture.
        Session/host ownership, draining and running tasks are not policy.
        """
        self = cast("SessionManager", self)
        return {
            "context_thresholds": self._thresholds.model_dump(mode="json"),
            "auto_handoff": self._auto_handoff.model_dump(mode="json"),
            "timeouts": self._timeouts.model_dump(mode="json"),
            "retention": self._retention.model_dump(mode="json"),
            "session_host_state_dir": str(self._host_index._path.parent.absolute()),
            "session_host_stale_reap_seconds": self._session_host_stale_reap_seconds,
            "graceful_cancel_settle_seconds": self._graceful_cancel_settle_seconds,
            "cancel_turns_on_redeploy": self._cancel_turns_on_redeploy,
            "idle_reap_ttl_seconds": self._idle_reap_ttl_seconds,
            "live_stall_interrupt_after_s": self._live_stall_interrupt_after_s,
            "session_host_unexpected_reap_seconds": self._session_host_unexpected_reap_seconds,
            "session_host_active_reap_seconds": self._session_host_active_reap_seconds,
            "drain_auto_release_s": self._drain_auto_release_s,
            "drain_warn_interval_s": self._drain_warn_interval_s,
        }


def session_manager_from_config(
    db: Database, cfg: ServiceConfig, *, session_host_state_dir: str | None = None,
    drain_auto_release_s: float | None = None, drain_warn_interval_s: float | None = None,
    read_only_rehydrate: bool = False,
    captured_sessions: SessionSnapshot | None = None,
    defer_rehydrate: bool = False,
    private_legacy_runtime: bool = False,
) -> SessionManager:
    """Build a :class:`SessionManager` wired from service config.

    The **single** construction site for a config-driven manager, so every
    entrypoint -- the HTTP daemon (``app.py``) and ACP-agent mode
    (``__main__._cmd_agent``) -- wires the same session-host settings. Session
    Hosts are always on (dotfiles#1478); this factory forwards the operator's
    host tunables (reap/idle/stall budgets). Route every config-driven
    construction through here.

    Private successor restoration supplies captured manager-only settings and
    read-only hydration. Ordinary callers retain the existing defaults.
    ``defer_rehydrate`` builds an unloaded manager for a passive cutover start.
    ``private_legacy_runtime`` restores only the legacy graph represented by the
    private snapshot; it never creates or probes an uncaptured Core V2 registry.
    """
    if private_legacy_runtime and not read_only_rehydrate:
        raise ValueError("Private runtime restoration requires read-only hydration")
    from .session_manager import SessionManager

    from .consumer_telemetry import ConsumerTelemetry

    consumer = ConsumerTelemetry(cfg.consumer_telemetry_harnesses)
    if getattr(cfg, "_consumer_telemetry_invalid", False):
        consumer.refusal = "invalid_config"
    with consumer.admission(db):
        manager = SessionManager(
            db,
            session_host_state_dir=session_host_state_dir,
            drain_auto_release_s=drain_auto_release_s,
            drain_warn_interval_s=drain_warn_interval_s,
            read_only_rehydrate=read_only_rehydrate,
            captured_sessions=captured_sessions,
            defer_rehydrate=defer_rehydrate,
            context_thresholds=cfg.context_thresholds,
            auto_handoff=cfg.auto_handoff,
            timeouts=cfg.timeouts,
            retention=cfg.retention,
            remote_acp_targets=cfg.remote_acp,
            session_host_stale_reap_seconds=cfg.session_host_stale_reap_seconds,
            graceful_cancel_settle_seconds=cfg.graceful_cancel_settle_seconds,
            cancel_turns_on_redeploy=cfg.cancel_turns_on_redeploy,
            idle_reap_ttl_seconds=cfg.idle_reap_ttl_seconds,
            live_stall_interrupt_after_s=cfg.live_stall_interrupt_after_s,
            session_host_unexpected_reap_seconds=cfg.session_host_unexpected_reap_seconds,
            session_host_active_reap_seconds=cfg.session_host_active_reap_seconds,
        )
        from .remote_acp_catalog import RemoteAcpCatalog
        from .remote_acp_auth import RemoteCredentialPolicy

        credential_policy = RemoteCredentialPolicy(cfg.remote_acp_auth_sources)
        setattr(manager, "_remote_credential_policy", credential_policy)
        catalog = RemoteAcpCatalog(
            manager._remote_acp_targets, bindings=cfg.remote_acp_bindings,
            check_auth=credential_policy.bind,
        )
        setattr(manager, "_remote_acp_catalog", catalog)
        manager._consumer_telemetry = consumer
        consumer.attach_manager(manager)
        for session in manager.list_sessions():
            consumer.bind(session)

        if private_legacy_runtime:
            return manager

        from .db_end_retirement import exact_end_operation_db
        from .core_v2.facade import (
            core_v2_enabled_from_env,
            create_core_v2_facade,
        )
        from .core_v2.session_view import SessionRegistryStore

        v2_enabled = core_v2_enabled_from_env()
        v2_db_path = exact_end_operation_db(db.db_path)
        should_wrap = v2_enabled
        if not should_wrap and v2_db_path.exists():
            probe = SessionRegistryStore(v2_db_path)
            try:
                should_wrap = probe.has_any_sessions()
            finally:
                probe.close()
        if should_wrap:
            return cast(
                "SessionManager",
                create_core_v2_facade(
                    legacy_manager=manager,
                    db_path=v2_db_path,
                    enabled=v2_enabled,
                ),
            )
        return manager


def bind_exact_end_writer_route(manager: SessionManager) -> None:
    from functools import partial

    from .config import config_dir
    from .core_v2.facade import CoreV2SessionFacade
    from .db_end_retirement import exact_end_writer_admission

    if isinstance(manager, CoreV2SessionFacade):
        root = config_dir()
        manager.engine._store.end_writer_route = root
        manager._exact_end_recovery_guard = partial(exact_end_writer_admission, root)
