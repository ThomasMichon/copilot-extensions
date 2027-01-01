"""Reattach to an existing Host without starting another native conversation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import dataclasses
import time
from typing import TYPE_CHECKING, Any, cast

from agent_remote_driver.session_preferences import client_preferences

from .committed_cleanup import CommitWatch, finish_committed
from .session_host.host_index import launch_identity
from .session_state import publish
from .session_status import SessionStatus

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager


async def _hold_launch_posture(
    manager: SessionManager, session: Session, rec: Any, *, manual: bool,
) -> None:
    """Persist an adopted launch's posture on its record before its client is published.

    A reattached launch is marked ``unreapable``: it may run background work
    from before the restart that this bridge cannot see, so no automatic reap
    ever frees it. A manual permission posture is kept the same way, so a later
    reattach with no callback to supply (a restart) keeps it manual. Posture
    only tightens. A write that cannot be committed raises
    :class:`LaunchFencePendingError` and the caller publishes nothing. The index
    transaction runs off the event loop (:meth:`_fence_launch_off_loop`) and is
    awaited before the publish.
    """
    index = manager._host_index
    if index is None:
        return
    from .hosted_transport_launch import is_hosted_transport

    current = index.get(session.session_id)
    if launch_identity(current) != launch_identity(rec):
        current = rec  # no longer indexed: the fence below refuses it
    extra = dict(getattr(current, "extra", {}) or {})
    # A hosted command transport runs no local agent with hidden sub-agents: its
    # settled turn is enough to free it, so only a local agent launch is marked.
    posture = {
        **({} if is_hosted_transport(current) else {"unreapable": True}),
        **({"manual_permissions": True} if manual else {}),
    }
    if not posture or all(extra.get(key) is True for key in posture):
        return
    await manager._fence_launch_off_loop(
        session.session_id, current, replacement=dataclasses.replace(
            current, extra={**extra, **posture},
        ),
    )


class _SessionHostReattachMixin:
    async def _reattach_one(
        self, rec: Any, session: Session, *, new_status: SessionStatus,
        send_resume: bool = False, prune_on_fail: bool = False,
        refresh_relays: bool = False, require_relay_ready: bool = False,
        retained_check: Callable[[], None] | None = None,
        permission_callback: Any | None = None,
    ) -> bool:
        """Adopt the existing Host transport; retained completion never prunes or nudges.

        The adopted client keeps the launch's permission posture: a resuming
        caller's ``permission_callback`` resolves requests, and a launch
        recorded as manual (``manual_permissions``) never auto-approves after
        a restart that has no callback to supply. A manual client's posture is
        durably recorded on its launch before the client is published, so it
        only ever tightens. A launch that owes a stop (``pending_stop``) gets
        its cancel, and the mark is durably cleared, before the client is
        published. Any of these durable writes that fails publishes nothing
        and raises pending (:class:`LaunchFencePendingError`), the stop still
        owed.
        """
        self = cast("SessionManager", self)
        from . import session_manager as core
        from .session_manager import log
        from .hosted_transport_prepare import child_exit_handler
        from .session_host.acp_adapter import open_acp_streams
        from agent_remote_driver.session_host.client import SessionHostClient
        from .session_host.endpoints import CredentialRelayReadinessError
        from .acquisition_launch_owner import require_unassociated_session
        from .retained_session_recovery import _refuse, permission_held

        require_unassociated_session(self, session, operation="Host reattachment")
        native = session.acp_session_id
        if native is None:
            return False
        if retained_check is not None:
            if (
                session.client is not None or new_status != SessionStatus.STOPPED
                or send_resume or prune_on_fail or refresh_relays or require_relay_ready
                or rec.boundary != "local" or rec.endpoint
            ):
                raise _refuse("Retained reattachment cannot replace transport or release custody")
            retained_check()

        # Host-mode shutdown detaches its frontend; the child survives.
        old = session.client
        if old is not None:
            with contextlib.suppress(Exception):
                await old.shutdown()

        sock = None
        streams = None
        client = None
        owed = None

        async def _close_partial_reattach() -> None:
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.shutdown()
            if streams is not None:
                with contextlib.suppress(Exception):
                    await streams.aclose()
            if sock is not None:
                with contextlib.suppress(Exception):
                    await sock.close()

        async def _settle_dead_child(exit_code: int, dead_client: Any = None) -> None:
            # A refused reap is never a failed attach: its typed refusal
            # propagates, so no caller starts another child while the old
            # launch's record (and possibly its process) is retained.
            await self._reap_launch(rec, f"Session Host child exited (code={exit_code})")
            client_obj = dead_client if dead_client is not None else session.client
            if client_obj is not None:
                client_obj.mark_host_child_exited(exit_code)
            publish(session, client=None, status=SessionStatus.STOPPED)
            self._db.update_session_status(rec.session_id, SessionStatus.STOPPED.value, time.time())
            if session.event_log:
                session.event_log.append("session_state_changed", {
                    "status": SessionStatus.STOPPED.value,
                    "host_child_exited": True, "exit_code": exit_code,
                })

        try:
            await self._ensure_forward(
                rec, refresh_relays=refresh_relays, require_relay_ready=require_relay_ready,
            )
            sock = await SessionHostClient.connect(port=rec.port)
            hello = await sock.attach(0, nonce=getattr(rec, "nonce", "").encode())
            if retained_check is not None:
                retained_check()
                if hello.child_pid != rec.child_pid:
                    raise _refuse("Retained Host acknowledged another child")
            from .acp_turn_continuity import (
                allocate_reattach_request_id,
                persist_untracked_turn_legacy,
                probe_host_next_request_id,
            )

            host_next_id = await probe_host_next_request_id(sock)
            streams = await open_acp_streams(sock)

            async def _closer(_streams: Any = streams, _sock: Any = sock) -> None:
                await _streams.aclose()
                await _sock.close()

            def _on_acp_event(event_type: str, data: dict[str, Any]) -> None:
                self._route_acp_event(session, event_type, data)

            client = core.AcpClient(
                on_event=_on_acp_event,
                on_permission=permission_callback,
                model_override=session.model_override,
                effort_override=session.effort_override,
                **client_preferences(session.target, self._db, rec.session_id),
            )
            manual = (
                permission_callback is not None or permission_held(self._db, session.target)
                or (getattr(rec, "extra", {}) or {}).get("manual_permissions") is True
            )
            if manual:
                client.auto_approve = False
            streams.on_transport_lost = client.mark_transport_lost
            # A hosted transport's record names its child's stderr log.
            on_child_exit = child_exit_handler(
                client, (getattr(rec, "extra", {}) or {}).get("stderr_log"), _on_acp_event,
            )
            streams.on_child_exit = on_child_exit
            setattr(client, "session_host_client", sock)
            # The Host may carry a turn with no local prompt task; it stays
            # non-reapable until the Host confirms no turn is in flight.
            setattr(client, "adopted_hosted_turn", True)
            seed_req = getattr(client, "seed_reattach_request_id", None)
            if callable(seed_req):
                raw_max_seq = getattr(hello, "max_seq", 0)
                floor = (int(raw_max_seq) + 1) if type(raw_max_seq) is int and raw_max_seq >= 0 else 0
                seed_req(allocate_reattach_request_id(host_next_id, floor=floor))
            set_recorder = getattr(client, "set_untracked_turn_recorder", None)
            if callable(set_recorder):
                set_recorder(lambda record: persist_untracked_turn_legacy(self._db, session, record))
            # Bind the conversation and restore durable activity before any stream
            # processing, so buffered completions arriving during initialization
            # match the retained native id and clear restored obligations.
            client.adopt_session(native)
            if session.event_log is not None:
                from .session_activity import (
                    host_record_launch_key,
                    restore_client_activity_from_event_log,
                )

                restore_client_activity_from_event_log(
                    client, session.event_log, launch_id=host_record_launch_key(rec),
                )
            await asyncio.wait_for(
                client.start_streams(
                    streams.reader, streams.writer, child_pid=rec.child_pid, closer=_closer,
                ), timeout=self._timeouts.session_start,
            )
            if streams.child_exit_code is not None:
                on_child_exit(streams.child_exit_code)
                await _close_partial_reattach()
                if retained_check is None:
                    await _settle_dead_child(streams.child_exit_code)
                return False
            if retained_check is not None:
                retained_check()
            client.adopt_session(native)  # initialization reset the request binding
            from .privileged_plugins import restore_host_launch

            restore_host_launch(session, rec, client)
            if retained_check is None:
                # Retained completion keeps its record unchanged (it was
                # registered with its posture).
                await _hold_launch_posture(self, session, rec, manual=manual)
            from .pending_stop import cancel_owed, owed_on_reattach

            owed = owed_on_reattach(self, session, rec) if retained_check is None else None
            if owed is not None:
                # Before publishing: admission cannot reach this transport, so
                # no prompt is written to the launch ahead of the owed cancel.
                await cancel_owed(self, session, client, owed)
            publish(session, client=client, status=new_status)
            self._note_adopted_launch(rec)
            self._db.update_session_status(
                rec.session_id, new_status.value, time.time(), pid=session.pid,
            )
            log.info(
                "Reattached session %s to live Session Host (pid=%s, port=%s)",
                rec.session_id, rec.host_pid, rec.port,
            )
        except asyncio.CancelledError:
            await _close_partial_reattach()
            raise
        except Exception as exc:
            from .privileged_plugins import PrivilegedLaunchRefused
            from .session_host_launch_fence import LaunchFencePendingError

            child_exit_code = streams.child_exit_code if streams is not None else None
            await _close_partial_reattach()
            if owed is not None and child_exit_code is not None:
                # The owed turn ended with its child: settle it, nothing is owed.
                await _settle_dead_child(child_exit_code, client)
                return False
            if isinstance(exc, (
                CredentialRelayReadinessError, PrivilegedLaunchRefused, LaunchFencePendingError,
            )):
                raise
            if child_exit_code is not None and retained_check is None:
                await _settle_dead_child(child_exit_code, client)
                return False
            # A mesh error can carry the SSH destination and raw stderr.
            from .session_host.ssh_endpoint import is_mesh_ssh

            mesh = is_mesh_ssh(getattr(rec, "boundary", None), getattr(rec, "endpoint", None))
            log.warning(
                "Failed to reattach session %s to host pid=%s%s (%s)", rec.session_id,
                rec.host_pid, "; pruning" if prune_on_fail else "", type(exc).__name__,
                exc_info=not mesh,
            )
            if prune_on_fail and self._host_index is not None:
                await self._prune_failed_reattach(rec)
            return False

        if owed is not None:
            # The turn an unconfirmed stop was owed is cancelled, never resumed.
            if send_resume and self._host_index is not None:
                with contextlib.suppress(Exception):
                    await self._clear_resume_flag(rec.session_id)
            return True
        if send_resume and self._host_index is not None:
            await self._clear_resume_flag(rec.session_id)
            try:
                await self.submit_prompt(rec.session_id, "Resume")
                log.info(
                    "Sent 'Resume' to reattached session %s "
                    "(turn was graceful-cancelled for redeploy)", rec.session_id,
                )
            except Exception:
                log.warning("Failed to send 'Resume' to reattached session %s", rec.session_id, exc_info=True)
        return True

    async def _clear_resume_flag(self, session_id: str) -> None:
        """Clear a launch's 'Resume' nudge mark, its index transaction on the index writer."""
        self = cast("SessionManager", self)
        from .session_host.index_writer import IndexJob, run_index_job

        index = self._host_index
        if index is not None:
            await run_index_job(
                IndexJob(index, "set_resume_flag", (session_id, False)),
                f"Session Host resume mark for {session_id}",
            )

    async def _prune_failed_reattach(self, rec: Any) -> None:
        """Prune the record of a failed reattach only while it is still that launch.

        A replacement indexed meanwhile (by this or another bridge) keeps its
        record, handles and target locks; only the handles installed for this
        launch when the prune began are stopped.

        A local hosted transport's record is never dropped while its Host or
        child may survive. A failed reconnect alone (refused, or an ACP
        initialization timeout) does not end its launch, so the record is
        kept and nothing is signalled; a later pass reattaches it. Only once
        retirement was already committed or the pinned Host is confirmed
        gone is it reaped through its custody (:meth:`_reap_launch`, the
        caller holding the launch lock), which retires the record only once
        every pinned member is confirmed gone and otherwise raises pending
        with the record retained.
        """
        self = cast("SessionManager", self)
        from .hosted_transport_launch import hosted_reap_authorized, is_hosted_transport
        from .session_manager import log

        sid = rec.session_id
        if getattr(rec, "boundary", "local") == "local" and is_hosted_transport(rec):
            if not await asyncio.to_thread(hosted_reap_authorized, rec):
                log.warning("Reattach to hosted Session Host for %s failed; its Host "
                            "is not confirmed gone, so the launch is kept", sid)
                return
            await self._reap_launch(rec, "failed reattach")
            from .session_activity import record_legacy_host_retired

            record_legacy_host_retired(self._sessions.get(sid), rec)
            return
        fwd, relays = self._forwards.get(sid), tuple(self._relays.get(sid, ()))

        def release_targets() -> None:
            self._release_container_lock(sid)
            self._release_unprotected_codespace_lock(sid)
            self._detach_launch_handles(sid, fwd, relays)

        # Once retired, no map or indexed launch owns the detached handles, so
        # their stop is finished even when a cancellation (a startup deadline)
        # arrives during the transaction.
        watch = CommitWatch(release_targets)
        interrupted = False
        try:
            await self._retire_index_launch_off_loop(rec, apply=watch)
        except asyncio.CancelledError:
            interrupted = True
        except Exception as exc:
            log.warning("Could not prune Session Host record for %s (%s)", sid, type(exc).__name__)
        if watch.committed:
            await finish_committed(
                lambda: self._stop_launch_handles(sid, fwd, relays),
                lambda: self._kill_launch_handles_sync(fwd, relays),
                f"Session Host handle stop for {sid}", interrupted=interrupted,
            )
        elif interrupted:
            raise asyncio.CancelledError
