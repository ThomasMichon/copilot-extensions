"""Session start and failed-start parity cleanup helpers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from dataclasses import replace
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, TypedDict, cast

from repository_policy import AgentHostingError

from .acp_call_log import acp_call, launch_stall_details
from .caller_session import normalize_caller_session_id
from .connect import ConnectError, ConnectStage, ConnectTracker
from .events import EventLog
from .launch_activity import tracked as _launch_tracked
from .session_state import publish
from .session_status import SessionStatus
from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY
from .owned_workspace import acquire_start, prepare_session
from .session_manager import (
    _ACTIVE_STATES,
    _AcpLaunchTiming,
    _append_plugin_dirs,
    _container_claim_key,
    _container_remote_child_argv,
    _default_cwd,
    _failed_acp_handshake_command,
    _generate_name,
    _venue_workspace_cwd,
    _workspace_key,
    CodespaceClaimConflictError,
    CodespaceCoordinationRejectedError,
    ContainerClaimConflictError,
    DaemonDrainingError,
    Session,
    SessionConflictError,
    log,
)
from .transport import AgentProcess, SpawnTarget
from agent_remote_driver.session_preferences import client_preferences
from .venue_launch_policy import LaunchRefusedError
from .privileged_plugins import relay_agent, start_client
from .hosted_transport_prepare import hostable_locally

if TYPE_CHECKING:
    from .session_manager import SessionManager
    from .acp_client import AcpClient
    from .hosted_transport_launch import HostedLaunchCustody
    from .local_launch_owner import LocalLaunchOwner
    from .local_launch_preparation import PreparedLocalLaunch

_CFG = ".agent-bridge/config.yaml"  # marketplace-isolation: allow deployed-runtime-diagnostics


class _StartHostOptions(TypedDict, total=False):
    prepared_local_launch: PreparedLocalLaunch
    acquisition_launch: LocalLaunchOwner


def _core() -> Any:
    from . import session_manager as core

    return core


class _SessionStartMixin:
    """Session start and failed-start parity cleanup helpers."""

    def _find_active_session(self, ws_key: tuple[str, ...]) -> Session | None:
        """Return an existing session that occupies the given workspace key.

        A session occupies a workspace when its status is in _ACTIVE_STATES.
        Used by the concurrency guard to enforce one session per CodeSpace.
        """
        self = cast("SessionManager", self)
        for s in self._sessions.values():
            if s.status not in _ACTIVE_STATES:
                continue
            if _workspace_key(s.agent_name, s.target, s.caller_id) == ws_key:
                return s
        return None

    @_launch_tracked
    async def start_session(
        self,
        target: SpawnTarget,
        agent_name: str | None = None,
        caller_id: str | None = None,
        caller_session_id: str | None = None,
        permission_callback: Any | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        copilot_args: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        caller_owner_ref: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        parity_fault: str | None = None,
        replace_session_id: str | None = None,
        retain_container_lock_on_failure: bool = False,
        creation_session_id: str | None = None,
        creation_before_launch: Callable[[], Awaitable[None]] | None = None,
        acquisition_launch: LocalLaunchOwner | None = None,
        dispatch_origin: dict[str, Any] | None = None,
        placement_anchor_dir: str | None = None,
        allow_additional_anchor: bool = False,
        placement_guarded: bool = False,
    ) -> Session:
        """Create and start a new agent session.

        Spawns a copilot --acp --stdio subprocess, initializes the ACP protocol,
        and creates a new ACP session ready to receive prompts.
        """
        self = cast("SessionManager", self)
        if self._draining:
            raise DaemonDrainingError("session")
        from .dispatch_origin import capture

        dispatch_origin = capture(dispatch_origin, target)
        from .protocol import FAILED_ACP_HANDSHAKE_FAULT

        if parity_fault not in {None, FAILED_ACP_HANDSHAKE_FAULT}:
            raise ValueError(f"unsupported parity fault: {parity_fault}")
        if target.native_resume_id:
            raise ValueError("native resume authority cannot create a fresh conversation")
        from .acquisition_launch_owner import require_start_owner
        require_start_owner(self, target, creation_session_id, acquisition_launch)
        from .hosting_policy import require_target_hosting

        await require_target_hosting(target)
        from .acquisition_worktree_writer import require_target

        require_target(target)
        core = _core()
        # Per-session copilot args: append to the resolved target's args for
        # THIS spawn only (a fresh target copy so a shared/cached AgentConfig
        # target is never mutated). Every spawn path appends target.copilot_args,
        # so this reaches local, SSH, and command launches uniformly.
        existing_venue = target.venue if isinstance(target.venue, dict) else {}
        existing_overrides = existing_venue.get(_REQUEST_OVERRIDES_KEY)
        controller_origin = (existing_overrides if isinstance(existing_overrides, dict) else {}).get(
            "controller_worktree_origin", "explicit" if target.caller_worktree is not None else "affinity",
        )
        existing_request_env = (
            existing_overrides.get("env")
            if isinstance(existing_overrides, dict)
            else None
        )
        existing_request_args = (
            existing_overrides.get("copilot_args")
            if isinstance(existing_overrides, dict)
            else None
        )
        request_copilot_args = (
            list(existing_request_args)
            if copilot_args is None and isinstance(existing_request_args, list)
            else list(copilot_args or [])
        )
        request_env = (
            dict(existing_request_env)
            if env_overrides is None and isinstance(existing_request_env, dict)
            else dict(env_overrides or {})
        )
        if copilot_args:
            target = replace(
                target,
                copilot_args=[*target.copilot_args, *copilot_args],
            )
        from .acp_permission_posture import preapproved_target

        # Launch-only: request provenance and persisted targets never carry it.
        target = preapproved_target(target, manual_permissions=permission_callback is not None)
        privileged_relay = relay_agent(target) is not None
        if self._provider_backed_target(target) or privileged_relay:
            from . import __version__ as _bridge_version
            target = replace(
                target,
                venue={
                    **(target.venue or {}),
                    _REQUEST_OVERRIDES_KEY: {
                        **(existing_overrides if isinstance(existing_overrides, dict) else {}),
                        "env": request_env, "bridge_version": _bridge_version,
                        "copilot_args": request_copilot_args,
                        **({"mcp_servers": mcp_servers} if privileged_relay else {}),
                    },
                },
            )
        # #2178: bind the caller worktree onto the target so the worktree-resolve
        # step records it on the spawned (bridge) worktree, enabling the Picker's
        # "Jump to caller". caller_id is the caller's WORKTREE_ID (agent-bridge
        # convention); a non-worktree caller simply won't resolve in the Picker.
        if caller_id and target.caller_worktree is None and controller_origin != "explicit":
            target = replace(target, caller_worktree=caller_id)
        # resource-obligation-settlement Ph3c: carry the caller's qualified
        # ClaimRef onto the target so the worktree-resolve stamps it as the
        # bridge worktree's owner_ref (via `resolve --new --owner-ref`). The
        # carve then journals the reciprocal `worktree` claim on the caller, so
        # the caller's finalize gate sees the bridge session as an obligation and
        # the bridge worktree's finalize settles it (Phase 3a). Best-effort:
        # None (a non-worktree caller / stale runtime) simply skips it.
        if caller_owner_ref is not None and target.caller_owner_ref is None:
            target = replace(target, caller_owner_ref=caller_owner_ref)
        session_id = creation_session_id or str(uuid.uuid4())[:12]
        from .owned_workspace import arm

        target = arm(target, session_id)
        if session_id in self._sessions:
            raise ValueError("creation session already exists; reconcile its original start")
        prepared_local_launch = None
        prepared_local_cwd: str | None = None
        from .placement_locality import check_placement_before_start_async, create_session_async
        if target.type == "local":
            from .placement_admission import start_placement_kwargs
            from .placement_resume import prepare_local_launch_guarded
            from .venue_plugins import with_controller_origin

            exclude_ids = (replace_session_id,) if replace_session_id else ()
            head_cache: dict[str, Any] = {}
            await check_placement_before_start_async(
                self, target, exclude_session_ids=exclude_ids, placement_anchor_dir=placement_anchor_dir,
                allow_additional_anchor=allow_additional_anchor, agent_name=agent_name, head_cache=head_cache,
            )
            if creation_before_launch is not None and (not creation_session_id or not target.explicit_cwd):
                raise ValueError("creation preflight requires a keyed exact local target")
            if target.local_plugin_preparation or creation_before_launch is not None:
                target = cast(Callable[..., SpawnTarget], with_controller_origin)(
                    target, controller_origin,
                    caller_session_id=normalize_caller_session_id(caller_session_id),
                )
            prepared_local_launch = await prepare_local_launch_guarded(
                self, target, session_id, exclude_session_ids=exclude_ids,
                placement_anchor_dir=placement_anchor_dir, allow_additional_anchor=allow_additional_anchor,
                agent_name=agent_name, head_cache=head_cache,
            )
            if self._draining:
                raise DaemonDrainingError("session")
            if creation_before_launch is not None:
                await creation_before_launch()
            resolved_local = prepared_local_launch.resolve(target, session_id)
            prepared_local_cwd = (
                resolved_local[1] if isinstance(resolved_local, tuple) and len(resolved_local) >= 2
                else getattr(prepared_local_launch, "cwd", None)
            )
            if self._draining:
                raise DaemonDrainingError("session")
        name = _generate_name()
        now = time.time()

        # Concurrency guard: command-type (CodeSpace) agents allow only one
        # active session at a time, since they share a single checkout. This
        # check and the self._sessions registration below run synchronously
        # (no await in between), so concurrent start_session calls cannot
        # race past the guard.
        ws_key = _workspace_key(agent_name, target, caller_id)
        if ws_key is not None:
            existing = self._find_active_session(ws_key)
            if (
                existing is not None
                and existing.status == SessionStatus.STOPPED
                and not existing.acp_session_id
            ):
                # A zero-turn/failed-start incumbent has no ACP identity to
                # preserve and may carry stale provider metadata. Remove it
                # before the fresh target is registered, so the caller's new
                # provider resolution (workspace, Session Host transport,
                # launch policy) is not discarded by the workspace guard.
                log.info(
                    "Replacing stopped session %s with no ACP identity for %s",
                    existing.session_id,
                    agent_name,
                )
                await self.end_session(existing.session_id, force=True)
                existing = self._find_active_session(ws_key)
            if (
                existing is not None
                and existing.session_id != replace_session_id
            ):
                raise SessionConflictError(
                    agent_name=agent_name or "",
                    existing_session_id=existing.session_id,
                )

        session = Session(session_id, name, target, agent_name, caller_id=caller_id)
        from .acquisition_worktree_writer import current

        session.background_recovery_enabled = acquisition_launch is None and current() is None
        session.caller_session_id = normalize_caller_session_id(caller_session_id)
        # Per-session model / reasoning-effort override (agent-bridge create
        # --model/--effort). Retained on the Session so within-daemon resume /
        # reattach re-applies it (copilot ignores --model under --acp; the model
        # is set per-session via session/set_config_option -- see
        # AcpClient._apply_model_config).
        session.model_override = model
        session.effort_override = effort
        # An explicit caller-supplied mcp_servers always wins; otherwise fall
        # back to the resolved target's own declared toolset
        # (AgentConfig.mcp_servers -> SpawnTarget.mcp_servers, see
        # agent_registry.py). This is the explicit-injection workaround for
        # Copilot CLI not reliably loading a custom agent's own
        # ``mcp-servers:`` frontmatter under headless/ACP sessions
        # (github/copilot-cli#2630). Reassigning the local `mcp_servers` (not
        # just `session.mcp_servers`) so every downstream spawn call below
        # -- which reads this same local, not the Session attribute -- also
        # picks up the resolved value on this, the very first spawn.
        mcp_servers = (
            list(target.mcp_servers or [])
            if mcp_servers is None
            else list(mcp_servers)
        )
        session.mcp_servers = [dict(server) for server in mcp_servers]
        session.event_log = EventLog(
            db=self._db,
            session_id=session_id,
            worktree_id=target.worktree_id,
        )
        from .consumer_telemetry import bind as bind_consumer_telemetry

        bind_consumer_telemetry(self, session)

        # Wire ACP events into the session's event log
        def on_acp_event(event_type: str, data: dict[str, Any]) -> None:
            self._route_acp_event(session, event_type, data)

        # Rehydration must reconstruct request-owned toolsets and model/effort
        # inputs, not substitute defaults from a restarted frontend.
        config_json = (
            json.dumps({
                "mcp_servers": session.mcp_servers,
                **({"model_override": model} if model is not None else {}),
                **({"effort_override": effort} if effort is not None else {}),
                **({"dispatch_origin": dispatch_origin} if dispatch_origin is not None else {}),
            })
            if session.mcp_servers or model is not None or effort is not None or dispatch_origin is not None else None
        )
        placement_args = (
            start_placement_kwargs(
                self, target, prepared_local_cwd=prepared_local_cwd, placement_anchor_dir=placement_anchor_dir,
                allow_additional_anchor=allow_additional_anchor, replace_session_id=replace_session_id,
            ) if target.type == "local" else {}
        )
        await create_session_async(
            self._db, session_id=session_id, name=name, agent_name=agent_name,
            caller_id=caller_id, caller_session_id=session.caller_session_id,
            target_dir=target.cwd, target_type=target.type,
            status=SessionStatus.STARTING.value, now=now,
            target_json=target.to_json(), config_json=config_json,
            runtime_admission=acquisition_launch.admission if acquisition_launch is not None else None,
            background_recovery_enabled=session.background_recovery_enabled,
            **placement_args,
        )

        publish(session, status=SessionStatus.STARTING)
        codespace_start = self._is_codespace_target(target)
        if codespace_start:
            await session._codespace_ownership_lock.acquire()
        self._sessions[session_id] = session

        tracker = ConnectTracker(session.event_log.append, session_id=session_id)
        # Stage 3 (SSH connect) is patient for codespace boot, else the
        # general ssh_connect budget.
        connect_timeout = (
            self._timeouts.codespace_boot
            if target.type == "command" or target.spawn_command
            else self._timeouts.ssh_connect
        )
        client: AcpClient | None = None
        agent_proc: AgentProcess | None = None
        acp_sid: str | None = None
        hosted: HostedLaunchCustody | None = None

        async def _cleanup_failed_process_launch() -> None:
            """Reap a process-owned or locally hosted launch before terminal failure.

            A cancellation landing in a step (a loop shutdown cancels this task
            again) never skips the reap: the start then fails as cancelled.
            """
            from .committed_cleanup import run_held, step_held

            if (hosted is None or hosted.spawned is None) and agent_proc is None:
                return
            cut = client is not None and await step_held(client.shutdown)
            if hosted is not None and hosted.spawned is not None:
                try:
                    result = await hosted.reap(self, session_id, "session start failed")
                except asyncio.CancelledError:  # re-raised once the reap's worker ended
                    result, cut = hosted.reaped, True
                publish(session, client=None)
                if result is not None:
                    assert session.event_log is not None
                    session.event_log.append("failed_launch_cleanup", {
                        "pid": result["pid"], "reaped": result["reaped"],
                        **{
                            k: result[k] for k in ("signal_failed", "identity_refused")
                            if k in result
                        },
                    })
            elif agent_proc is not None:
                pid = agent_proc.pid
                # AcpClient.shutdown owns this same process, but retain the
                # AgentProcess whole-tree kill as a fallback if shutdown failed
                # or returned before a wrapper/SSH descendant exited.
                if agent_proc.alive:
                    _, killed_cut = await run_held(
                        agent_proc.kill, f"Failed launch kill for {session_id}",
                    )
                    cut = killed_cut or cut
                publish(session, client=None)
                assert session.event_log is not None
                session.event_log.append("failed_launch_cleanup", {
                    "pid": pid, "reaped": not agent_proc.alive,
                })
                log.info(
                    "Reaped failed process-owned launch for session %s (pid=%s, alive=%s)",
                    session_id, pid, agent_proc.alive,
                )
            if cut:
                if session.status is not SessionStatus.FAILED:
                    self._mark_session_failed(session, trigger="start_cancelled")
                raise asyncio.CancelledError

        owned_start = None
        try:
            owned_start = await acquire_start(session)
            cs_target = None
            # Prefer the structured provider metadata (#177); fall back to
            # shape-detecting the spawn_command for agents registered before
            # the metadata seam existed (back-compat).
            if isinstance(target.codespace, dict) and target.codespace.get("name"):
                cs_target = target.codespace
            elif target.spawn_command:
                from .session_host.codespace_transport import parse_codespace_target
                cs_target = parse_codespace_target(target.spawn_command)
            container_target = (
                target.container
                if isinstance(target.container, dict)
                and target.container.get("name")
                else None
            )
            if (
                cs_target is not None or self._is_codespace_target(target) or container_target is not None or target.local_plugin_preparation
                or (target.type == "ssh" and target.static_plugin_args is not None) or privileged_relay
                or (isinstance(target.venue, dict) and target.venue.get("transport") == "driver-exec")
            ):
                from .venue_plugins import with_controller_origin
                target = cast(Callable[..., SpawnTarget], with_controller_origin)(
                    target, controller_origin, caller_session_id=session.caller_session_id,
                )
                if (cs_target is not None or self._is_codespace_target(target)) and not replace_session_id:
                    assert target.venue is not None
                    target.venue[_REQUEST_OVERRIDES_KEY].setdefault("codespace_claim", None)
                session.target = target
                self._db.update_session_target(session_id, target.to_json(), target.cwd)
            if parity_fault:
                session.parity_fault_result = {
                    "fault": parity_fault,
                    "provider_cleanup": container_target is None,
                }

            if target.type == "local":
                # Session-Host mode: the child lives in a survivable host that
                # outlives this frontend (goal 1/3). resolve->launch host->
                # reattach over loopback->drive ACP.
                host_options: _StartHostOptions = {}
                if prepared_local_launch is not None:
                    host_options["prepared_local_launch"] = prepared_local_launch
                if acquisition_launch is not None:
                    host_options["acquisition_launch"] = acquisition_launch
                client, acp_sid = await self._connect_via_session_host(
                    target,
                    tracker=tracker,
                    session_id=session_id,
                    on_acp_event=on_acp_event,
                    permission_callback=permission_callback,
                    mcp_servers=mcp_servers,
                    model=model,
                    effort=effort,
                    **host_options,
                )
            elif container_target is not None:
                from .venue_plugins import prepare_venue_plugins, resolve_controller_cwd
                controller_cwd = await resolve_controller_cwd(target, caller_session_id=session.caller_session_id)
                # Trusted containers use the same durable far-side Session Host
                # model as CodeSpaces.  agent-containers prepares only the SSH
                # endpoint and one launch's secret-backed env command; all Host,
                # forwarding, authority, and recovery ownership stays here.
                from .relay_state import get_live_relay_port
                from .session_host.container_transport import (
                    build_container_spawner,
                    cleanup_container_session_host,
                    ensure_container_ready,
                    prepare_container_session_host,
                )
                from .session_host.spawner import RemoteSpawnCleanupPendingError

                # codespace-venue-pool Phase 2b: acquire the exclusive,
                # worktree-keyed container lease BEFORE establishing the
                # Session-Host transport -- the container counterpart to the
                # CodeSpace claim above. Degrade-safe: no owner / disabled /
                # binstub absent -> proceed unclaimed, today's behavior.
                container_claim_owner = (
                    getattr(target, "caller_worktree", None) or caller_id
                )
                core = _core()
                _claim_status, _claim_detail = core._claim_container(
                    container_target["name"], container_claim_owner or "",
                )
                if _claim_status == "conflict":
                    raise ContainerClaimConflictError(
                        container_target["name"],
                        container_claim_owner or "", _claim_detail,
                    )

                if replace_session_id:
                    self._transfer_container_lock(
                        replace_session_id,
                        session_id,
                        container_target["name"],
                    )
                else:
                    self._acquire_container_lock(
                        session_id, container_target["name"],
                    )
                prepared = None
                try:
                    await ensure_container_ready(container_target)
                    prepared = await prepare_container_session_host(
                        container_target,
                        get_live_relay_port(),
                    )
                    container_target["ssh"] = prepared["ssh"]
                    container_target["state_command"] = prepared["state_command"]
                    self._db.update_session_target(
                        session_id,
                        target.to_json(),
                        target.cwd,
                    )
                    container_spawner = build_container_spawner(
                        container_target,
                        prepared=prepared,
                        ready_timeout=self._timeouts.session_host_ready,
                        unexpected_reap_seconds=(
                            self._session_host_unexpected_reap_seconds
                        ),
                        active_reap_seconds=self._session_host_active_reap_seconds,
                        # Symmetric with the resume path (`_resume_via_new_
                        # remote_host`): when this container declares a
                        # credential-relay reverse-forward, the INITIAL launch
                        # must also refuse to admit a prompt until that relay
                        # actually answers -- not just resume. Without this, a
                        # freshly launched credential-requiring container
                        # session could silently start with no working relay
                        # and only surface the failure later, mid-turn, when a
                        # tool call needs it.
                        require_relay_ready=(
                            container_target.get("relay_remote_port")
                            is not None
                        ),
                    )
                    from .subtree_targeting import resolve_guest_workspace_folder, resolve_remote_subdir
                    remote_cwd = resolve_remote_subdir(prepared.get("workspace_folder") or resolve_guest_workspace_folder(target), target.subdir)
                    if not parity_fault:
                        async def prepare_container_child(argv: list[str]) -> list[str]:
                            plugin_dirs = await prepare_venue_plugins(
                                container_target, container_spawner.transport, cast(str, remote_cwd),
                                remote_env=prepared.get("remote_env"), controller_cwd=controller_cwd, plugin_policy=target.plugin_policy,
                            )
                            return _container_remote_child_argv(
                                container_target, prepared, plugin_dirs,
                                copilot_args=target.copilot_args, remote_cwd=remote_cwd if target.subdir else None,
                            )
                        container_spawner.prepare_child = prepare_container_child
                    client, acp_sid = await self._connect_via_session_host(
                        target,
                        tracker=tracker,
                        session_id=session_id,
                        on_acp_event=on_acp_event,
                        permission_callback=permission_callback,
                        mcp_servers=mcp_servers,
                        spawner=container_spawner,
                        remote_child_argv=_container_remote_child_argv(
                            container_target,
                            prepared,
                            [],
                            acp_command_override=(
                                _failed_acp_handshake_command()
                                if parity_fault
                                else None
                            ),
                            copilot_args=target.copilot_args, remote_cwd=remote_cwd if target.subdir else None,
                        ),
                        remote_cwd=remote_cwd, controller_cwd=controller_cwd,
                        model=model, effort=effort,
                        parity_fault_result=session.parity_fault_result,
                    )
                except Exception as exc:
                    if isinstance(exc, RemoteSpawnCleanupPendingError):
                        self._set_container_launch_pending(session_id, True)
                        with contextlib.suppress(Exception):
                            await self._recover_remote_host_records(
                                allow_wake=True,
                                session_ids={session_id},
                            )
                            provisional = self._host_index.get(session_id)
                            if provisional is not None:
                                self._reap_host_record(
                                    provisional,
                                    "incomplete container Session Host launch",
                                )
                    elif (
                        not parity_fault
                        and not retain_container_lock_on_failure
                    ):
                        claim_key = _container_claim_key(session.target)
                        if claim_key is not None:
                            core._release_container_claim(*claim_key)
                        self._release_container_lock(session_id)
                    raise
                finally:
                    if prepared is not None:
                        try:
                            cleaned = await cleanup_container_session_host(
                                container_target,
                                prepared,
                            )
                        except Exception:
                            cleaned = False
                            log.warning(
                                "Container launch-env cleanup failed for %s",
                                container_target["name"],
                                exc_info=True,
                            )
                        if session.parity_fault_result is not None:
                            session.parity_fault_result[
                                "provider_cleanup"
                            ] = cleaned
                            if (
                                cleaned
                                and session.parity_fault_result.get(
                                    "remote_authority_removed"
                                ) is True
                            ):
                                self._release_container_lock(session_id)
            elif cs_target is not None:
                from .venue_plugins import prepare_venue_plugins, resolve_controller_cwd
                controller_cwd = await resolve_controller_cwd(target, caller_session_id=session.caller_session_id)
                # CodeSpace Session-Host mode (#177): bootstrap the Host inside
                # the CodeSpace, forward its loopback endpoint, and drive ACP over
                # it -- so a host sleep/tunnel flap disconnects the front while
                # copilot keeps running on the CS and the front reattaches by
                # cursor. The relay port rides the persistent forward's -R for
                # ADO/git during a build.
                from .session_host.codespace_transport import build_codespace_spawner

                # #897 Increment B step 2: acquire the exclusive, worktree-keyed
                # claim BEFORE establishing the Session-Host transport. A
                # CodeSpace is fronted by exactly one bridge, and Session-Host
                # dispatch never runs ``agent-codespaces ssh`` (the direct-path
                # enforcement point), so this is where a second worktree
                # dispatching to an already-claimed CodeSpace is bounced instead
                # of clobbering the incumbent. Degrade-safe: no owner / disabled
                # / binstub absent -> proceed unclaimed, today's behavior.
                from .session_host.codespace_transport import codespace_launch_ownership, codespace_provider_call
                claim_owner = getattr(target, "caller_worktree", None) or caller_id or controller_cwd
                core = _core()
                assert target.venue is not None
                async with codespace_launch_ownership(
                    self, session_id, cs_target, claim_owner or "", core,
                    holder_ref=getattr(target, "caller_owner_ref", None),
                    replace_session_id=replace_session_id, retain_on_error=parity_fault is not None,
                    claim_metadata=target.venue[_REQUEST_OVERRIDES_KEY],
                    persist_claim_metadata=lambda: self._db.update_session_target(
                        session_id, target.to_json(), target.cwd,
                    ),
                ) as enter_connect:
                    from .relay_state import get_live_relay_port
                    async with codespace_provider_call(
                        core._resolve_relay_launch_env, cs_target["name"], get_live_relay_port(),
                    ) as (relay_prelude, relay_port):
                        pass
                    cs_spawner = build_codespace_spawner(
                        cs_target["name"], cs_target["repo"], relay_port=relay_port,
                        ready_timeout=self._timeouts.session_host_ready,
                        provision_prelude=relay_prelude,
                        unexpected_reap_seconds=self._session_host_unexpected_reap_seconds,
                        active_reap_seconds=self._session_host_active_reap_seconds,
                    )
                    # Resolve intent before provisioning; strict Git validation
                    # runs after relay/authenticated hooks in prepare_child.
                    from .session_host.codespace_transport import resolve_execution_workspace
                    from .subtree_targeting import apply_codespace_subtree
                    base_ws = await resolve_execution_workspace(cs_target, cs_spawner.transport)
                    remote_cwd, acp_command = apply_codespace_subtree(cs_target, base_ws, subdir=target.subdir, plugin_policy=target.plugin_policy)
                    target.codespace = cs_target
                    target.cwd = base_ws
                    self._db.update_session_target(session_id, target.to_json(), base_ws)
                    if not parity_fault:
                        from .session_host.codespace_transport import codespace_child_preparer
                        cs_spawner.prepare_child = codespace_child_preparer(
                            cs_target, cs_spawner.transport, prelude=relay_prelude,
                            controller_cwd=controller_cwd, prepare_plugins=prepare_venue_plugins,
                            append_plugin_dirs=_append_plugin_dirs,
                        )
                    if parity_fault:
                        acp_command = _failed_acp_handshake_command()
                    # Model/effort still use ACP session/set_config_option, not
                    # native CLI flags; ACP cwd matches the concrete child cd.
                    remote_argv = ["bash", "-lc", relay_prelude + acp_command]
                    enter_connect()
                    client, acp_sid = await self._connect_via_session_host(
                        target,
                        tracker=tracker,
                        session_id=session_id,
                        on_acp_event=on_acp_event,
                        permission_callback=permission_callback,
                        mcp_servers=mcp_servers,
                        spawner=cs_spawner,
                        remote_child_argv=remote_argv,
                        remote_cwd=remote_cwd, controller_cwd=controller_cwd,
                        model=model, effort=effort,
                        parity_fault_result=session.parity_fault_result,
                    )
            elif self._is_codespace_target(target):
                # A CodeSpace target MUST run under a Session Host: only then does
                # copilot's stdio belong to a survivable host on the far side, so
                # a transport drop (tunnel flap, daemon restart, credential-relay
                # TTL) merely detaches the front instead of closing the child's
                # stdio and self-cancelling its in-flight turn ("Operation
                # cancelled by user"). Session Hosts are always on (dotfiles#1478),
                # so reaching this branch means the codespace target could not be
                # resolved to a spawner -- fail loud rather than silently degrade
                # to a non-survivable process-owned session that loses in-flight
                # work on any hiccup.
                raise RuntimeError(
                    f"CodeSpace target {getattr(target, 'agent_name', None)!r} "
                    f"was detected but could not be resolved to a CodeSpace "
                    f"spawner/transport (cs_target=unresolved). Session Hosts are "
                    f"always on, so this is a resolution/configuration failure, "
                    f"not a disabled mode. Refusing to fall back to the "
                    f"process-owned (non-survivable) path."
                )
            elif hostable_locally(target):
                # A local provider command: its agent runs on this machine, so
                # it runs as the child of a local Session Host (#566).
                hosted = self._hosted_launch_custody()
                client, acp_sid = await self._connect_owned_host(
                    session, tracker=tracker, on_acp_event=on_acp_event,
                    permission_callback=permission_callback, mcp_servers=mcp_servers,
                    model=model, effort=effort, custody=hosted,
                )
            else:
                # Process-owned (front-owns-stdio) transport for SSH, elevated,
                # and container driver-exec targets (#566).
                await prepare_session(session, self._db)
                core = _core()
                agent_proc = await core.spawn(
                    target,
                    tracker=tracker,
                    connect_timeout=connect_timeout,
                    session_id=session_id,
                )

                # Stage 7: launch + initialize Copilot in ACP mode. Should be
                # fast; bound it so a hung launch fails fast.
                with tracker.stage(ConnectStage.LAUNCH_ACP):
                    timing = _AcpLaunchTiming(
                        session_id=session_id,
                        mode="process",
                        boundary=getattr(target, "type", "unknown"),
                    )
                    from .acp_defaults import prepare_caller_acp_options, resolve_local_repo_hint
                    repo_hint = await resolve_local_repo_hint(
                        target, local_cwd=getattr(target, "cwd", None),
                        caller_session_id=session.caller_session_id,
                        affinity_id=session.caller_id, remote=(target.type != "local"),
                    )
                    client_opts = await prepare_caller_acp_options(client_preferences(target), repo_hint)
                    client = core.AcpClient(
                        on_event=on_acp_event, on_permission=permission_callback,
                        model_override=model, effort_override=effort, **client_opts,
                    )
                    if permission_callback:
                        client.auto_approve = False
                    try:
                        step_started = time.monotonic()
                        launch_pid = getattr(agent_proc.proc, "pid", None)
                        with acp_call("initialize", pid=launch_pid):
                            await asyncio.wait_for(
                                start_client(client, agent_proc.proc, session),
                                timeout=self._timeouts.session_start,
                            )
                        timing.add("acp_initialize", time.monotonic() - step_started)
                        # Create ACP session -- binstub agents resolve CWD
                        # remotely, so target.cwd may be None.  The ACP spec
                        # requires an absolute path.  Prefer the venue's concrete
                        # workspace folder (container fleets surface it) so the
                        # agent runs from the repo checkout, not the home default;
                        # else derive a home-dir default.
                        base_cwd = (
                            _venue_workspace_cwd(target)
                            or target.cwd
                            or _default_cwd(target)
                        )
                        from .subtree_targeting import effective_session_cwd

                        session_cwd = effective_session_cwd(target, base_cwd) or base_cwd
                        step_started = time.monotonic()
                        with acp_call("session/new", cwd=session_cwd, pid=launch_pid):
                            acp_sid = await asyncio.wait_for(
                                client.new_session(
                                    cwd=session_cwd,
                                    mcp_servers=mcp_servers,
                                    timing_callback=timing.add,
                                ),
                                timeout=self._timeouts.session_new,
                            )
                        timing.add("session_new_total", time.monotonic() - step_started)
                        log.info("ACP launch timing: result=ok %s", timing.summary())
                    except (TimeoutError, asyncio.TimeoutError) as exc:
                        # Leave a queryable marker so a stalled launch is not a
                        # silent [starting]->[stopped] (#1468). The process-owned
                        # client captured the child's startup stderr -- include
                        # the tail.
                        with contextlib.suppress(Exception):
                            on_acp_event("acp_launch_timeout", {
                                "stage": "LAUNCH_ACP",
                                "mode": "process",
                                "handshake_timeout_s": self._timeouts.session_start,
                                "session_new_timeout_s": self._timeouts.session_new,
                                "stderr_tail": client.stderr_tail(),
                                "timing_ms": timing.step_map_ms(),
                                **launch_stall_details(client, list(target.copilot_args)),
                            })
                        log.warning("ACP launch timing: result=timeout %s", timing.summary())
                        raise ConnectError(
                            ConnectStage.LAUNCH_ACP,
                            f"Copilot ACP launch timed out "
                            f"(handshake {self._timeouts.session_start}s / "
                            f"session/new {self._timeouts.session_new}s). A cold "
                            f"session/new on a large workspace may need a larger "
                            f"budget -- raise timeouts.session_new in "
                            f"~/{_CFG} and restart the daemon.",
                            retryable=False,
                            cause=exc,
                        ) from exc
                    except Exception as exc:
                        log.warning(
                            "ACP launch timing: result=error error=%s %s",
                            type(exc).__name__,
                            timing.summary(),
                        )
                        raise

            publish(session, client=client)
            session.acp_session_id = acp_sid
            publish(session, status=SessionStatus.IDLE)
            if session.event_log:
                session.event_log.set_telemetry_identity(
                    acp_session_id=acp_sid,
                    worktree_id=target.worktree_id,
                )
            self._db.update_session_acp_id(session_id, cast(str, acp_sid))
            # Persist target with resolved values (worktree_id, cwd from plan)
            self._db.update_session_target(
                session_id, target.to_json(), target.cwd
            )
            self._db.update_session_status(
                session_id, SessionStatus.IDLE.value, time.time(), pid=session.pid
            )
            session.event_log.append("session_state_changed", {
                "status": SessionStatus.IDLE.value,
                "acp_session_id": acp_sid,
            })
            log.info(
                "Session %s (%s) started, pid=%s, acp=%s",
                session_id, name, session.pid, acp_sid,
            )
            # Phase 4a (worktree-self-knowledge): register this ACP session into
            # the agent-worktrees ground layer so the derived head is correct and
            # the worktree is not left "looking unowned" (the vision's *explicit
            # session binding* names "a spawned successor, a headless launch").
            # LOCAL worktrees only -- a remote worktree's ground layer lives on
            # its own machine. Best-effort / fail-open: never breaks a launch.
            if acquisition_launch is None and target.type == "local" and target.worktree_id and acp_sid:
                from . import worktree_lineage
                from .acquisition_worktree_writer import lineage_errors
                from .creation_worktree_writer import observe_native

                observe_native(self._db, session)
                with lineage_errors():
                    worktree_lineage.register_session(
                        target.worktree_id, acp_sid, pid=session.pid,
                        worktree_dir=target.cwd,
                    )
                if current() is not None:
                    self._set_background_recovery_enabled(session, True)
            if self._db.count_pending_prompts(session_id) > 0:
                await self._drain_pending_prompts(session)
        except asyncio.CancelledError:
            self._mark_session_failed(session, trigger="start_cancelled")
            await _cleanup_failed_process_launch()
            raise
        except AgentHostingError as exc:
            publish(session, status=SessionStatus.STOPPED)
            self._db.update_session_status(session_id, SessionStatus.STOPPED.value, time.time())
            session.event_log.append("launch_refused", {"code": exc.code, "reason": str(exc)})
            session.event_log.append("session_state_changed", {
                "status": SessionStatus.STOPPED.value, "reason": "repository_hosting_refused",
            })
            log.warning("Session %s not launched: %s", session_id, exc)
            raise
        except ConnectError as exc:
            # Structured failure: we know exactly which stage failed and
            # whether a retry could help -- never an opaque "agent died".
            await _cleanup_failed_process_launch()
            self._mark_session_failed(session, trigger="connect_failed")
            session.event_log.append("connect_failed", {
                "stage": int(exc.stage),
                "stage_name": exc.stage.name,
                "retryable": exc.retryable,
                "message": exc.detail,
            })
            session.event_log.append("error", {"message": str(exc)})
            log.error(
                "Session %s failed at stage %d/%s: %s",
                session_id, int(exc.stage), exc.stage.name, exc.detail,
                exc_info=True,
            )
        except CodespaceClaimConflictError as exc:
            # #897: the CodeSpace is exclusively held by another live worktree.
            # This is a deliberate BOUNCE, not a transport failure -- mark the
            # session FAILED with an actionable, distinguishable event so a
            # caller (or the Picker) can tell "someone else owns this box" apart
            # from an infra failure, and re-dispatch elsewhere or take over with
            # --force-claim. No claim was acquired, so there is nothing to
            # release here.
            await _cleanup_failed_process_launch()
            self._mark_session_failed(
                session, trigger="codespace_claim_conflict"
            )
            session.event_log.append("codespace_claim_conflict", {
                "codespace": exc.codespace,
                "owner": exc.owner,
                "message": exc.detail or str(exc),
            })
            session.event_log.append("error", {"message": str(exc)})
            log.warning(
                "Session %s bounced: CodeSpace '%s' is claimed by another "
                "worktree (dispatcher '%s')",
                session_id, exc.codespace, exc.owner,
            )
        except CodespaceCoordinationRejectedError as exc:
            await _cleanup_failed_process_launch()
            self._mark_session_failed(
                session, trigger="codespace_coordination_rejected"
            )
            session.event_log.append("codespace_coordination_rejected", {
                "codespace": exc.codespace,
                "owner": exc.owner,
                "message": exc.detail or str(exc),
            })
            session.event_log.append("error", {"message": str(exc)})
            log.warning(
                "Session %s blocked: CodeSpace '%s' lacks durable coordination "
                "for dispatcher '%s'",
                session_id, exc.codespace, exc.owner,
            )
        except LaunchRefusedError as exc:
            # The host's launch policy refused this worker on the CodeSpace
            # (e.g. an operator pause): a deliberate refusal, not a failure.
            await _cleanup_failed_process_launch()
            self._mark_session_failed(session, trigger="launch_refused")
            session.event_log.append("launch_refused", {
                "codespace": exc.codespace, "reason": exc.reason,
            })
            session.event_log.append("error", {"message": str(exc)})
            log.warning("Session %s not launched: %s", session_id, exc)
        except Exception as exc:
            await _cleanup_failed_process_launch()
            if current() is not None and session.acp_session_id:
                from .acquisition_worktree_writer import registration_pending

                await registration_pending(self, session)
                session.event_log.append("session_state_changed", {
                    "status": SessionStatus.STOPPED.value, "reason": "native_registration_pending",
                })
            else:
                self._mark_session_failed(session, trigger="start_exception")
            session.event_log.append("error", {"message": str(exc)})
            log.error("Failed to start session %s: %s", session_id, exc, exc_info=True)
        finally:
            if owned_start is not None:
                owned_start.release()
            if codespace_start:
                session._codespace_ownership_lock.release()

        session.touch()
        return session
