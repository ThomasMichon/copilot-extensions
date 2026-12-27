"""Session Host connection, relay, and reap helpers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import is_dataclass, replace as replace_record
from typing import TYPE_CHECKING, Any, TypedDict, cast

from agent_remote_driver.session_preferences import client_preferences
from .acp_call_log import launch_stall_details
from .acp_diagnostics import AcpConnectionClosedError, capture_acp_parse_errors, describe_truncated_child
from .committed_cleanup import finish_committed
from .connect import ConnectError, ConnectStage
from .hosted_transport_prepare import HostedLaunch, _HostedTransportMixin, child_exit_handler, spawner_stderr_tail
from .local_launch_env import is_ordinary_direct_target
from .session_manager import _AcpLaunchTiming, _default_cwd, log
from .session_host_launch_custody import UnownedLaunch, _SessionHostLaunchCustodyMixin
from .session_host_launch_fence import LaunchFencePendingError, _SessionHostLaunchFenceMixin
from .session_host_reattach import _SessionHostReattachMixin
from .session_host_retirement import _RemoteRetirementMixin

if TYPE_CHECKING:
    from collections.abc import Callable

    from .acp_client import AcpClient
    from .hosted_transport_launch import HostedLaunchCustody
    from .local_launch_owner import LocalLaunchOwner
    from .local_launch_preparation import PreparedLocalLaunch
    from .retained_session_recovery import RetainedRecovery
    from .session_manager import SessionManager
from .session_state import publish
from .transport import SpawnTarget
from .startup_progress import step


class _HostLaunchOptions(TypedDict, total=False):
    acquisition_launch: LocalLaunchOwner
    recovery_operation: RetainedRecovery
    journaled_launch: bool


def _core() -> Any:
    from . import session_manager as core

    return core


class _SessionHostConnectionMixin(
    _SessionHostLaunchCustodyMixin, _SessionHostLaunchFenceMixin, _SessionHostReattachMixin,
    _RemoteRetirementMixin,
    _HostedTransportMixin,
):
    """Session Host connection, relay, and reap helpers."""

    async def _connect_via_session_host(
        self, target: SpawnTarget, **options: Any,
    ) -> tuple[AcpClient, str]:
        """Spawn a child inside a survivable Session Host and drive ACP over the
        reattachable loopback endpoint (Session-Host mode).

        ``options`` are :meth:`_host_connection`'s. ``spawner`` selects the
        boundary seam (default :class:`LocalSpawner`; a
        :class:`CodeSpaceSpawner` bootstraps the Host inside a CodeSpace and
        stands up the ``-L`` forward). Registers the durable host index -- with
        the remote-boundary ``endpoint`` descriptor -- so a restarted frontend
        can re-forward and reattach. Teardown DETACHES (host-mode
        ``AcpClient.shutdown``), never reaping the child inadvertently -- goal 1.

        ``hosted_launch`` hosts a prepared command transport process instead of
        a local copilot launch; ``privileged_session`` binds the elevated
        relay's source context after ACP ``initialize``.

        A launch no owner holds but this caller (no ``hosted_launch``,
        ``acquisition_launch`` or ``recovery_operation``) is held by an
        :class:`~.session_host_launch_custody.UnownedLaunch` from before its
        spawn: every way this call can end without returning it -- a failure
        or cancellation of the spawn, connection setup, ACP start or
        registration, a cancellation of this task directly -- leaves it
        indexed, reaped, or retained with the pending-cleanup classification.
        Admission refuses while an earlier launch remains retained; hosted
        launch preparation checks the same fence.
        ``on_registered`` receives such a launch's index record (``None``
        without an index) once it is registered, so a caller can retire
        exactly that launch if it fails later.
        """
        session_id = options["session_id"]
        if options.get("hosted_launch") is None:
            from .hosted_transport_prepare import settle_local_launch_for_admission

            await settle_local_launch_for_admission(cast("SessionManager", self), session_id)
        custody = None if any(
            options.get(owner) is not None
            for owner in ("hosted_launch", "acquisition_launch", "recovery_operation")
        ) else UnownedLaunch(self, session_id, options.get("parity_fault_result"))
        # Called through the class: tests drive this with a bare manager double.
        connect = _SessionHostConnectionMixin._host_connection
        if custody is None:
            return await connect(self, target, custody=None, **options)
        try:
            return await connect(self, target, custody=custody, **options)
        except BaseException as exc:
            await custody.roll_back(exc)
            raise

    async def _host_connection(
        self,
        target: SpawnTarget,
        *,
        custody: UnownedLaunch | None,
        tracker: Any,
        session_id: str,
        on_acp_event: Any,
        permission_callback: Any | None,
        mcp_servers: list[dict[str, Any]] | None = None,
        spawner: Any | None = None,
        remote_child_argv: list[str] | None = None,
        remote_cwd: str | None = None,
        load_session_id: str | None = None,
        model: str | None = None, effort: str | None = None,
        resume_preferences: dict[str, str] | None = None,
        parity_fault_result: dict[str, Any] | None = None,
        prepared_local_launch: PreparedLocalLaunch | None = None,
        acquisition_launch: LocalLaunchOwner | None = None,
        recovery_operation: RetainedRecovery | None = None,
        hosted_launch: HostedLaunch | None = None,
        privileged_session: Any | None = None,
        suppress_replay: bool = True,
        keep_auto_approve: bool = False,
        session_cwd: str | None = None,
        controller_cwd: str | None = None,
        on_registered: Callable[[Any], None] | None = None,
    ) -> tuple[AcpClient, str]:
        """:meth:`_connect_via_session_host` under ``custody`` (``None`` for an owned launch)."""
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
        if custody is not None:
            custody.spawner = spawner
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
            # The owner removes retired instruction copies before the child can
            # discover files.
            if work_dir and os.path.isdir(work_dir):
                from .local_static_preparation import prepare_for_launch

                try:
                    await step("instruction-sync", prepare_for_launch(work_dir))
                except Exception:
                    log.warning("Local guidance refresh failed before spawn", exc_info=True)

        preference_options = client_preferences(target, self._db, session_id)
        read_local_settings = (
            preference_options["preference_source"] == "target-settings"
            and not (load_session_id or preference_options.get("confirmed_preferences"))
            and type(spawner) is LocalSpawner and is_ordinary_direct_target(target)
            and hosted_launch is None and remote_child_argv is None
            and privileged_session is None
        )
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

        journaled = cold_outages.latest(self._db, session_id) is not None
        if journaled:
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
            local_preferences = None
            if read_local_settings:
                from .local_acp_preferences import require_local_execution_preferences

                local_preferences = await step("local-preference-resolution", require_local_execution_preferences(
                    args, child_env, timeout=self._timeouts.session_start, on_event=on_acp_event,
                    requested={"model": model, "reasoning_effort": effort,
                               "context": preference_options.get("context_override")},
                ))
                # The actual child environment is authoritative for local
                # profile choices, including variables removed by the Host.
                preference_options.update(
                    local_target_settings=True, launch_preferences={}, provider_intent=False,
                )
            step_started = time.monotonic()
            if remote_child_argv is None and hosted_launch is None:
                require_path_hosting(work_dir)
            elif hosted_launch is None or not hosted_launch.policy_checked:
                await require_target_hosting(target)
            if recovery_operation is not None:
                recovery_operation.require_current()
            from .retained_session_recovery import permission_held

            # Recovery and a durable permission hold always require manual
            # resolution; ``keep_auto_approve`` only spares a supplied callback.
            # Settled before the Host spawns: an owner registers the launch,
            # with its posture, while spawning.
            manual_permissions = bool(
                recovery_operation is not None or permission_held(self._db, target)
                or (permission_callback and not keep_auto_approve)
            )
            host_options: _HostLaunchOptions = {}
            if acquisition_launch is not None:
                acquisition_launch.manual_permissions = manual_permissions
                host_options["acquisition_launch"] = acquisition_launch
            if recovery_operation is not None:
                host_options["recovery_operation"] = recovery_operation
            if journaled and custody is not None and isinstance(spawner, LocalSpawner):
                # Its durable launching entry holds a cold replacement: a
                # cancellation returns at once, leaving the launch in the
                # drain census until it is reconciled.
                host_options["journaled_launch"] = True
            if hosted_launch is not None:
                from .hosted_transport_prepare import require_hosted_spawn_slot
                from .local_retirement_evidence import empty_slot_guard

                guard = empty_slot_guard(session_id)
                await cast("HostedLaunchCustody", spawner).prepare_stderr(session_id)
                await require_hosted_spawn_slot(self, session_id, recheck=True, expected_guard=guard)
            spawning = spawner.spawn(
                args, cwd=work_dir, env=child_env, session_id=session_id,
                **host_options,
            )
            spawned = await step("session-host-start", (
                spawning if custody is None else custody.spawn(spawning)
            ))
            timing.add("host_spawn", time.monotonic() - step_started)
            # The start tokens a hosted record carries are the ones its custody
            # pinned at spawn, never re-read after the handshake below.
            spawn_identity: dict[str, Any] = (
                dict(cast("HostedLaunchCustody", spawner).launch_identity(spawned))
                if hosted_launch is not None else {}
            )
            sock = streams = None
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
            if custody is not None:
                custody.sock = sock
            if hosted_launch is not None:  # Its custody closes it on any failure.
                cast("HostedLaunchCustody", spawner).retain_connection(sock)
            if acquisition_launch is not None:
                acquisition_launch._socket = sock
            if recovery_operation is not None:
                recovery_operation.socket = sock
            timing.add("host_connect", time.monotonic() - step_started)
            step_started = time.monotonic()
            hello = await step(
                "session-host-attach", sock.attach(0, nonce=spawned.nonce.encode()),
            )
            timing.add("host_attach", time.monotonic() - step_started)
            step_started = time.monotonic()
            streams = await step("session-host-streams", open_acp_streams(sock))
            if custody is not None:
                custody.streams = streams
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


                preference_options["local_target_settings"] = True
            from .acp_defaults import prepare_caller_acp_options, resolve_local_repo_hint
            core = _core()
            if load_session_id and preference_options.get("confirmed_preferences"):
                client_opts = dict(preference_options)
            else:
                recorded_session = getattr(self, "get_session", lambda _sid: None)(session_id)
                repo_hint = await resolve_local_repo_hint(
                    target, local_cwd=(session_cwd or work_dir), controller_cwd=controller_cwd,
                    caller_session_id=getattr(recorded_session, "caller_session_id", None),
                    affinity_id=getattr(recorded_session, "caller_id", None),
                    remote=(remote_child_argv is not None),
                )
                client_opts = await prepare_caller_acp_options(preference_options, repo_hint)
            client = core.AcpClient(
                on_event=on_acp_event, on_permission=permission_callback,
                model_override=model, effort_override=effort, resume_preferences=resume_preferences,
                target_preferences=(local_preferences if local_preferences is not None else getattr(hello, "preference_receipt", None)),
                **client_opts,
            )
            # Surface mid-session transport drop (loopback down, host+child alive) as disconnected (P1).
            streams.on_transport_lost = client.mark_transport_lost
            stderr_log = getattr(spawner, "stderr_log", None) if hosted_launch is not None else None
            on_child_exit = child_exit_handler(client, stderr_log, on_acp_event)
            streams.on_child_exit = on_child_exit
            client.session_host_client = sock
            if acquisition_launch is not None:
                acquisition_launch.retain_client(client)
            if recovery_operation is not None:
                publish(recovery_operation.session, client=client)
            if manual_permissions:
                client.auto_approve = False

            async def roll_back(exc: Exception) -> None:
                # Raises the pending-cleanup classification when the stop is
                # not confirmed (an unowned local launch is also retained).
                if custody is not None:
                    return await custody.roll_back(exc, "ACP initialization")
                if not await self._rollback_failed_host_launch(
                    spawner, spawned, sock, streams, session_id, parity_fault_result,
                ):
                    from .session_host.spawner import RemoteSpawnCleanupPendingError

                    raise RemoteSpawnCleanupPendingError(
                        "Session Host ACP initialization failed and "
                        f"cleanup is inconclusive for {session_id}; retaining "
                        "target ownership"
                    ) from exc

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
                    if session_cwd is None and remote_cwd is None:
                        from .subtree_targeting import effective_session_cwd

                        session_cwd = effective_session_cwd(target, target.cwd or _default_cwd(target))
                    else:
                        session_cwd = session_cwd or remote_cwd or target.cwd or _default_cwd(target)
                    if acquisition_launch is not None:
                        acquisition_launch.attach_transport(client, spawned)
                    if resume_preferences:
                        from .resume_preferences import bound_resume_preferences_timeout
                        bound_resume_preferences_timeout(client, self._timeouts.session_new)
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
                    await roll_back(exc)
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
                    exit_code = (
                        streams.child_exit_code
                        if streams.child_exit_code is not None
                        else client.host_child_exit_code
                    )
                    truncation_note = describe_truncated_child(parse_errors)
                    if acquisition_launch is not None or recovery_operation is not None:
                        if acquisition_launch is not None:
                            acquisition_launch.retain_failed_start()
                        if isinstance(exc, ConnectionError):
                            tail = (await asyncio.to_thread(spawner_stderr_tail, spawner)) or client.stderr_tail()
                            raise AcpConnectionClosedError(
                                str(exc) or "Connection closed",
                                exit_code=exit_code,
                                stderr_tail=tail,
                                truncation_note=truncation_note,
                            ) from exc
                        raise
                    await roll_back(exc)
                    if truncation_note:
                        log.error(
                            "connect[%s] stage 7/LAUNCH_ACP: %s",
                            session_id, truncation_note,
                        )
                    tail = (await asyncio.to_thread(spawner_stderr_tail, spawner)) or client.stderr_tail()
                    if isinstance(exc, ConnectionError) or truncation_note:
                        raise AcpConnectionClosedError(
                            str(exc) or "Connection closed",
                            exit_code=exit_code,
                            stderr_tail=tail,
                            truncation_note=truncation_note,
                        ) from exc
                    raise

        if acquisition_launch is not None:
            record = acquisition_launch._host_record
        elif recovery_operation is not None:
            record = recovery_operation.host_record
        else:
            extra: dict[str, Any] = {
                **({
                    **spawn_identity, "hosted_transport": hosted_launch.boundary,
                    **({"stderr_log": stderr_log} if stderr_log else {}),
                } if hosted_launch is not None else {}),
                # A later reattach (a restart has no callback) keeps this posture.
                **({"manual_permissions": True} if manual_permissions else {}),
            }
            # A hosted launch's custody reaps it on cancellation; an unowned
            # launch's custody keeps a committed record to reap it through.
            startup_custody = cast("HostedLaunchCustody", spawner) if hosted_launch is not None else None
            record = await (
                self._register_host_launch_off_loop(
                    spawned, session_id, extra,
                    **({"startup_custody": startup_custody} if startup_custody is not None else {}),
                )
                if custody is None else custody.register(extra)
            )
            if on_registered is not None and hosted_launch is None:
                on_registered(record)
        if record is not None:
            from .session_activity import host_record_launch_key

            bound_key = host_record_launch_key(record)
            if bound_key:
                with contextlib.suppress(Exception):
                    on_acp_event("host_launch_bound", {"launch_id": bound_key})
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
                await bridge_lock.write(session_id, target.worktree_id, spawned.child_pid)
        return client, acp_sid

    async def _ensure_forward(
        self,
        rec: Any,
        *,
        refresh_relays: bool = False,
        require_relay_ready: bool = False,
    ) -> None:
        """Ensure a remote-boundary Host's frontend ``-L`` forward is up.

        No-op for a non-mesh local Host (direct loopback, no forward). A record
        either of whose markers says mesh SSH is checked first, so a ``local``
        boundary or an empty endpoint never skips the checks and lets a reattach
        dial ``rec.port`` on this machine. For a CodeSpace / mesh Host,
        (re-)establishes the forward so ``rec.port`` resolves before we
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
        from .session_host.ssh_endpoint import (
            boundary_label,
            checked_mesh_endpoint,
            is_mesh_ssh,
        )

        boundary = getattr(rec, "boundary", "local")
        endpoint = getattr(rec, "endpoint", None) or {}
        # Classify before any shortcut: either marker makes a record mesh, so
        # neither a local boundary nor an empty endpoint alone skips the checks.
        mesh = is_mesh_ssh(boundary, endpoint)
        if not mesh and (boundary == "local" or not endpoint):
            return
        from .session_host.endpoints import (
            forward_from_endpoint,
            prewarm_codespace_endpoint_env,
            refresh_forward_endpoint_env,
        )

        sid = rec.session_id
        existing = self._forwards.get(sid)
        try:
            # The index stores endpoints unvalidated: a malformed mesh endpoint,
            # or one whose markers disagree, fails this attach as inconclusive
            # (SshEndpointError) before any ssh runs. The checked copy feeds the
            # forward and relays; the record's own endpoint keeps the
            # local_port bookkeeping.
            source = checked_mesh_endpoint(boundary, endpoint) if mesh else endpoint
            if existing is not None:
                # The caller holds the session's launch lock, but ``rec`` may
                # have been read before it: admit the launch before refreshing
                # (killing) the published handle, so a replacement's forward is
                # never refreshed for it. A new forward is admitted at publish.
                self._fence_launch(sid, rec)
                fwd = existing
                await refresh_forward_endpoint_env(existing, source)
                local_port = await existing.refresh()
            else:
                await prewarm_codespace_endpoint_env(source)
                fwd = forward_from_endpoint(source)
                try:
                    local_port = await fwd.establish()
                except BaseException:
                    # Unpublished, so nothing else stops it: a cancellation
                    # cutting the graceful cancel short kills it instead.
                    await self._stop_launch_handles(sid, fwd, ())
                    raise
            await self._commit_forward(rec, endpoint, fwd, local_port, new=existing is None)
            relay_source = {**source, "local_port": local_port} if mesh else rec.endpoint
            if refresh_relays:
                await self._replace_relays_from_endpoint(
                    sid,
                    relay_source,
                    require_ready=require_relay_ready,
                )
            else:
                await self._ensure_relays_from_endpoint(sid, relay_source)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # A mesh failure logs only its type.
            log.warning(
                "Failed to (re-)establish Session Host forward for %s (boundary=%s, %s)",
                sid, boundary_label(boundary, endpoint), type(exc).__name__, exc_info=not mesh,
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
                    await self._stop_launch_handles(sid, fwd, ())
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
        """Stop any prior relay owner and start supervisors from ``endpoint``.

        A mesh Host's ``endpoint`` is the checked one (``kind == "ssh"``), so
        its relays, serving probes and warnings all stay value-free.
        """
        self = cast("SessionManager", self)
        from .relay_state import get_live_relay_port
        from .session_host.endpoints import (
            CredentialRelayReadinessError,
            endpoint_serving_probe_factory,
            prewarm_codespace_endpoint_env,
            relay_forwards_from_endpoint,
            relay_ports_from_reverse_forwards,
            wait_for_relay_serving,
        )

        def live_relay_port() -> int:
            port = get_live_relay_port()
            if port is None:
                raise ValueError("Credential relay has no live host port")
            return port

        redact = endpoint.get("kind") == "ssh"
        await self._stop_relays(session_id)
        await prewarm_codespace_endpoint_env(endpoint)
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
                # Not yet published, so nothing else stops them: a further
                # cancellation cutting a graceful stop short kills them instead.
                await self._stop_launch_handles(session_id, None, (relay, *started))
                raise
            except Exception as exc:
                await self._stop_launch_handles(session_id, None, (relay,))
                if require_ready:
                    await self._stop_launch_handles(session_id, None, tuple(started))
                    if isinstance(exc, CredentialRelayReadinessError):
                        raise
                    raise CredentialRelayReadinessError(
                        "credential relay reverse-forward failed before stopped "
                        f"session {session_id} could resume"
                    ) from exc
                log.warning(
                    "Failed to start credential relay supervisor for session %s "
                    "(stage=start, %s); continuing without relay", session_id,
                    type(exc).__name__, exc_info=not redact,
                )
                continue
            started.append(relay)
        if started:
            self._relays[session_id] = started

    async def _stop_relays(self, session_id: str) -> None:
        """Stop and forget a session's credential-relay supervisors."""
        self = cast("SessionManager", self)
        await self._stop_launch_handles(session_id, None, tuple(self._relays.get(session_id, ())))

    async def _drop_forward(self, session_id: str) -> None:
        """Cancel and forget a session's remote-boundary forwards (if any)."""
        self = cast("SessionManager", self)
        await self._stop_launch_handles(
            session_id, self._forwards.get(session_id), tuple(self._relays.get(session_id, ())),
        )
        self._release_container_lock(session_id)
        self._release_unprotected_codespace_lock(session_id)

    async def _stop_launch_handles(
        self, session_id: str, fwd: Any, relays: tuple[Any, ...],
    ) -> None:
        """Stop exactly these captured handles; forget a session entry only if still them.

        Once detached nothing else owns them, so a cancellation during the
        graceful stop kills them (:func:`finish_committed`) before it is
        re-raised.
        """
        self = cast("SessionManager", self)
        self._detach_launch_handles(session_id, fwd, relays)

        async def stop() -> None:
            for relay in relays:
                with contextlib.suppress(Exception):
                    await relay.stop()
            if fwd is not None:
                with contextlib.suppress(Exception):
                    await fwd.cancel()

        await finish_committed(
            stop, lambda: self._kill_launch_handles_sync(fwd, relays),
            f"Session Host handle stop for {session_id}",
        )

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

    async def _remote_reap(self, rec: Any, endpoint: dict[str, Any]) -> bool:
        """Ask the far-side Host to stop (Host-owned); whether its exit was confirmed.

        Awaited only by an operation holding the session's launch lock. It
        releases nothing: the caller's admitted retirement settles the
        launch's targets (:meth:`_retire_reaped_record`).
        """
        return await self._remote_reap_far_side(rec, endpoint)

    async def _remote_reap_far_side(self, rec: Any, endpoint: dict[str, Any]) -> bool:
        from .session_host.remote_reap import reap_far_side_host

        return await reap_far_side_host(rec, endpoint)
