"""Session resume and resync helpers."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypedDict, cast

from repository_policy import AgentHostingError

from agent_remote_driver.session_preferences import client_preferences
from .queued_resume import maybe_queue_resume_after_stop as _maybe_queue_resume_after_stop, record_launch_refused as _record_launch_refused, require_queued_resume_stop_seq as _require_queued_resume_stop_seq
from .retained_metadata_import import MetadataImport
from .cold_outages import admitted_recovery, guarded_resume, recovery_admission
from .launch_activity import tracked as _launch_tracked
from .acp_turn_continuity import bind_legacy_untracked_recorder
from .native_session_import import NATIVE_OWNER_CALLER_PREFIX as _NATIVE_OWNER_CALLER_PREFIX, persist as _persist_native_session
from .session_state import publish
from .session_status import SessionStatus
from .acquisition_worktree_writer import session_writer
from .owned_workspace import (
    can_resume_allocation, prepare_session as prepare_owned_workspace, retains_allocation,
)
from .startup_progress import lifecycle_lock, observed, phase
from .subtree_targeting import effective_session_cwd as _effective_session_cwd
from .transport import SpawnTarget
from .turn_admission import require_resume_epoch, teardown_fence
from .privileged_plugins import CONTEXT_KEY, PrivilegedLaunchRefused, relay_agent, start_client
from .session_manager import (
    _MAX_RESUME_ROUNDS,
    _default_cwd,
    _venue_workspace_cwd,
    Session,
    log,
)

if TYPE_CHECKING:
    from .session_manager import SessionManager
    from .acp_client import AcpClient
    from .acquisition_launch_owner import AcquisitionLaunchOwner
    from .hosting_policy import SessionHostingFence
    from .retained_session_recovery import RetainedRecovery

class _ResumeHostOptions(TypedDict, total=False):
    acquisition_launch: AcquisitionLaunchOwner
    recovery_operation: RetainedRecovery


def _core() -> Any:
    from . import session_manager as core

    return core


class _SessionResumeMixin:
    """Session resume and resync helpers."""

    def import_native_session(
        self, target: SpawnTarget, native_session_id: str, *, agent_name: str | None,
        _metadata: MetadataImport | None = None,
    ) -> Session:
        """Persist a dormant owner-verified conversation without creating one."""
        self = cast("SessionManager", self)
        if self.is_draining:
            from .session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")
        worktree_id = target.worktree_id
        if not worktree_id or not target.cwd or not native_session_id:
            raise ValueError("native import requires an exact workspace and conversation")
        from .hosting_policy import require_local_target_hosting

        require_local_target_hosting(target, operation="native resume")
        return _persist_native_session(self, target, native_session_id, agent_name, worktree_id, _metadata)

    async def import_ssh_native_session(
        self, target: SpawnTarget, native_session_id: str, *, agent_name: str,
        require_current: Callable[[], Awaitable[None]],
    ) -> Session:
        """Import an ordinary dormant SSH conversation after exact owner admission."""
        self = cast("SessionManager", self)
        from .hosting_policy import require_ssh_hosting, unsupported_receiver

        worktree_id = target.worktree_id
        if (
            target.type != "ssh" or target.spawn_command or target.codespace or target.container
            or not target.cwd or not target.explicit_cwd or not worktree_id or not native_session_id
        ):
            raise unsupported_receiver(target.type, operation="native resume")
        await require_ssh_hosting(target, operation="native resume")
        await require_current()
        if self.is_draining:
            from .session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")
        return _persist_native_session(self, target, native_session_id, agent_name, worktree_id, None)

    @_launch_tracked
    @session_writer
    async def resume_session(
        self, session_id: str, permission_callback: Any | None = None, *,
        drain: bool = True, allow_recreate: bool = False, owner_native_resume: bool = False,
        acquisition_launch: AcquisitionLaunchOwner | None = None,
        recovery_operation: RetainedRecovery | None = None,
        model: str | None = None, effort: str | None = None,
    ) -> Session:
        """Recover a stopped session or an idle session with a lost transport.

        Uses AcpClient.load_session() to reattach to the persisted ACP
        session. The session is ready to receive prompts when this returns.
        A disconnected idle session remains publicly idle until recovery
        actually attaches or starts a process; transport loss is not a stop.

        ``drain`` (default True): once the session lands IDLE, deliver any
        durable ``pending_prompts`` queued for it -- this is how a queue that
        outlived a bridge/host restart is delivered when the session comes back.
        ``submit_prompt``'s auto-resume path passes ``drain=False`` because it
        runs its own prompt next and that turn's settle drains the rest, so the
        resume never starts a second concurrent turn.

        ``allow_recreate`` (default False): the **end+create last resort** of the
        resume recovery ladder (#1468). When the ``_MAX_RESUME_ROUNDS`` stop->
        resume rounds all fail (they preserve context by re-``load_session``-ing
        the SAME ACP session), a truthy ``allow_recreate`` falls back to a FRESH
        ACP session (``new_session``) under the **same bridge session id** --
        recovering a working session at the cost of prior-turn context. The
        ``send``/auto-resume path opts in; an explicit ``resume`` leaves it False
        so a resume never silently drops context.

        ``owner_native_resume`` selects exact owner-fenced worktree recovery.
        Imported native series retain that policy in their existing caller
        affinity across frontend restarts and cannot opt into recreation.
        Other provider/singleton sessions keep their existing transport.
        """
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        from .retained_session_recovery import require_resume

        require_resume(self, session)
        from .resume_preferences import normalize_resume_preferences

        requested_prefs = normalize_resume_preferences(model, effort)
        if recovery_operation is not None:
            recovery_operation.require_current()
            if drain or allow_recreate or not owner_native_resume or acquisition_launch is not None or requested_prefs:
                raise ValueError("Retained recovery cannot drain, recreate, override preferences or change launch owners")

        from .acquisition_launch_owner import require_resume_owner
        require_resume_owner(self, session, acquisition_launch, drain=drain, allow_recreate=allow_recreate)
        if requested_prefs and getattr(session, "stopping", False):
            raise ValueError(f"Session {session_id} is stopping; retry resume with preference override after stop settles")
        if not requested_prefs and (queued := _maybe_queue_resume_after_stop(
            self, session, permission_callback=permission_callback, drain=drain, allow_recreate=allow_recreate,
            owner_native_resume=owner_native_resume, acquisition_launch=acquisition_launch,
            recovery_operation=recovery_operation,
        )) is not None:
            return queued
        from .hosting_policy import require_session_hosting

        with recovery_admission(self, session_id):
            hosting_fence = await require_session_hosting(self, session, operation="resume", activate=True)
            return cast(Session, await self._resume_session_admitted(
                session_id, permission_callback, drain=drain, allow_recreate=allow_recreate,
                owner_native_resume=owner_native_resume, hosting_fence=hosting_fence,
                acquisition_launch=acquisition_launch, recovery_operation=recovery_operation,
                model=model, effort=effort,
            ))

    @admitted_recovery
    @guarded_resume
    @observed
    async def _resume_session_admitted(
        self, session_id: str, permission_callback: Any | None = None, *,
        drain: bool = True, allow_recreate: bool = False, owner_native_resume: bool = False,
        hosting_fence: SessionHostingFence, acquisition_launch: AcquisitionLaunchOwner | None = None,
        recovery_operation: RetainedRecovery | None = None,
        model: str | None = None, effort: str | None = None,
    ) -> Session:
        """Observe admitted recovery; retain fresh checks at later effect boundaries."""
        self = cast("SessionManager", self)
        from .hosting_policy import require_session_hosting, require_target_hosting
        from .resume_preferences import (
            apply_live_session_preferences, bound_resume_preferences_timeout,
            normalize_resume_preferences, persist_session_overrides,
        )

        requested_prefs = normalize_resume_preferences(model, effort)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        if session.target.type == "remote-acp":
            if requested_prefs:
                raise ValueError("Resume preference overrides are not supported for remote-acp sessions")
            if session.agent_name is None:
                raise ValueError("Remote ACP resume requires its retained agent")
            from .remote_acp_sessions import connect_remote_session
            from .remote_relationships import owned
            if owned(session):
                _require_queued_resume_stop_seq(session)
                resumed = await connect_remote_session(
                    self, session.agent_name.removeprefix("remote-acp:"),
                    cwd=session.target.cwd or "/", remote_session_id=session.acp_session_id,
                    session=session, project=session.target.project, reuse=True,
                )
                if drain:
                    await self._drain_pending_prompts(resumed)
                return resumed
            async with session._lifecycle_lock:
                require_resume_epoch(session)
                _require_queued_resume_stop_seq(session)
                if session.status != SessionStatus.STOPPED or not session.acp_session_id:
                    raise ValueError("Remote resume requires a stopped durable session")
                resumed = await connect_remote_session(
                    self, session.agent_name.removeprefix("remote-acp:"),
                    cwd=session.target.cwd or "/",
                    remote_session_id=session.acp_session_id, session=session,
                )
            if drain:
                await self._drain_pending_prompts(resumed)
            return resumed

        async with lifecycle_lock(session._lifecycle_lock), contextlib.AsyncExitStack() as resume_guards:
            require_resume_epoch(session)
            _require_queued_resume_stop_seq(session)
            if recovery_operation is not None:
                recovery_operation.require_current()
            await require_session_hosting(self, session, operation="resume", fence=hosting_fence)
            from .acquisition_launch_owner import require_resume_owner
            require_resume_owner(self, session, acquisition_launch, drain=drain, allow_recreate=allow_recreate)
            from .cold_outages import resume_policy

            cold_outage = resume_policy(self, session)
            cold_pending = cold_outage is not None and cold_outage["state"] != "reconnected"
            if cold_outage is not None:
                allow_recreate = False
                drain = False
                if cold_pending and session.target.project and not session.target.worktree_id:
                    raise ValueError("cold native recovery has no retained project workspace")
            from .acquisition_gates import assert_resume_allowed
            assert_resume_allowed(self._db, session)
            if relay_agent(session.target) is not None or CONTEXT_KEY in (session.target.venue or {}):
                allow_recreate = False
            worktree_id = session.target.worktree_id
            owner_native_resume = owner_native_resume or (
                worktree_id is not None
                and session.caller_id == _NATIVE_OWNER_CALLER_PREFIX + worktree_id
            )
            if owner_native_resume:
                allow_recreate = False
                if not session.target.project or not session.target.worktree_id or not session.acp_session_id:
                    raise ValueError("Native owner resume requires a complete workspace binding")
            if self._db.execute_read(
                "SELECT 1 FROM provider_embodiments WHERE session_id=? LIMIT 1",
                (session_id,),
            ):
                # Creation identity survives an interrupted acknowledgement too.
                allow_recreate = False
            core = _core()
            allocation_recovery = can_resume_allocation(session)
            if not session.acp_session_id and retains_allocation(session):
                allow_recreate = False
            disconnected_idle = (
                session.status == SessionStatus.IDLE
                and (session.client is None or not session.client.is_running)
                and (session._prompt_task is None or session._prompt_task.done())
            )
            if requested_prefs and session.status == SessionStatus.IDLE and not disconnected_idle:
                await apply_live_session_preferences(session, requested_prefs, manager=self)
                persist_session_overrides(self._db, session, model=model, effort=effort)
                session.touch()
                return session
            if not disconnected_idle and session.status != SessionStatus.STOPPED and not (
                allocation_recovery and session.status == SessionStatus.FAILED
            ):
                raise ValueError(
                    f"Session {session_id} is {session.status.value}, not stopped"
                )
            if not session.acp_session_id and not allow_recreate and not allocation_recovery:
                raise RuntimeError(
                    f"Session {session_id} has no ACP session ID -- cannot resume"
                )
            if cold_outage is not None:
                from .cold_outages import settle_partial_replacement

                await settle_partial_replacement(self, session)
                cold_outage = resume_policy(self, session)
            from .acquisition_worktree_writer import current, registration_pending

            self._set_background_recovery_enabled(
                session, acquisition_launch is None and current() is None and recovery_operation is None,
            )
            self._clear_disconnected_reattach_retry_state(session_id)

            async def register_retained_native() -> None:
                from . import worktree_lineage

                child_copilot_home = (session.target.env or {}).get("COPILOT_HOME")
                if current() is None:
                    if (
                        session.target.type == "local"
                        and session.target.worktree_id
                        and session.acp_session_id
                    ):
                        reg_task = asyncio.create_task(
                            asyncio.to_thread(
                                worktree_lineage.register_session,
                                session.target.worktree_id,
                                session.acp_session_id,
                                pid=session.pid,
                                worktree_dir=session.target.cwd,
                                copilot_home=child_copilot_home,
                            )
                        )
                        try:
                            await asyncio.shield(reg_task)
                        except asyncio.CancelledError:
                            with contextlib.suppress(Exception):
                                await reg_task
                            raise
                        except Exception:
                            log.debug(
                                "Ordinary local resume lineage registration failed for %s",
                                session.session_id,
                                exc_info=True,
                            )
                    return
                try:
                    if session.target.worktree_id is None or session.acp_session_id is None:
                        raise ValueError("Retained registration requires its workspace and native identity")
                    hosted = None
                    if recovery_operation is not None:
                        from .retained_load_acceptance import registration

                        hosted = registration(recovery_operation, session.client)
                    if not worktree_lineage.register_session(
                        session.target.worktree_id, session.acp_session_id,
                        pid=hosted["child"]["pid"] if hosted is not None else session.pid,
                        worktree_dir=session.target.cwd,
                        hosted_activation=hosted,
                        copilot_home=child_copilot_home,
                    ):
                        raise ValueError("Retained native registration was not confirmed")
                except Exception:
                    await registration_pending(self, session)
                    raise
                self._set_background_recovery_enabled(
                    session, acquisition_launch is None and recovery_operation is None,
                )

            # Prefer reattaching to a surviving Session Host (adopt the running
            # child + its in-flight turn) over a fresh child + load_session, so a
            # resume after a transport drop (laptop sleep / tunnel flap / SSH
            # sever) recovers the SAME work instead of abandoning a mid-turn tool
            # call (#145). Falls through to the fresh-child path below when no
            # live host survives (a genuinely dead child).
            #
            # The provider target refresh is deferred until AFTER this reattach
            # attempt. `_try_reattach_live_host` (and the `_recover_remote_host_
            # records` it drives) inspects and dials the far side using the
            # target already persisted on this session, so it needs no
            # refreshed provider data -- refreshing here provides no benefit to
            # reattach. Refreshing eagerly used to abort resume outright (and so
            # permanently block reattach) whenever the resolver could not yet
            # resolve the agent -- e.g. immediately after a daemon restart before
            # providers finish loading, or for a legacy session that predates
            # request-override provenance -- even though a perfectly
            # reattachable Session Host was waiting on the other end.
            from .placement_admission import resume_placement_guard
            resume_guards.enter_context(resume_placement_guard(self, session))
            with phase("session-host-reattach"):
                # Rule 3 before any reattach or respawn: a strict fresh read of
                # the stored launch, and any interrupted retirement finished.
                await self._admit_relaunch(session)
                reattached = (
                    acquisition_launch is None
                    and recovery_operation is None
                    and (not cold_pending or cold_outage is not None
                         and cold_outage["recovery_phase"] == "registered")
                ) and await self._try_reattach_live_host(
                    session, permission_callback=permission_callback)
            if reattached:
                if requested_prefs:
                    await apply_live_session_preferences(session, requested_prefs, manager=self)
                    persist_session_overrides(self._db, session, model=model, effort=effort)
                await register_retained_native()
                log.info(
                    "Session %s (%s) resumed by reattaching to its live "
                    "Session Host (no respawn)", session_id, session.name,
                )
                session.touch()
                if cold_pending:
                    from .cold_outages import reconnect

                    assert cold_outage is not None
                    await reconnect(self, session, cold_outage)
                return session

            with phase("provider-target"):
                if recovery_operation is None:
                    await self._refresh_provider_target(session)
                else:
                    recovery_operation.require_current()
            await require_target_hosting(session.target, operation="resume")
            from .acp_permission_posture import preapproved_target
            from .retained_session_recovery import permission_held as _permission_held

            session.target = preapproved_target(session.target, manual_permissions=bool(
                permission_callback or recovery_operation is not None
                or _permission_held(self._db, session.target)
            ))
            original_target = session.target
            resume_target = original_target
            if owner_native_resume or (cold_outage is not None and session.target.project):
                resume_target = replace(
                    session.target, native_resume_id=session.acp_session_id,
                )
            if recovery_operation is not None:
                from .acquisition_worktree_writer import current
                from .retained_session_recovery import ENVIRONMENT_KEY

                writer = current()
                if writer is None or writer.request.worktree_writer is None:
                    raise ValueError("Retained recovery lost its original Worktrees writer")
                resume_target = replace(resume_target, env={
                    **resume_target.env,
                    ENVIRONMENT_KEY: recovery_operation.environment(writer.request.worktree_writer),
                })

            publish(session, status=SessionStatus.STARTING)
            self._db.update_session_status(session_id, SessionStatus.STARTING.value, time.time())

            def on_acp_event(event_type: str, data: dict[str, Any]) -> None:
                self._route_acp_event(session, event_type, data)

            client: AcpClient | None = None
            from .acp_diagnostics import settle_pending_resume_teardown
            from .session_host.spawner import RemoteSpawnCleanupPendingError
            from .venue_launch_policy import LaunchRefusedError

            await settle_pending_resume_teardown(session, self._db)
            for attempt in range(1, _MAX_RESUME_ROUNDS + 1):
                client, agent_proc, parse_errors, succeeded, cleaned = None, None, [], False, False
                host_result: tuple[AcpClient, str] | None
                try:
                    session.target = resume_target
                    if recovery_operation is not None:
                        recovery_operation.require_current()
                    load_existing = bool(session.acp_session_id)
                    if cold_outage is not None:
                        from .cold_outages import launching

                        launching(self, session)
                    with phase("session-host-preparation"):
                        if (
                            acquisition_launch is not None or recovery_operation is not None
                            or cold_outage is not None and session.target.type == "local"
                        ):
                            from .connect import ConnectTracker

                            host_options: _ResumeHostOptions = {}
                            if acquisition_launch is not None:
                                host_options["acquisition_launch"] = acquisition_launch
                            if recovery_operation is not None:
                                host_options["recovery_operation"] = recovery_operation
                            host_result = await self._connect_via_session_host(
                                session.target, tracker=ConnectTracker(),
                                session_id=session.session_id, on_acp_event=on_acp_event,
                                permission_callback=permission_callback,
                                mcp_servers=session.mcp_servers,
                                load_session_id=session.acp_session_id,
                                model=session.model_override, effort=session.effort_override,
                                resume_preferences=requested_prefs or None, **host_options,
                            )
                        else:
                            host_result = await self._resume_via_new_remote_host(
                                session, on_acp_event=on_acp_event,
                                permission_callback=permission_callback, load_existing=load_existing,
                                resume_preferences=requested_prefs or None,
                            )
                    resumed_acp_id = (
                        host_result[1] if host_result is not None else None
                    )
                    client = host_result[0] if host_result is not None else None
                    if client is None:
                        from .acp_diagnostics import capture_acp_parse_errors

                        with phase("process-preparation"):
                            await prepare_owned_workspace(session, self._db)
                            await self._retire_before_owned_spawn(session)
                            agent_proc = await core.spawn(session.target)
                        client = core.AcpClient(
                            on_event=on_acp_event, on_permission=permission_callback,
                            model_override=session.model_override, effort_override=session.effort_override,
                            resume_preferences=requested_prefs or None,
                            **client_preferences(session.target, self._db, session_id),
                        )
                        from .retained_session_recovery import permission_held

                        if permission_callback or permission_held(self._db, session.target):
                            client.auto_approve = False
                        with capture_acp_parse_errors() as parse_errors:
                            with phase("acp-initialize"):
                                await asyncio.wait_for(
                                    start_client(client, agent_proc.proc, session),
                                    timeout=self._timeouts.session_start,
                                )
                            base_cwd = _venue_workspace_cwd(session.target) or session.target.cwd or _default_cwd(session.target)
                            effective_cwd = _effective_session_cwd(session.target, base_cwd) or base_cwd
                            if requested_prefs:
                                bound_resume_preferences_timeout(client, self._timeouts.session_new)
                            if session.acp_session_id:
                                with phase("native-session-load"):
                                    await asyncio.wait_for(
                                        client.load_session(
                                            cwd=effective_cwd,
                                            session_id=session.acp_session_id,
                                            mcp_servers=session.mcp_servers,
                                        ),
                                        timeout=self._timeouts.session_new,
                                    )
                                resumed_acp_id = session.acp_session_id
                            else:
                                resumed_acp_id = await asyncio.wait_for(
                                    client.new_session(cwd=effective_cwd, mcp_servers=session.mcp_servers),
                                    timeout=self._timeouts.session_new,
                                )

                    if load_existing and resumed_acp_id != session.acp_session_id:
                        raise RuntimeError("native resume returned a different conversation identity")
                    if cold_outage is not None:
                        from .cold_outages import registered

                        registered(self, session)
                    if resumed_acp_id and (
                        resumed_acp_id != session.acp_session_id
                    ):
                        session.acp_session_id = resumed_acp_id
                        self._db.update_session_acp_id(
                            session_id,
                            resumed_acp_id,
                        )

                    if requested_prefs:
                        persist_session_overrides(self._db, session, model=model, effort=effort)
                    publish(session, client=bind_legacy_untracked_recorder(self._db, session, client))
                    await register_retained_native()
                    publish(session, status=SessionStatus.IDLE)
                    self._db.update_session_status(
                        session_id, SessionStatus.IDLE.value, time.time(),
                        pid=session.pid,
                    )
                    if session.event_log:
                        session.event_log.append("session_state_changed", {
                            "status": SessionStatus.IDLE.value,
                            "resumed": True,
                            "acp_session_id": session.acp_session_id,
                            "resume_attempt": attempt,
                        })
                    log.info(
                        "Session %s (%s) resumed, pid=%s (attempt %d/%d)",
                        session_id, session.name, session.pid,
                        attempt, _MAX_RESUME_ROUNDS,
                    )
                    succeeded = True
                    break  # success -- leave the ladder
                except asyncio.CancelledError:
                    publish(session, status=SessionStatus.STOPPED)
                    self._db.update_session_status(
                        session_id, SessionStatus.STOPPED.value, time.time(),
                    )
                    raise
                except Exception as exc:
                    if isinstance(exc, AgentHostingError):
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(
                            session_id, SessionStatus.STOPPED.value, time.time(),
                        )
                        if session.event_log:
                            session.event_log.append("launch_refused", {
                                "code": exc.code, "reason": str(exc),
                            })
                        log.warning("Session %s resume refused: %s", session_id, exc)
                        raise
                    from .resume_preferences import unwrap_preference_error

                    pref_exc = unwrap_preference_error(exc)
                    if pref_exc is not None:
                        from .acp_diagnostics import teardown_failed_resume_client

                        if acquisition_launch is None and recovery_operation is None:
                            cleaned = True
                            await teardown_failed_resume_client(
                                client, session=session, db=self._db, proc=getattr(agent_proc, "proc", None),
                            )
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(session_id, SessionStatus.STOPPED.value, time.time())
                        raise pref_exc from exc
                    if isinstance(exc, LaunchRefusedError):
                        # The host's launch policy refused: a deliberate,
                        # terminal answer -- never retried or recreated around.
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(
                            session_id, SessionStatus.STOPPED.value, time.time(),
                        )
                        _record_launch_refused(session, exc)
                        raise
                    if isinstance(exc, RemoteSpawnCleanupPendingError):
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(
                            session_id,
                            SessionStatus.STOPPED.value,
                            time.time(),
                        )
                        if session.event_log:
                            session.event_log.append(
                                "remote_launch_cleanup_pending",
                                {"message": str(exc)},
                            )
                        raise
                    from .acp_diagnostics import (
                        capture_closed_connection, teardown_failed_resume_client, unwrap_resume_error,
                    )
                    unwrapped = unwrap_resume_error(exc)
                    if isinstance(unwrapped, ConnectionError):
                        exc = await capture_closed_connection(
                            unwrapped, client=client, proc=getattr(agent_proc, "proc", None),
                            parse_errors=parse_errors, attempts=attempt,
                        )
                    stderr_tail = (
                        exc.stderr_tail if hasattr(exc, "stderr_tail") and exc.stderr_tail
                        else (client.stderr_tail() if client else "")
                    )
                    exc_desc = f"{type(exc).__name__}: {exc}".rstrip(": ")
                    if acquisition_launch is None and recovery_operation is None:
                        cleaned = True
                        await teardown_failed_resume_client(
                            client, session=session, db=self._db, proc=getattr(agent_proc, "proc", None),
                        )
                    if (
                        cold_outage is not None or acquisition_launch is not None
                        or recovery_operation is not None or allocation_recovery
                    ):
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(
                            session_id, SessionStatus.STOPPED.value, time.time(),
                        )
                        log.error("Original native launch remains fenced for %s: %s", session_id, exc_desc)
                        raise exc
                    if isinstance(exc, PrivilegedLaunchRefused):
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(
                            session_id, SessionStatus.STOPPED.value, time.time(),
                        )
                        if session.event_log:
                            session.event_log.append("error", {"message": str(exc)})
                            session.event_log.append("session_state_changed", {
                                "status": SessionStatus.STOPPED.value,
                                "reason": "privileged_preparation_refused",
                            })
                        raise
                    if session.event_log:
                        session.event_log.append("acp_resume_retry", {
                            "attempt": attempt,
                            "of": _MAX_RESUME_ROUNDS,
                            "error": exc_desc,
                            "stderr_tail": stderr_tail,
                            "will_retry": attempt < _MAX_RESUME_ROUNDS,
                        })
                    if attempt < _MAX_RESUME_ROUNDS:
                        log.warning(
                            "Resume attempt %d/%d for session %s failed (%s); "
                            "stopping the wedged child and re-rolling",
                            attempt, _MAX_RESUME_ROUNDS, session_id, exc_desc,
                        )
                        continue
                    if not allow_recreate:
                        publish(session, status=SessionStatus.STOPPED)
                        self._db.update_session_status(
                            session_id, SessionStatus.STOPPED.value, time.time()
                        )
                        if session.event_log:
                            session.event_log.append("error", {
                                "message": f"Resume failed after "
                                           f"{_MAX_RESUME_ROUNDS} attempts: "
                                           f"{exc_desc}",
                            })
                        log.error(
                            "Failed to resume session %s after %d attempts: %s",
                            session_id, _MAX_RESUME_ROUNDS, exc_desc,
                        )
                        raise exc
                    log.warning(
                        "Resume ladder exhausted for session %s after %d attempts (%s); recreating",
                        session_id, _MAX_RESUME_ROUNDS, exc_desc,
                    )
                    break
                finally:
                    session.target = original_target
                    if not succeeded and not cleaned and acquisition_launch is None and recovery_operation is None:
                        from .acp_diagnostics import cleanup_interrupted_resume_client

                        await cleanup_interrupted_resume_client(
                            client, session=session, db=self._db, proc=getattr(agent_proc, "proc", None),
                        )

            # End+create last resort (opt-in, ladder exhausted). The stop->resume
            # rounds above all failed to reattach the persisted ACP session; as a
            # final recovery, end it and create a FRESH ACP session in place --
            # SAME bridge session id (delivery cursor / affinity intact), new
            # (empty) ACP session -- so a wedged CodeSpace resume still yields a
            # working session, trading prior-turn context for availability
            # (#1468). Only reached when allow_recreate and no round succeeded.
            if session.status != SessionStatus.IDLE:
                recreate_client: AcpClient | None = None
                try:
                    host_result = await self._resume_via_new_remote_host(
                        session,
                        on_acp_event=on_acp_event,
                        permission_callback=permission_callback,
                        load_existing=False,
                    )
                    if host_result is not None:
                        recreate_client, new_acp = host_result
                    else:
                        await prepare_owned_workspace(session, self._db)
                        await self._retire_before_owned_spawn(session)
                        agent_proc = await core.spawn(session.target)
                        recreate_client = core.AcpClient(
                            on_event=on_acp_event,
                            on_permission=permission_callback,
                            model_override=session.model_override,
                            effort_override=session.effort_override,
                            **client_preferences(session.target, self._db, session_id),
                        )
                        from .retained_session_recovery import permission_held

                        if permission_callback or permission_held(self._db, session.target):
                            recreate_client.auto_approve = False
                        await asyncio.wait_for(
                            start_client(recreate_client, agent_proc.proc, session),
                            timeout=self._timeouts.session_start,
                        )
                        recreate_base = _venue_workspace_cwd(session.target) or session.target.cwd or _default_cwd(session.target)
                        new_acp = await asyncio.wait_for(
                            recreate_client.new_session(
                                cwd=_effective_session_cwd(session.target, recreate_base) or recreate_base,
                                mcp_servers=session.mcp_servers,
                            ),
                            timeout=self._timeouts.session_new,
                        )
                    old_acp = session.acp_session_id
                    publish(session, client=bind_legacy_untracked_recorder(self._db, session, recreate_client))
                    session.acp_session_id = new_acp
                    publish(session, status=SessionStatus.IDLE)
                    if session.event_log:
                        session.event_log.set_telemetry_identity(
                            acp_session_id=new_acp,
                            worktree_id=session.target.worktree_id,
                        )
                    # The fresh ACP session starts EMPTY -- reset context-usage /
                    # handoff state so stale "critical" usage or a pending
                    # context-pressure handoff from the dropped session can't
                    # misfire against the new (empty) session (review on #1468).
                    session.context_size = None
                    session.context_used = None
                    session._crossed_thresholds = set()
                    session._handoff_pending = False
                    self._db.update_session_acp_id(session_id, new_acp)
                    self._db.update_session_status(
                        session_id, SessionStatus.IDLE.value, time.time(),
                        pid=session.pid,
                    )
                    if session.event_log:
                        # Durable lifecycle transition for SSE/telemetry consumers
                        # (the recreate is still a resume-to-IDLE, just onto a
                        # fresh ACP session).
                        session.event_log.append("session_state_changed", {
                            "status": SessionStatus.IDLE.value,
                            "resumed": True,
                            "recreated": True,
                            "acp_session_id": new_acp,
                        })
                        session.event_log.append("acp_resume_recreated", {
                            "old_acp_session_id": old_acp,
                            "new_acp_session_id": new_acp,
                            "context_dropped": True,
                        })
                    log.warning(
                        "Session %s (%s) recreated with a fresh ACP session %s "
                        "(was %s) after the resume ladder was exhausted -- "
                        "prior-turn context dropped",
                        session_id, session.name, new_acp, old_acp,
                    )
                except (Exception, asyncio.CancelledError) as exc:
                    publish(session, status=SessionStatus.STOPPED)
                    self._db.update_session_status(
                        session_id, SessionStatus.STOPPED.value, time.time()
                    )
                    publish(session, client=None)
                    if recreate_client:
                        with contextlib.suppress(Exception):
                            await recreate_client.shutdown()
                    exc_desc = f"{type(exc).__name__}: {exc}".rstrip(": ")
                    if isinstance(exc, LaunchRefusedError):
                        # A refusal at the recreate step is the same terminal
                        # answer as one in the ladder: the same typed event.
                        _record_launch_refused(session, exc)
                    elif session.event_log:
                        session.event_log.append("error", {
                            "message": f"Resume + recreate failed: {exc_desc}",
                        })
                    log.error(
                        "Resume + recreate failed for session %s: %s",
                        session_id, exc_desc,
                    )
                    raise

        session.touch()
        if cold_outage is not None and cold_outage["state"] != "reconnected":
            from .cold_outages import reconnect

            await reconnect(self, session, cold_outage)
        # Queue outlived the restart? Deliver it now that the session is IDLE.
        # Outside the lifecycle lock (drain submits a fresh turn). Skipped by the
        # auto-resume-from-submit path (drain=False) to avoid a double turn.
        if drain and session.status == SessionStatus.IDLE:
            await self._drain_pending_prompts(session)
        return session

    async def resync_session(self, session_id: str) -> int:
        """Rebuild a session's event log from the agent's authoritative replay.

        Cold-outage series instead use guarded same-native resume and return
        the current Bridge event count, without native history replay/rebuild.

        Reattaches to the persisted ACP session and captures the full
        conversation history the agent streams back during load (per the ACP
        spec), then replaces the event log with it. This heals logs that were
        truncated by a mid-session disconnect (e.g. an oversized ACP frame
        that crashed the read loop): the agent always holds the complete
        history, so its replay is the source of truth.

        Idempotent: resyncing an already-complete session rebuilds the same
        log. Leaves the session IDLE with a live client, ready for prompts.
        Returns the number of events in the rebuilt log.

        A ``RUNNING`` status only blocks resync while a turn is *actually* live
        in this daemon. A **wedged** session -- status left at ``RUNNING`` with
        no live prompt task (a turn whose runner already exited without a
        terminal event, or a session rehydrated after a daemon restart) -- is
        exactly what needs healing, so it is allowed through; only a genuinely
        live turn is refused (issue #22 / #2385).
        """
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        from .retained_metadata_lineage import EPOCH_KEY

        if (session.target.venue or {}).get(EPOCH_KEY) == session.session_id:
            raise ValueError("Adopted metadata cannot reconstruct its missing predecessor event stream")
        from .acquisition_launch_owner import require_unassociated_session
        from .hosting_policy import require_session_hosting

        require_unassociated_session(self, session, operation="resync")
        hosting_fence = await require_session_hosting(self, session, operation="resync")
        return cast(int, await self._resync_session_admitted(session_id, hosting_fence=hosting_fence))

    @admitted_recovery
    async def _resync_session_admitted(
        self, session_id: str, *, hosting_fence: SessionHostingFence,
    ) -> int:
        """Retain recovery admission only after repository hosting is allowed."""
        self = cast("SessionManager", self)
        session = self._sessions[session_id]
        from .acquisition_launch_owner import require_unassociated_session
        from .cold_outages import latest

        require_unassociated_session(self, session, operation="resync")
        if latest(self._db, session_id) is not None:
            await self.resume_session(session_id, drain=False, allow_recreate=False)
            return len(session.event_log.get_events(0)) if session.event_log else 0
        if session.target.type == "remote-acp":
            raise ValueError("Remote ACP history is loaded through explicit stop/resume, not process resync")
        if not session.acp_session_id:
            raise RuntimeError(
                f"Session {session_id} has no ACP session ID -- cannot resync"
            )

        async with session._lifecycle_lock:
            from .hosting_policy import require_session_hosting

            await require_session_hosting(self, session, operation="resync", fence=hosting_fence)
            require_unassociated_session(self, session, operation="resync")
            # A reattached Host's own turn is live too, though no local task owns
            # it. Decided before the fence, with no await between the local check
            # and it: a refusal leaves an admitted turn's unsent prompt sendable.
            if await self._hosted_turn_live(session) or (
                session.status == SessionStatus.RUNNING
                and session._prompt_task is not None and not session._prompt_task.done()
            ):
                raise ValueError(f"Session {session_id} is running a live turn -- cannot resync")
            from .placement_admission import resume_placement_guard
            with resume_placement_guard(self, session), teardown_fence(session):
                if session.status == SessionStatus.RUNNING:
                    # Wedged RUNNING: no live turn to protect. Cancel any lingering
                    # (already-finished) task handle and heal the stuck state.
                    log.warning("Resyncing wedged RUNNING session %s (no live turn)", session_id)
                    if session._prompt_task is not None:
                        with contextlib.suppress(Exception):
                            session._prompt_task.cancel()

                # Tear down any live client so we can reattach cleanly.
                if session.client:
                    with contextlib.suppress(Exception):
                        await session.client.shutdown()
                    publish(session, client=None)

                publish(session, status=SessionStatus.STARTING)
                self._db.update_session_status(
                    session_id, SessionStatus.STARTING.value, time.time()
                )

                captured: list[tuple[str, dict[str, Any]]] = []

                def on_capture(event_type: str, data: dict[str, Any]) -> None:
                    captured.append((event_type, data))
                    if event_type == "usage_update":
                        self._handle_usage_update(session, data)

                client: AcpClient | None = None
                try:
                    core = _core()
                    await prepare_owned_workspace(session, self._db)
                    from .acp_permission_posture import preapproved_target
                    from .retained_session_recovery import permission_held

                    held = permission_held(self._db, session.target)
                    spawn_target = preapproved_target(session.target, manual_permissions=held)
                    await self._retire_before_owned_spawn(session, spawn_target)
                    agent_proc = await core.spawn(spawn_target)
                    client = core.AcpClient(
                        on_event=on_capture,
                        model_override=session.model_override,
                        effort_override=session.effort_override,
                        **client_preferences(session.target, self._db, session_id),
                    )
                    await start_client(client, agent_proc.proc, session)
                    # suppress_replay=False -> the replayed history is captured.
                    resync_base = _venue_workspace_cwd(session.target) or session.target.cwd or _default_cwd(session.target)
                    await client.load_session(
                        cwd=_effective_session_cwd(session.target, resync_base) or resync_base,
                        session_id=session.acp_session_id,
                        mcp_servers=session.mcp_servers,
                        suppress_replay=False,
                    )

                    count = 0
                    if session.event_log:
                        count = session.event_log.rebuild(captured)
                        session.event_log.append("session_state_changed", {
                            "status": SessionStatus.IDLE.value,
                            "resynced": True,
                            "acp_session_id": session.acp_session_id,
                        })

                    publish(session, client=bind_legacy_untracked_recorder(self._db, session, client), status=SessionStatus.IDLE)
                    self._db.update_session_status(
                        session_id, SessionStatus.IDLE.value, time.time(),
                        pid=session.pid,
                    )
                    log.info(
                        "Session %s (%s) resynced: rebuilt %d events",
                        session_id, session.name, count,
                    )
                except Exception as exc:
                    if client:
                        with contextlib.suppress(Exception):
                            await client.shutdown()
                    publish(session, client=None, status=SessionStatus.STOPPED)
                    self._db.update_session_status(
                        session_id, SessionStatus.STOPPED.value, time.time()
                    )
                    from .venue_launch_policy import LaunchRefusedError

                    if isinstance(exc, LaunchRefusedError):  # a resync refused like a resume
                        _record_launch_refused(session, exc)
                    log.error("Failed to resync session %s: %s", session_id, exc)
                    raise

        session.touch()
        return count
