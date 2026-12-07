"""Session Host connection, relay, and reap helpers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import is_dataclass, replace as replace_record
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, cast

from agent_remote_driver.session_preferences import client_preferences
from .acp_call_log import launch_stall_details
from .acp_diagnostics import capture_acp_parse_errors, describe_truncated_child
from .connect import ConnectError, ConnectStage
from .hosted_transport_prepare import HostedLaunch, _HostedTransportMixin, child_exit_handler, spawner_stderr_tail
from .session_manager import _AcpLaunchTiming, _default_cwd, log
from .session_host_launch_custody import _SessionHostLaunchCustodyMixin
from .session_host_launch_fence import LaunchFencePendingError, _SessionHostLaunchFenceMixin
from .session_host_reattach import _SessionHostReattachMixin
from .session_host.codespace_launch import with_private_child_settings

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .hosted_transport_launch import HostedLaunchCustody
    from .local_launch_owner import LocalLaunchOwner
    from .local_launch_preparation import PreparedLocalLaunch
    from .retained_session_recovery import RetainedRecovery
    from .session_manager import SessionManager
from .transport import SpawnTarget
from .startup_progress import step


class _RetiredLaunch(NamedTuple):
    """What a background far-side reap admits its target release against."""

    session: Any
    epoch: int | None
    launch_pending: bool


class _HostLaunchOptions(TypedDict, total=False):
    acquisition_launch: LocalLaunchOwner
    recovery_operation: RetainedRecovery


def _core() -> Any:
    from . import session_manager as core

    return core


class _SessionHostConnectionMixin(
    _SessionHostLaunchCustodyMixin, _SessionHostLaunchFenceMixin, _SessionHostReattachMixin,
    _HostedTransportMixin,
):
    """Session Host connection, relay, and reap helpers."""

    @with_private_child_settings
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
        hosted_launch: HostedLaunch | None = None,
        privileged_session: Any | None = None,
        suppress_replay: bool = True,
        keep_auto_approve: bool = False,
        session_cwd: str | None = None,
    ) -> tuple[AcpClient, str]:
        """Spawn a child inside a survivable Session Host and drive ACP over the
        reattachable loopback endpoint (Session-Host mode).

        ``spawner`` selects the boundary seam (default :class:`LocalSpawner`; a
        :class:`CodeSpaceSpawner` bootstraps the Host inside a CodeSpace and
        stands up the ``-L`` forward). Registers the durable host index -- with
        the remote-boundary ``endpoint`` descriptor -- so a restarted frontend
        can re-forward and reattach. Teardown DETACHES (host-mode
        ``AcpClient.shutdown``), never reaping the child inadvertently -- goal 1.

        ``hosted_launch`` hosts a prepared command transport process instead of
        a local copilot launch; ``privileged_session`` binds the elevated
        relay's source context after ACP ``initialize``.
        """
        from .session_host.acp_adapter import open_acp_streams
        self = cast("SessionManager", self)
        from agent_remote_driver.session_host.client import SessionHostClient
        from .session_host.spawner import LocalSpawner
        from .transport import resolve_local_launch
        from .hosting_policy import require_path_hosting, require_target_hosting

        if hosted_launch is None:
            # A prepared transport launch ran its hosting check while preparing.
            await require_target_hosting(target)

        if spawner is None:
            spawner = LocalSpawner(
                unexpected_reap_seconds=self._session_host_unexpected_reap_seconds,
                active_reap_seconds=self._session_host_active_reap_seconds,
                ready_timeout=self._timeouts.session_host_ready,
            )
        spawner = cast(Any, spawner)
        if hosted_launch is not None and (
            remote_child_argv is not None or prepared_local_launch is not None
            or acquisition_launch is not None or recovery_operation is not None
        ):
            raise ValueError("A hosted transport launch carries its own child and custody")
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
            boundary=(
                hosted_launch.boundary if hosted_launch is not None
                else getattr(spawner, "boundary", "unknown")
            ),
        )

        env: dict[str, str] | None
        if hosted_launch is not None:
            # Command transport: its pre-launch work already ran; the local
            # Host owns the prepared process's stdio.
            args, work_dir, env = list(hosted_launch.argv), hosted_launch.cwd, dict(hosted_launch.env)
        elif remote_child_argv is not None:
            # Remote boundary (CodeSpace/mesh): the child runs on the FAR side,
            # so there is no local worktree to resolve -- the Spawner is handed
            # the remote copilot argv + remote cwd directly, and the far-side
            # Session Host owns copilot's stdio as a clean local pipe there.
            args, work_dir, env = remote_child_argv, remote_cwd, dict(target.env)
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
            if hosted_launch is not None:
                from .hosted_transport_launch import host_child_env

                # Already an overlay carrying the names the Host must unset.
                child_env = host_child_env(env, session_id, complete=False)
            else:
                child_env = dict(env or {})
                child_env["AGENT_BRIDGE_SESSION_ID"] = session_id
            # Bootstrap the Session Host through the boundary Spawner seam (P2a).
            # The seam is boundary-agnostic: LocalSpawner binds a loopback port
            # directly; CodeSpaceSpawner ships+launches the Host on the CS and
            # stands up an -L forward so the frontend below still dials
            # 127.0.0.1:<local_port>. spawn() blocks briefly on host readiness,
            # so it is already off-loop.
            step_started = time.monotonic()
            if remote_child_argv is None and hosted_launch is None:
                require_path_hosting(work_dir)
            elif hosted_launch is None or not hosted_launch.policy_checked:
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
            # The start tokens a hosted record carries are the ones its custody
            # pinned at spawn, never re-read after the handshake below.
            spawn_identity: dict[str, Any] = (
                dict(cast("HostedLaunchCustody", spawner).launch_identity(spawned))
                if hosted_launch is not None else {}
            )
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
            if hosted_launch is not None:  # Its custody closes it on any failure.
                cast("HostedLaunchCustody", spawner).retain_connection(sock)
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
            if hosted_launch is not None:
                cast("HostedLaunchCustody", spawner).retain_connection(streams)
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
            stderr_log = getattr(spawner, "stderr_log", None) if hosted_launch is not None else None
            on_child_exit = child_exit_handler(client, stderr_log, on_acp_event)
            streams.on_child_exit = on_child_exit
            # Retain the host control channel so the manager can push STATUS
            # (reapable) / DETACH (graceful) for host self-reap (#51).
            client.session_host_client = sock
            if acquisition_launch is not None:
                acquisition_launch.retain_client(client)
            if recovery_operation is not None:
                recovery_operation.session.client = client
            from .retained_session_recovery import permission_held

            # Recovery and a durable permission hold always require manual
            # resolution; ``keep_auto_approve`` only spares a supplied callback.
            if (
                recovery_operation is not None or permission_held(self._db, target)
                or (permission_callback and not keep_auto_approve)
            ):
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
                        # The handler below appends a hosted child's stderr tail.
                        on_child_exit(streams.child_exit_code)
                        raise ConnectionError(
                            "Session Host child exited during ACP startup "
                            f"(code={streams.child_exit_code})"
                        )
                    if privileged_session is not None:
                        from .privileged_plugins import bind_privileged_context

                        await bind_privileged_context(client, privileged_session)
                    session_cwd = session_cwd or remote_cwd or target.cwd or _default_cwd(target)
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
                                **({} if suppress_replay else {"suppress_replay": False}),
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
                    # is not a silent [starting]->[stopped] (#1468). A hosted
                    # transport child's stderr tail comes from the Host's bounded
                    # log; a local copilot child's stderr is not captured here.
                    stall_tail = await asyncio.to_thread(spawner_stderr_tail, spawner)
                    with contextlib.suppress(Exception):
                        on_acp_event("acp_launch_timeout", {
                            "stage": "LAUNCH_ACP",
                            "mode": "session-host",
                            "handshake_timeout_s": self._timeouts.session_start,
                            "session_new_timeout_s": self._timeouts.session_new,
                            **({"stderr_tail": stall_tail} if stall_tail else {}),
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
                            "Session Host ACP initialization failed and "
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
                            "Session Host ACP initialization failed and "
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
                    tail = await asyncio.to_thread(spawner_stderr_tail, spawner)
                    if tail and isinstance(exc, ConnectionError):
                        raise ConnectionError(f"{exc}\n{tail}") from exc
                    raise

        record = (
            acquisition_launch._host_record if acquisition_launch is not None
            else recovery_operation.host_record if recovery_operation is not None
            else self._register_host_launch(
                spawned, session_id,
                {
                    **spawn_identity, "hosted_transport": hosted_launch.boundary,
                    **({"stderr_log": stderr_log} if stderr_log else {}),
                } if hosted_launch is not None else None,
            )
        )
        if hosted_launch is not None:
            # A transport child is not a local copilot: no local privileged
            # launch evidence or worktree bridge lock describes it.
            return client, acp_sid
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

        sid = rec.session_id
        existing = self._forwards.get(sid)
        try:
            if existing is not None:
                # The caller holds the session's launch lock, but ``rec`` may
                # have been read before it: admit the launch before refreshing
                # (killing) the published handle, so a replacement's forward is
                # never refreshed for it. A new forward is admitted at publish.
                self._fence_launch(sid, rec)
                fwd = existing
                local_port = await existing.refresh()
            else:
                fwd = forward_from_endpoint(endpoint)
                try:
                    local_port = await fwd.establish()
                except BaseException:
                    with contextlib.suppress(Exception):
                        await fwd.cancel()
                    raise
            await self._commit_forward(rec, endpoint, fwd, local_port, new=existing is None)
            if refresh_relays:
                await self._replace_relays_from_endpoint(
                    sid,
                    rec.endpoint,
                    require_ready=require_relay_ready,
                )
            else:
                await self._ensure_relays_from_endpoint(sid, rec.endpoint)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "Failed to (re-)establish Session Host forward for %s",
                sid, exc_info=True,
            )
            raise

    async def _commit_forward(
        self, rec: Any, endpoint: dict[str, Any], fwd: Any, local_port: int, *, new: bool,
    ) -> None:
        """Publish ``fwd`` under one fenced commit (recording a moved local port).

        The caller holds the session's launch lock, so no replacement can be
        indexed in this process meanwhile; the compare-and-set admits the
        inspected launch -- and fences out another bridge -- even when the port
        is unchanged. On refusal a newly established forward is cancelled
        unpublished and :class:`LaunchFencePendingError` propagates.
        """
        self = cast("SessionManager", self)
        sid = rec.session_id

        def publish() -> None:
            self._forwards[sid] = fwd

        unchanged = (
            getattr(rec, "port", None) == local_port and endpoint.get("local_port") == local_port
        )
        updated = {**endpoint, "local_port": local_port}
        if is_dataclass(rec) and not isinstance(rec, type):
            try:
                self._fence_launch(
                    sid, rec, apply=publish,
                    replacement=(
                        None if unchanged
                        else replace_record(rec, port=local_port, endpoint=updated)
                    ),
                )
            except LaunchFencePendingError:
                if new:
                    with contextlib.suppress(Exception):
                        await fwd.cancel()
                raise
        else:
            publish()
        if unchanged:
            return
        rec.port = local_port
        rec.endpoint = updated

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
                    "Failed to start credential relay supervisor for session %s; "
                    "continuing without relay",
                    session_id, exc_info=True,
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
        """Cancel and forget a session's remote-boundary forwards (if any)."""
        self = cast("SessionManager", self)
        await self._stop_relays(session_id)
        fwd = self._forwards.pop(session_id, None)
        if fwd is not None:
            with contextlib.suppress(Exception):
                await fwd.cancel()
        self._release_container_lock(session_id)
        self._release_unprotected_codespace_lock(session_id)

    async def _stop_launch_handles(
        self, session_id: str, fwd: Any, relays: tuple[Any, ...],
    ) -> None:
        """Stop exactly these captured handles; forget a session entry only if still them."""
        self = cast("SessionManager", self)
        self._detach_launch_handles(session_id, fwd, relays)
        for relay in relays:
            with contextlib.suppress(Exception):
                await relay.stop()
        if fwd is not None:
            with contextlib.suppress(Exception):
                await fwd.cancel()

    def _detach_launch_handles(
        self, session_id: str, fwd: Any, relays: tuple[Any, ...],
    ) -> None:
        """Forget a session's handle entries only while they are these captured ones.

        Synchronous and index-free, so a launch fence can detach them under
        the index lock before the captured handles are stopped.
        """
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

    def _release_unprotected_codespace_lock(self, session_id: str) -> None:
        self = cast("SessionManager", self)
        from .session_manager import _codespace_claim_key

        session = self._sessions.get(session_id)
        if session is None or (
            not session._codespace_ownership_lock.locked()
            and _codespace_claim_key(session.target) is None
        ):
            self._release_codespace_lock(session_id)

    def _kill_forward_sync(
        self,
        session_id: str,
        *,
        release_container_lock: bool = True,
    ) -> None:
        """Best-effort synchronous teardown of session forward processes."""
        self = cast("SessionManager", self)
        relays = tuple(self._relays.pop(session_id, ()))
        fwd = self._forwards.pop(session_id, None)
        self._kill_launch_handles_sync(fwd, relays)
        if release_container_lock:
            self._release_container_lock(session_id)
            self._release_unprotected_codespace_lock(session_id)

    def _kill_relays_sync(self, session_id: str) -> None:
        """Best-effort synchronous teardown of a session's relay supervisors."""
        self = cast("SessionManager", self)
        self._kill_launch_handles_sync(None, tuple(self._relays.pop(session_id, ())))

    @staticmethod
    def _kill_launch_handles_sync(fwd: Any, relays: tuple[Any, ...]) -> None:
        """Best-effort synchronous teardown of exactly these detached handles.

        Stops each relay supervisor's reconnect monitor and kills its whole SSH
        process tree (including a ``gh codespace ssh`` ProxyCommand child), so
        an ended or failed session's relay can never reconnect and re-wake a
        stopped CodeSpace, then kills the forward. This scans and signals
        processes, so it never runs under the index lock: callers detach the
        handles under the launch fence and kill them afterwards.
        """
        for relay in relays:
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
        if fwd is not None:
            proc = getattr(fwd, "_proc", None)
            if proc is not None and getattr(proc, "returncode", 0) is None:
                with contextlib.suppress(Exception):
                    proc.kill()

    def _schedule_remote_reap(self, rec: Any, reason: str) -> None:
        """Stop a retired far-side Host in the background, then settle its targets.

        Uses the durable endpoint's SSH config (no live Spawner needed) to run
        :meth:`_remote_reap`, a Host-owned stop, over the tunnel. Best-effort:
        if there is no running loop, the exec fails or the far side cannot
        prove the launch gone, the detached Host lingers until the CodeSpace
        stops and its targets stay held -- never fatal, and never touches a
        local process. The task runs outside the caller's session-lock hold;
        it captures the session object, its launch-lock epoch and its
        launch-pending marker here, at retirement (:meth:`_settle_remote_reap`).
        """
        self = cast("SessionManager", self)
        endpoint = getattr(rec, "endpoint", None) or {}
        if not endpoint:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        from .session_launch_lock import detached_context, launch_lock_epoch

        session = self._sessions.get(rec.session_id)
        retired = _RetiredLaunch(
            session, launch_lock_epoch(session), self._launch_pending(rec.session_id),
        )
        settle = self._settle_remote_reap(rec, endpoint, retired)
        task = detached_context().run(loop.create_task, settle)
        self._remote_reap_tasks.add(task)
        task.add_done_callback(self._remote_reap_tasks.discard)

    def _launch_pending(self, session_id: str) -> bool:
        self = cast("SessionManager", self)
        session = self._sessions.get(session_id)
        container = getattr(getattr(session, "target", None), "container", None)
        return isinstance(container, dict) and container.get("launch_pending_session_id") == session_id

    async def _settle_remote_reap(
        self, rec: Any, endpoint: dict[str, Any], retired: _RetiredLaunch,
    ) -> None:
        """Release a retired launch's targets once the far side confirms exit.

        Runs under the session lock with one fenced commit, admitted only while
        nothing could have taken the targets since the retirement: the same
        session object, no other operation has held its launch lock (the epoch
        advanced by exactly this settle's own hold), no launch-pending marker
        set since, and -- the compare-and-set -- still no launch indexed.
        Otherwise the targets stay held for the session's stop or end, so a
        replacement's ownership is never released.
        """
        self = cast("SessionManager", self)
        from .session_launch_lock import launch_lock_scope

        sid = rec.session_id
        if not await self._remote_reap_far_side(rec, endpoint):
            return
        session = retired.session
        async with launch_lock_scope(session) if session is not None else contextlib.nullcontext():
            lock = getattr(session, "_lifecycle_lock", None)
            if (
                self._sessions.get(sid) is not session
                or (session is not None and (
                    retired.epoch is None or getattr(lock, "generation", None) != retired.epoch + 1
                ))
                or (self._launch_pending(sid) and not retired.launch_pending)
            ):
                log.info("Session %s launch state changed since its retirement; "
                         "leaving its targets held", sid)
                return
            try:
                self._fence_launch(sid, None, apply=lambda: self._release_launch_targets(sid))
            except LaunchFencePendingError as exc:
                log.warning("Session %s targets stay held after its far-side reap: %s", sid, exc)

    async def _remote_reap(self, rec: Any, endpoint: dict[str, Any]) -> bool:
        """Ask the far-side Host to stop (Host-owned); whether its exit was confirmed.

        Awaited only by an operation holding the session's launch lock. It
        releases nothing: the caller's admitted retirement settles the
        launch's targets (:meth:`_retire_reaped_record`).
        """
        return await self._remote_reap_far_side(rec, endpoint)

    async def _remote_reap_far_side(self, rec: Any, endpoint: dict[str, Any]) -> bool:
        from ssh_manager import ConnectionManager, SSHConfig

        from .session_host.endpoints import ssh_config_from_endpoint
        from .session_host.remote_stop import parse_stop_verdict, remote_stop_command
        from .session_host.ssh_destination import checked_remote_path

        class _StaticSource:
            def __init__(self, cfg: SSHConfig) -> None:
                self._cfg = cfg

            def get_ssh_config(self) -> SSHConfig:
                return self._cfg

            def refresh(self) -> SSHConfig:
                return self._cfg

        nonce = str(getattr(rec, "nonce", "") or "")
        state_file = str(getattr(rec, "state_file", "") or "")
        try:
            checked_remote_path(state_file)
        except ValueError:
            state_file = ""
        if not nonce or not state_file:
            # Nothing names this launch's Host, so nothing can ask it to stop:
            # only confirm that its recorded processes and session are gone.
            nonce = state_file = ""
        cfg = ssh_config_from_endpoint(endpoint)
        host = cfg.host_alias
        mgr = None
        confirmed_dead = False
        try:
            # The bridge never signals a far-side process: the far side asks
            # this launch's own Host (authority session, nonce, boot id and
            # start time verified first) to terminate its tree, then confirms
            # the Host, its child and every member of its session are gone.
            # Anything it cannot prove is unconfirmed: this returns False and
            # every awaiting caller keeps its record and ownership.
            command = remote_stop_command(
                state_file,
                str(rec.session_id),
                nonce,
                pids=(int(rec.host_pid), int(rec.child_pid)),
                wait_seconds=10.0,
            )
            mgr = ConnectionManager()
            await mgr.ensure_connected(host, _StaticSource(cfg), [])
            result = await mgr.exec_command(host, command, timeout=20.0)
            verdict = parse_stop_verdict(result.exit_code, result.stdout)
            confirmed_dead = verdict.gone
            if confirmed_dead:
                log.info("Remote Session Host stopped for session %s (%s)",
                         rec.session_id, verdict.reason)
            else:
                log.warning(
                    "Remote Session Host stop is unconfirmed for session %s (%s)",
                    rec.session_id, verdict.reason,
                )
        except Exception as exc:
            log.warning(
                "Remote Session Host stop failed for session %s (%s)",
                rec.session_id, type(exc).__name__,
            )
        finally:
            if mgr is not None:
                with contextlib.suppress(Exception):
                    await mgr.disconnect(host)
        return confirmed_dead
