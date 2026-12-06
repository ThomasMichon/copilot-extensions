"""Session Host connection, relay, and reap helpers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import is_dataclass
from typing import TYPE_CHECKING, Any, TypedDict, cast

from agent_remote_driver.session_preferences import client_preferences
from .acp_call_log import launch_stall_details
from .acp_diagnostics import capture_acp_parse_errors, describe_truncated_child
from .connect import ConnectError, ConnectStage
from .session_manager import _AcpLaunchTiming, _default_cwd, log
from .session_host_launch_custody import _SessionHostLaunchCustodyMixin
from .session_host_reattach import _SessionHostReattachMixin

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .local_launch_owner import LocalLaunchOwner
    from .local_launch_preparation import PreparedLocalLaunch
    from .retained_session_recovery import RetainedRecovery
    from .session_manager import SessionManager
from .transport import SpawnTarget
from .startup_progress import step


class _HostLaunchOptions(TypedDict, total=False):
    acquisition_launch: LocalLaunchOwner
    recovery_operation: RetainedRecovery


def _core() -> Any:
    from . import session_manager as core

    return core


class _SessionHostConnectionMixin(_SessionHostLaunchCustodyMixin, _SessionHostReattachMixin):
    """Session Host connection, relay, and reap helpers."""

    async def _connect_via_session_host(
        self,
        target: SpawnTarget,
        *,
        tracker: Any,
        session_id: str,
        on_acp_event: Any,
        permission_callback: Any | None,
        mcp_servers: list[dict[str, Any]] | None = None,
        spawner: Any | None = None,
        remote_child_argv: list[str] | None = None,
        remote_cwd: str | None = None,
        load_session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        parity_fault_result: dict[str, Any] | None = None,
        prepared_local_launch: PreparedLocalLaunch | None = None,
        acquisition_launch: LocalLaunchOwner | None = None,
        recovery_operation: RetainedRecovery | None = None,
    ) -> tuple[AcpClient, str]:
        """Spawn a child inside a survivable Session Host and drive ACP over the
        reattachable loopback endpoint (Session-Host mode).

        ``spawner`` selects the boundary seam (default :class:`LocalSpawner`; a
        :class:`CodeSpaceSpawner` bootstraps the Host inside a CodeSpace and
        stands up the ``-L`` forward). Registers the durable host index -- with
        the remote-boundary ``endpoint`` descriptor -- so a restarted frontend
        can re-forward and reattach. Teardown DETACHES (host-mode
        ``AcpClient.shutdown``), never reaping the child inadvertently -- goal 1.
        """
        from .session_host.acp_adapter import open_acp_streams
        self = cast("SessionManager", self)
        from agent_remote_driver.session_host.client import SessionHostClient
        from .session_host.spawner import LocalSpawner
        from .transport import resolve_local_launch
        from .hosting_policy import require_path_hosting, require_target_hosting

        await require_target_hosting(target)

        if spawner is None:
            spawner = LocalSpawner(
                unexpected_reap_seconds=self._session_host_unexpected_reap_seconds,
                active_reap_seconds=self._session_host_active_reap_seconds,
                ready_timeout=self._timeouts.session_host_ready,
            )
        spawner = cast(Any, spawner)
        if acquisition_launch is not None:
            if type(spawner) is not LocalSpawner or remote_child_argv is not None:
                raise ValueError("Original acquisition requires the actual local Host spawner")
            session = self.get_session(session_id)
            if session is None:
                raise ValueError("Original acquisition lost its Bridge session")
            acquisition_launch.bind(self, session, target)
        if recovery_operation is not None:
            if (
                type(spawner) is not LocalSpawner or remote_child_argv is not None
                or acquisition_launch is not None
                or recovery_operation.manager is not self
                or recovery_operation.session.session_id != session_id
                or load_session_id != recovery_operation.request.native_session_id
            ):
                raise ValueError("Retained recovery requires its original local Host and native session")
            recovery_operation.require_current()

        timing = _AcpLaunchTiming(
            session_id=session_id,
            mode="session-host",
            boundary=getattr(spawner, "boundary", "unknown"),
        )

        env: dict[str, str] | None
        if remote_child_argv is not None:
            # Remote boundary (CodeSpace/mesh): the child runs on the FAR side,
            # so there is no local worktree to resolve -- the Spawner is handed
            # the remote copilot argv + remote cwd directly, and the far-side
            # Session Host owns copilot's stdio as a clean local pipe there.
            args, work_dir, env = remote_child_argv, remote_cwd, {}
        else:
            args, work_dir, env = (
                prepared_local_launch.resolve(target, session_id)
                if prepared_local_launch is not None
                else await step("worktree-preparation", resolve_local_launch(
                    target, tracker=tracker, session_id=session_id,
                ))
            )
            require_path_hosting(work_dir)
            if work_dir and not target.cwd:
                target.cwd = work_dir
            # Final composition precedes publication; the owner reuses only
            # current generation evidence, before the child can discover files.
            if work_dir and os.path.isdir(work_dir):
                from .local_static_preparation import prepare_for_launch

                try:
                    await step("instruction-sync", prepare_for_launch(work_dir))
                except Exception:
                    log.warning("Local guidance refresh failed before spawn", exc_info=True)

        preference_options = client_preferences(target, self._db, session_id)
        from .container_preference_launch import (
            bind_launch_purpose, verify_launch_receipt, verify_selected_instance,
        )

        expected_instance = (getattr(target, "venue", None) or {}).get("instance_id")
        preserving = bool(
            load_session_id or preference_options.get("confirmed_preferences") or model
            or preference_options.get("launch_preferences", {}).get("model")
            or preference_options.get("provider_intent")
        )
        args = bind_launch_purpose(args, preference_options["preference_source"], preserving=preserving)
        verify_selected_instance(args, expected_instance)
        prepare_child = getattr(spawner, "prepare_child", None)
        if prepare_child is not None:

            async def prepare_bound_child(argv: list[str]) -> list[str]:
                prepared = await step("plugin-sync", prepare_child(argv))
                bound = bind_launch_purpose(
                    prepared, preference_options["preference_source"], preserving=preserving,
                )
                verify_selected_instance(bound, expected_instance)
                return bound

            setattr(spawner, "prepare_child", prepare_bound_child)
        from . import cold_outages

        if cold_outages.latest(self._db, session_id) is not None:
            cold_outages.revalidate_launch(self, session_id)
        with tracker.stage(ConnectStage.LAUNCH_ACP):
            # Tag the child's environment with its own bridge session id so a
            # command the agent runs (e.g. an in-session `test-chamber services
            # agent-bridge update`) can tell the drain to spare THIS session --
            # cancelling the turn running the update would abort the update
            # (#1790). Any descendant process inherits it.
            child_env = dict(env or {})
            child_env["AGENT_BRIDGE_SESSION_ID"] = session_id
            # Bootstrap the Session Host through the boundary Spawner seam (P2a).
            # The seam is boundary-agnostic: LocalSpawner binds a loopback port
            # directly; CodeSpaceSpawner ships+launches the Host on the CS and
            # stands up an -L forward so the frontend below still dials
            # 127.0.0.1:<local_port>. spawn() blocks briefly on host readiness,
            # so it is already off-loop.
            step_started = time.monotonic()
            if remote_child_argv is None:
                require_path_hosting(work_dir)
            else:
                await require_target_hosting(target)
            if recovery_operation is not None:
                recovery_operation.require_current()
            host_options: _HostLaunchOptions = {}
            if acquisition_launch is not None:
                host_options["acquisition_launch"] = acquisition_launch
            if recovery_operation is not None:
                host_options["recovery_operation"] = recovery_operation
            spawned = await step("session-host-start", spawner.spawn(
                args, cwd=work_dir, env=child_env, session_id=session_id,
                **host_options,
            ))
            timing.add("host_spawn", time.monotonic() - step_started)
            # Retain a remote-boundary forward so reattach can refresh it and
            # teardown can cancel it.
            if getattr(spawned, "forward", None) is not None:
                self._forwards[session_id] = spawned.forward
            relays = getattr(spawned, "relay", None)
            if relays is not None:
                if not isinstance(relays, (list, tuple, set)):
                    relays = [relays]
                relays = list(relays)
                if relays:
                    self._relays[session_id] = relays
            step_started = time.monotonic()
            sock = await step(
                "session-host-connect", SessionHostClient.connect(port=spawned.local_port),
            )
            if acquisition_launch is not None:
                acquisition_launch._socket = sock
            if recovery_operation is not None:
                recovery_operation.socket = sock
            timing.add("host_connect", time.monotonic() - step_started)
            step_started = time.monotonic()
            hello = await step("session-host-attach", sock.attach(0, nonce=spawned.nonce.encode()))
            timing.add("host_attach", time.monotonic() - step_started)
            step_started = time.monotonic()
            streams = await step("session-host-streams", open_acp_streams(sock))
            if acquisition_launch is not None:
                acquisition_launch._streams = streams
            if recovery_operation is not None:
                recovery_operation.streams = streams
            timing.add("host_streams", time.monotonic() - step_started)

            async def _closer() -> None:
                await streams.aclose()
                await sock.close()

            core = _core()
            client = core.AcpClient(
                on_event=on_acp_event,
                on_permission=permission_callback,
                model_override=model,
                effort_override=effort,
                target_preferences=getattr(hello, "preference_receipt", None),
                **preference_options,
            )
            # Surface a mid-session transport drop (loopback socket down, host +
            # child alive) as ``disconnected`` so the reattach driver fires (P1).
            streams.on_transport_lost = client.mark_transport_lost
            streams.on_child_exit = client.mark_host_child_exited
            # Retain the host control channel so the manager can push STATUS
            # (reapable) / DETACH (graceful) for host self-reap (#51).
            client.session_host_client = sock
            if acquisition_launch is not None:
                acquisition_launch.retain_client(client)
            if recovery_operation is not None:
                recovery_operation.session.client = client
            from .retained_session_recovery import permission_held

            if permission_callback or recovery_operation is not None or permission_held(self._db, target):
                client.auto_approve = False
            with capture_acp_parse_errors() as parse_errors:
                try:
                    verify_launch_receipt(
                        args, getattr(hello, "preference_receipt", None), expected_instance,
                    )
                    step_started = time.monotonic()
                    await step("acp-initialize", asyncio.wait_for(
                        client.start_streams(
                            streams.reader, streams.writer,
                            child_pid=spawned.child_pid, closer=_closer,
                        ),
                        timeout=self._timeouts.session_start,
                    ))
                    timing.add("acp_initialize", time.monotonic() - step_started)
                    if streams.child_exit_code is not None:
                        client.mark_host_child_exited(streams.child_exit_code)
                        raise ConnectionError(
                            "Session Host child exited during ACP startup "
                            f"(code={streams.child_exit_code})"
                        )
                    session_cwd = remote_cwd or target.cwd or _default_cwd(target)
                    if acquisition_launch is not None:
                        acquisition_launch.attach_transport(client, spawned)
                    if load_session_id:
                        step_started = time.monotonic()
                        if recovery_operation is not None:
                            recovery_operation.require_current()
                        await step("native-session-load", asyncio.wait_for(
                            client.load_session(
                                cwd=session_cwd,
                                session_id=load_session_id,
                                mcp_servers=mcp_servers,
                                timing_callback=timing.add,
                                **({"acquisition_launch": acquisition_launch} if acquisition_launch is not None else {}),
                                **({"recovery_operation": recovery_operation} if recovery_operation is not None else {}),
                            ),
                            timeout=self._timeouts.session_new,
                        ))
                        timing.add("session_load_total", time.monotonic() - step_started)
                        acp_sid = load_session_id
                    else:
                        step_started = time.monotonic()
                        acp_sid = await step("native-session-new", asyncio.wait_for(
                            client.new_session(
                                cwd=session_cwd,
                                mcp_servers=mcp_servers,
                                timing_callback=timing.add,
                                **({"acquisition_launch": acquisition_launch} if acquisition_launch is not None else {}),
                            ),
                            timeout=self._timeouts.session_new,
                        ))
                        timing.add("session_new_total", time.monotonic() - step_started)
                    log.info("ACP launch timing: result=ok %s", timing.summary())
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    # Leave a queryable marker so a stalled session-host resume/launch
                    # is not a silent [starting]->[stopped] (#1468). The child's
                    # stderr lives in the Session Host here (not this frontend), so
                    # the tail is empty -- the always-logged child stderr carries it.
                    with contextlib.suppress(Exception):
                        on_acp_event("acp_launch_timeout", {
                            "stage": "LAUNCH_ACP",
                            "mode": "session-host",
                            "handshake_timeout_s": self._timeouts.session_start,
                            "session_new_timeout_s": self._timeouts.session_new,
                            "timing_ms": timing.step_map_ms(),
                            **launch_stall_details(client, list(target.copilot_args)),
                        })
                    log.warning("ACP launch timing: result=timeout %s", timing.summary())
                    if recovery_operation is not None:
                        raise ConnectError(
                            ConnectStage.LAUNCH_ACP, "Retained native recovery timed out; "
                            "Host and child custody remain held, inspect without replay",
                            retryable=False, cause=exc,
                        ) from exc
                    if acquisition_launch is not None:
                        acquisition_launch.retain_failed_start()
                        raise ConnectError(
                            ConnectStage.LAUNCH_ACP, "Original local startup timed out; "
                            "Host and child custody remain held, do not retry",
                            retryable=False, cause=exc,
                        ) from exc
                    cleanup_confirmed = await self._rollback_failed_host_launch(
                        spawner,
                        spawned,
                        sock,
                        streams,
                        session_id,
                        parity_fault_result,
                    )
                    if not cleanup_confirmed:
                        from .session_host.spawner import (
                            RemoteSpawnCleanupPendingError,
                        )

                        raise RemoteSpawnCleanupPendingError(
                            "remote Session Host ACP initialization failed and "
                            f"cleanup is inconclusive for {session_id}; retaining "
                            "target ownership"
                        ) from exc
                    raise ConnectError(
                        ConnectStage.LAUNCH_ACP,
                        f"Copilot ACP launch (session host) timed out "
                        f"(handshake {self._timeouts.session_start}s / "
                        f"session/new {self._timeouts.session_new}s). A cold "
                        f"session/new on a large workspace may need a larger "
                        f"budget -- raise timeouts.session_new in "
                        f"~/.agent-bridge/config.yaml and restart the daemon.",
                        retryable=False,
                        cause=exc,
                    ) from exc
                except Exception as exc:
                    log.warning(
                        "ACP launch timing: result=error error=%s %s",
                        type(exc).__name__,
                        timing.summary(),
                    )
                    if acquisition_launch is not None or recovery_operation is not None:
                        if acquisition_launch is not None:
                            acquisition_launch.retain_failed_start()
                        raise
                    cleanup_confirmed = await self._rollback_failed_host_launch(
                        spawner,
                        spawned,
                        sock,
                        streams,
                        session_id,
                        parity_fault_result,
                    )
                    if not cleanup_confirmed:
                        from .session_host.spawner import (
                            RemoteSpawnCleanupPendingError,
                        )

                        raise RemoteSpawnCleanupPendingError(
                            "remote Session Host ACP initialization failed and "
                            f"cleanup is inconclusive for {session_id}; retaining "
                            "target ownership"
                        ) from exc
                    truncation_note = describe_truncated_child(parse_errors)
                    if truncation_note:
                        log.error(
                            "connect[%s] stage 7/LAUNCH_ACP: %s",
                            session_id, truncation_note,
                        )
                        raise ConnectionError(f"{exc} -- {truncation_note}") from exc
                    raise

        record = (
            acquisition_launch._host_record if acquisition_launch is not None
            else recovery_operation.host_record if recovery_operation is not None
            else self._register_host_launch(spawned, session_id)
        )
        if record is not None:
            from .privileged_plugins import remember_host_launch

            remember_host_launch(self._db, target, client, record, acp_sid)
        # #4272 bridge-lock: mark this bridge-owned session's liveness as a
        # lattice file the picker reads cheaply, so a bare/bridge Copilot
        # (cwd=home) still shows ACTIVE (#1416). LOCAL boundary only -- a remote
        # child_pid is far-side, so its liveness isn't provable locally. Best-
        # effort: never breaks a launch.
        if getattr(spawned, "boundary", "local") == "local":
            from . import bridge_lock
            with contextlib.suppress(Exception):
                await bridge_lock.write(
                    session_id, target.worktree_id, spawned.child_pid)
        return client, acp_sid

    async def _ensure_forward(
        self,
        rec: Any,
        *,
        refresh_relays: bool = False,
        require_relay_ready: bool = False,
    ) -> None:
        """Ensure a remote-boundary Host's frontend ``-L`` forward is up.

        No-op for a local Host (direct loopback, no forward). For a CodeSpace /
        mesh Host, (re-)establishes the forward so ``rec.port`` resolves before we
        dial it -- the ``refresh_endpoint()`` step of the reattach driver, driven
        from the durable ``rec.endpoint`` descriptor so it works even after a
        frontend restart with no live Spawner. Refreshes an existing ``-L``
        forward (cancel + re-establish) or rebuilds one from the endpoint.

        Credential relay ``-R`` specs in the same endpoint are supervised by
        dedicated relay handles owned separately from the frontend ``-L``. A
        normal front detach/reattach leaves an existing relay alone; a daemon
        restart (no in-memory relay) re-supervises it from the descriptor.
        """
        self = cast("SessionManager", self)
        boundary = getattr(rec, "boundary", "local")
        endpoint = getattr(rec, "endpoint", None) or {}
        if boundary == "local" or not endpoint:
            return
        from .session_host.endpoints import forward_from_endpoint

        existing = self._forwards.get(rec.session_id)
        try:
            # The index stores endpoints unvalidated: a malformed mesh endpoint
            # fails this attach as inconclusive (SshEndpointError) before any
            # ssh runs. The checked copy feeds the forward and relays; the
            # record's own endpoint keeps the local_port bookkeeping below.
            source = endpoint
            if boundary == "ssh":
                from .session_host.ssh_endpoint import validate_mesh_endpoint

                source = validate_mesh_endpoint(endpoint)
            if existing is not None:
                local_port = await existing.refresh()
            else:
                fwd = forward_from_endpoint(source)
                try:
                    local_port = await fwd.establish()
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        await fwd.cancel()
                    raise
                except Exception:
                    with contextlib.suppress(Exception):
                        await fwd.cancel()
                    raise
                self._forwards[rec.session_id] = fwd
            if (
                getattr(rec, "port", None) != local_port
                or endpoint.get("local_port") != local_port
            ):
                rec.port = local_port
                endpoint["local_port"] = local_port
                rec.endpoint = endpoint
                if self._host_index is not None and is_dataclass(rec):
                    self._host_index.register(rec)
            if boundary == "ssh":
                source = {**source, "local_port": local_port}
            else:
                source = endpoint
            if refresh_relays:
                await self._replace_relays_from_endpoint(
                    rec.session_id,
                    source,
                    require_ready=require_relay_ready,
                )
            else:
                await self._ensure_relays_from_endpoint(
                    rec.session_id,
                    source,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # A mesh failure logs only its stage and type.
            log.warning(
                "Failed to (re-)establish forward for session %s (boundary=%s, %s)",
                rec.session_id, boundary, type(exc).__name__, exc_info=boundary != "ssh",
            )
            raise

    async def _ensure_relays_from_endpoint(self, session_id: str, endpoint: dict[str, Any]) -> None:
        """Start endpoint-declared relay supervisors if this daemon owns none.

        The relay is independent of frontend reattach. When a live daemon already
        owns a relay for the Session Host, leave it alone; after a daemon restart
        the in-memory owner set is empty, so this method reconstructs the relay
        from the durable endpoint. If a prior handle is present but no longer
        alive, stop/replace it to avoid double ``-R`` binds.
        """
        self = cast("SessionManager", self)
        if not (endpoint.get("reverse_forwards") or []):
            return
        existing = self._relays.get(session_id) or []
        if existing and all(getattr(relay, "is_alive", True) for relay in existing):
            return
        await self._replace_relays_from_endpoint(session_id, endpoint)

    async def _replace_relays_from_endpoint(
        self,
        session_id: str,
        endpoint: dict[str, Any],
        *,
        require_ready: bool = False,
    ) -> None:
        """Stop any prior relay owner and start supervisors from ``endpoint``."""
        self = cast("SessionManager", self)
        from .relay_state import get_live_relay_port
        from .session_host.endpoints import (
            CredentialRelayReadinessError,
            endpoint_serving_probe_factory,
            relay_forwards_from_endpoint,
            relay_ports_from_reverse_forwards,
            wait_for_relay_serving,
        )

        def live_relay_port() -> int:
            port = get_live_relay_port()
            if port is None:
                raise ValueError("Credential relay has no live host port")
            return port

        await self._stop_relays(session_id)
        reverse_forwards = list(endpoint.get("reverse_forwards") or [])
        relays = relay_forwards_from_endpoint(
            endpoint,
            host_port_resolver=live_relay_port,
            serving_probe_for_port=endpoint_serving_probe_factory(
                endpoint, timeout=self._timeouts.session_host_ready,
            ),
        )
        relay_ports = relay_ports_from_reverse_forwards(reverse_forwards)
        if require_ready and not relay_ports:
            raise CredentialRelayReadinessError(
                "credential relay is enabled but the stopped session has no "
                "recoverable reverse-forward declaration"
            )
        strict_probe_for_port = endpoint_serving_probe_factory(
            endpoint,
            fail_open=False,
            timeout=self._timeouts.session_host_ready,
        )
        started: list[Any] = []
        for relay, relay_port in zip(relays, relay_ports, strict=True):
            try:
                await relay.start()
                if require_ready:
                    try:
                        await wait_for_relay_serving(
                            strict_probe_for_port(relay_port),
                            timeout=self._timeouts.session_host_ready,
                        )
                    except Exception as exc:
                        raise CredentialRelayReadinessError(
                            "credential relay readiness probe failed for "
                            f"remote loopback port {relay_port}"
                        ) from exc
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await relay.stop()
                for prior in started:
                    with contextlib.suppress(Exception):
                        await prior.stop()
                raise
            except Exception as exc:
                with contextlib.suppress(Exception):
                    await relay.stop()
                if require_ready:
                    for prior in started:
                        with contextlib.suppress(Exception):
                            await prior.stop()
                    if isinstance(exc, CredentialRelayReadinessError):
                        raise
                    raise CredentialRelayReadinessError(
                        "credential relay reverse-forward failed before stopped "
                        f"session {session_id} could resume"
                    ) from exc
                log.warning(
                    "Failed to start credential relay supervisor for session %s "
                    "(stage=start, %s); continuing without relay", session_id,
                    type(exc).__name__, exc_info=endpoint.get("kind") != "ssh",
                )
                continue
            started.append(relay)
        if started:
            self._relays[session_id] = started

    async def _stop_relays(self, session_id: str) -> None:
        """Stop and forget a session's credential-relay supervisors."""
        self = cast("SessionManager", self)
        relays = self._relays.pop(session_id, [])
        for relay in relays:
            with contextlib.suppress(Exception):
                await relay.stop()

    async def _drop_forward(self, session_id: str) -> None:
        """Cancel and forget a session's forwards; detached before any await,
        so a replacement installed while the old ones stop is never touched."""
        self = cast("SessionManager", self)
        relays = tuple(self._relays.pop(session_id, ()))
        fwd = self._forwards.pop(session_id, None)
        self._release_container_lock(session_id)
        self._release_unprotected_codespace_lock(session_id)
        await self._stop_launch_handles(session_id, fwd, relays)

    async def _stop_launch_handles(
        self, session_id: str, fwd: Any, relays: tuple[Any, ...],
    ) -> None:
        """Stop exactly these captured handles; forget a session entry only if still them."""
        self = cast("SessionManager", self)
        if self._forwards.get(session_id) is fwd and fwd is not None:
            self._forwards.pop(session_id, None)
        current = self._relays.get(session_id)
        if current is not None and relays:
            kept = [relay for relay in current if all(relay is not old for old in relays)]
            if kept:
                self._relays[session_id] = kept
            else:
                self._relays.pop(session_id, None)
        for relay in relays:
            with contextlib.suppress(Exception):
                await relay.stop()
        if fwd is not None:
            with contextlib.suppress(Exception):
                await fwd.cancel()

    def _retire_index_launch(self, rec: Any) -> bool:
        """Retire ``rec`` only while fresh durable state holds that launch.

        ``False``: another launch is indexed; it keeps its record and locks.
        """
        self = cast("SessionManager", self)
        index = self._host_index
        if index is None or index.apply_if_current(rec.session_id, rec, None):
            return True
        return bool(index.holds_launch(rec.session_id, None))

    def _release_unprotected_codespace_lock(self, session_id: str) -> None:
        self = cast("SessionManager", self)
        from .session_manager import _codespace_claim_key

        session = self._sessions.get(session_id)
        if session is None or (
            not session._codespace_ownership_lock.locked()
            and _codespace_claim_key(session.target) is None
        ):
            self._release_codespace_lock(session_id)

    def _retire_reaped_record(self, rec: Any) -> bool:
        """Retire exactly a confirmed-reaped record; ``False``: a newer launch keeps everything."""
        self = cast("SessionManager", self)
        try:
            retired = self._retire_index_launch(rec)
        except Exception as exc:
            log.warning("Session Host index retire for %s failed (%s)",
                        rec.session_id, type(exc).__name__)
            retired = True
        if not retired:
            log.info("Session Host record for %s was replaced during its reap; "
                     "leaving the newer launch", rec.session_id)
            return False
        if getattr(rec, "boundary", None) == "ssh":  # mesh stops leave target state to us
            self._set_container_launch_pending(rec.session_id, False)
            self._release_container_lock(rec.session_id)
            self._release_unprotected_codespace_lock(rec.session_id)
        with contextlib.suppress(Exception):
            from . import bridge_lock
            bridge_lock.remove_sync(rec.session_id)
        return True

    def _reap_host_record(self, rec: Any, reason: str, *, remove_index: bool = True) -> None:
        """Reap a Session Host + its child and drop the durable index record.

        A mesh SSH record is the exception: it stays indexed and owned until
        its far-side stop is confirmed (see :meth:`_retire_mesh_record`).

        Kills the **child first** -- a POSIX SIGTERM to the host does not run its
        cleanup, so the child could otherwise orphan -- then the host, then
        removes the record. Cross-platform via ``osutil.kill_pid`` (on Windows
        ``taskkill /T`` collects the process tree, and the host's kill-on-close
        job also takes the child). Used for both the explicit-terminate reap
        (#1786) and the version-mux stranded/forced reap.
        """
        self = cast("SessionManager", self)
        from agent_remote_driver.session_host.osutil import kill_pid, reap_zombie

        log.info(
            "Reaping Session Host for session %s (host pid=%s, child pid=%s): %s",
            rec.session_id, rec.host_pid, rec.child_pid, reason,
        )
        boundary = getattr(rec, "boundary", "local")
        if boundary == "local":
            kill_pid(rec.child_pid, force=True)
            kill_pid(rec.host_pid, force=True)
            # Clear the zombie a host we parented leaves behind (no-op for a
            # reattached host that init reaps, or on Windows).
            reap_zombie(rec.child_pid)
            reap_zombie(rec.host_pid)
        else:
            # Remote (CodeSpace / mesh) boundary: host_pid/child_pid live on the
            # FAR side -- killing those pid numbers locally would hit unrelated
            # local processes. Tear down the local forward and best-effort kill
            # the remote host (its PR_SET_PDEATHSIG takes the child with it).
            self._kill_forward_sync(
                rec.session_id,
                release_container_lock=False,
            )
            self._schedule_remote_reap(rec, reason)
        if boundary == "ssh":
            # A mesh Host's record and lattice lock are retired only once its
            # stop is confirmed (see _retire_mesh_record); until then they
            # keep the target owned and block a relaunch.
            self._disconnected_reattach_failures.pop(rec.session_id, None)
            return
        if remove_index:
            try:
                if not self._retire_index_launch(rec):
                    return  # a newer launch owns the session's record and locks
            except Exception as exc:
                log.warning("Session Host index retire for %s failed (%s)",
                            rec.session_id, type(exc).__name__)
        # #4272 bridge-lock: best-effort clear the lattice lock at teardown.
        # Fire-and-forget (this reap path is sync); a lingering lock is already
        # ignored by the picker's reader once the child pid dies.
        with contextlib.suppress(Exception):
            from . import bridge_lock
            bridge_lock.remove_sync(rec.session_id)
        self._disconnected_reattach_failures.pop(rec.session_id, None)

    def _kill_forward_sync(
        self,
        session_id: str,
        *,
        release_container_lock: bool = True,
    ) -> None:
        """Best-effort synchronous teardown of session forward processes."""
        self = cast("SessionManager", self)
        self._kill_relays_sync(session_id)
        fwd = self._forwards.pop(session_id, None)
        if fwd is not None:
            proc = getattr(fwd, "_proc", None)
            if proc is not None and getattr(proc, "returncode", 0) is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        if release_container_lock:
            self._release_container_lock(session_id)
            self._release_unprotected_codespace_lock(session_id)

    def _kill_relays_sync(self, session_id: str) -> None:
        """Best-effort synchronous teardown of relay supervisors.

        Stops each supervisor's reconnect monitor and kills its whole SSH
        process tree (including a ``gh codespace ssh`` ProxyCommand child), so
        an ended or failed session's relay can never reconnect and re-wake a
        stopped CodeSpace. Other sessions' relays are untouched.
        """
        self = cast("SessionManager", self)
        for relay in self._relays.pop(session_id, []):
            stop_nowait = getattr(relay, "stop_nowait", None)
            if callable(stop_nowait):
                with contextlib.suppress(Exception):
                    stop_nowait()
                continue
            task = getattr(relay, "_monitor_task", None)
            if task is not None and not getattr(task, "done", lambda: True)():
                with contextlib.suppress(Exception):
                    task.cancel()
            proc = getattr(relay, "_proc", None)
            if proc is not None and getattr(proc, "returncode", 0) is None:
                with contextlib.suppress(Exception):
                    proc.kill()

    def _schedule_remote_reap(self, rec: Any, reason: str) -> None:
        """Fire-and-forget the stop of a detached far-side Host.

        Uses the durable endpoint's SSH config (no live Spawner needed). A mesh
        SSH Host is asked to terminate itself and its record is retired only
        once exit is confirmed (see :meth:`_retire_mesh_record`); a CodeSpace or
        container Host gets a one-shot ``kill`` over the tunnel. With no running
        loop or no endpoint nothing is scheduled: a mesh record stays indexed
        and owned, and a CodeSpace Host lingers until the CodeSpace stops --
        never fatal, and never touches a local process.
        """
        self = cast("SessionManager", self)
        endpoint = getattr(rec, "endpoint", None) or {}
        if not endpoint:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task: asyncio.Task[Any]
        if getattr(rec, "boundary", None) == "ssh":
            task = loop.create_task(self._retire_mesh_record(rec, endpoint, reason))
        else:
            task = loop.create_task(self._remote_reap(rec, endpoint))
        self._remote_reap_tasks.add(task)
        task.add_done_callback(self._remote_reap_tasks.discard)

    async def _retire_mesh_record(
        self, rec: Any, endpoint: dict[str, Any], reason: str,
    ) -> None:
        """Stop a mesh Host, then retire exactly that record if it is confirmed.

        An inconclusive stop keeps the record, its target ownership and the
        lattice lock, and marks the session so reattach and relaunch wait for
        an authoritative answer. A later explicit stop retries the stop, and
        startup recovery re-inspects the Host from the retained record.

        Both outcomes are fenced to this exact launch: if the index retired
        the record or replaced it with a newer launch while the stop was in
        flight, a late failure marks nothing, so it can never hold back a
        healthy replacement.
        """
        self = cast("SessionManager", self)
        try:
            confirmed = await self._remote_reap(rec, endpoint)
        except Exception as exc:
            log.warning(
                "Mesh Session Host stop failed for %s (%s)", rec.session_id, type(exc).__name__,
            )
            log.debug("Mesh Session Host stop failure detail", exc_info=True)
            confirmed = False
        if not confirmed:
            if not self._indexes_inspected_launch(rec.session_id, rec):
                log.info(
                    "Mesh Session Host stop for %s ended unconfirmed after its record "
                    "was retired or replaced; leaving the current record alone",
                    rec.session_id,
                )
                return
            log.warning(
                "Mesh Session Host stop for %s is inconclusive (%s); retaining its record",
                rec.session_id, reason,
            )
            self._remote_recovery_inconclusive.add(rec.session_id)
            return
        index = self._host_index
        if index is None:
            return
        with index.retiring_current(rec) as admitted:
            if not admitted:
                # Retired elsewhere or replaced by a newer launch; that owner
                # settles the session's marks, locks and handles.
                return
        self._set_container_launch_pending(rec.session_id, False)
        self._release_container_lock(rec.session_id)
        self._release_unprotected_codespace_lock(rec.session_id)
        self._remote_recovery_inconclusive.discard(rec.session_id)
        with contextlib.suppress(Exception):
            from . import bridge_lock
            bridge_lock.remove_sync(rec.session_id)

    def _indexes_inspected_launch(self, session_id: str, inspected: Any) -> bool:
        """Whether the index still holds the launch an awaited answer is about.

        ``inspected`` is the record (or ``None`` for no record) observed before
        the await; the answer comes from fresh durable state, not this
        process's cache. Without an index nothing could have replaced the
        launch. An unreadable index cannot prove a replacement, so callers
        keep their conservative (non-destructive) hold.
        """
        self = cast("SessionManager", self)
        index = self._host_index
        if index is None:
            return True
        try:
            return bool(index.holds_launch(session_id, inspected))
        except Exception as exc:
            log.warning("Session Host index check for %s failed (%s)",
                        session_id, type(exc).__name__)
            return True

    async def _remote_reap(self, rec: Any, endpoint: dict[str, Any]) -> bool:
        self = cast("SessionManager", self)
        if getattr(rec, "boundary", None) == "ssh" or (
            isinstance(endpoint, dict) and endpoint.get("kind") == "ssh"
        ):
            # Mesh machines are persistent, so their PIDs are never signalled:
            # the Host is asked to terminate its own child and exit is verified
            # read-only. Anything uncertain stays inconclusive.
            # Target locks are released by the caller once retiring this exact
            # record is admitted (see _retire_mesh_record).
            from .session_host.ssh_spawner import stop_mesh_host_record

            return bool(await stop_mesh_host_record(rec, endpoint))
        from ssh_manager import ConnectionManager, SSHConfig

        from .session_host.endpoints import ssh_config_from_endpoint

        class _StaticSource:
            def __init__(self, cfg: SSHConfig) -> None:
                self._cfg = cfg

            def get_ssh_config(self) -> SSHConfig:
                return self._cfg

            def refresh(self) -> SSHConfig:
                return self._cfg

        cfg = ssh_config_from_endpoint(endpoint)
        host = cfg.host_alias
        mgr = None
        confirmed_dead = False
        try:
            mgr = ConnectionManager()
            await mgr.ensure_connected(host, _StaticSource(cfg), [])
            # Kill the host's whole PROCESS GROUP, not just the host pid. The
            # host was launched via ``setsid`` (so it leads its own group,
            # pgid == host_pid) and the ``bash -lc`` wrapper + the copilot
            # grandchild inherit that group -- so ``kill -- -<pgid>`` takes the
            # host AND copilot in one shot, with nothing orphaned (killing only
            # host_pid would leave copilot reparented to init). Fall back to the
            # bare pid if the group send is rejected. SIGTERM first (lets copilot
            # flush), then SIGKILL as a backstop.
            pid = int(rec.host_pid)
            child_pid = int(rec.child_pid)
            result = await mgr.exec_command(
                host,
                f"kill -TERM -{pid} 2>/dev/null || kill -TERM {pid} 2>/dev/null; "
                f"sleep 1; kill -KILL -{pid} 2>/dev/null || kill -KILL {pid} "
                "2>/dev/null || true; "
                "alive() { test -r /proc/$1/stat && "
                "test \"$(awk '{print $3}' /proc/$1/stat 2>/dev/null)\" != Z; }; "
                "i=0; while { alive "
                f"{pid} || alive {child_pid}; "
                "} && test $i -lt 20; do sleep 0.1; i=$((i+1)); done; "
                f"if alive {pid} || alive {child_pid}; then exit 42; fi; "
                "printf __REAPED__",
                timeout=20.0,
            )
            confirmed_dead = (
                result.exit_code == 0
                and "__REAPED__" in (result.stdout or "")
            )
            if not confirmed_dead:
                raise RuntimeError(
                    f"remote reap could not verify process death "
                    f"(rc={result.exit_code}, output={result.stdout!r})"
                )
            log.info("Remote-reaped Session Host group for session %s (far pid=%s)",
                     rec.session_id, rec.host_pid)
        except Exception:
            log.warning(
                "Best-effort remote reap failed for session %s (far pid=%s); "
                "the detached Host will exit when the CodeSpace stops",
                rec.session_id, rec.host_pid, exc_info=True,
            )
        finally:
            if mgr is not None:
                with contextlib.suppress(Exception):
                    await mgr.disconnect(host)
            if confirmed_dead:
                self._set_container_launch_pending(rec.session_id, False)
                self._release_container_lock(rec.session_id)
                # Admission/teardown still owns the claim after the host dies.
                self._release_unprotected_codespace_lock(rec.session_id)
        return confirmed_dead
