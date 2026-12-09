"""Prompt admission, queueing, and usage tracking helpers."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import time
from typing import TYPE_CHECKING, Any, TypedDict, cast

if TYPE_CHECKING:
    from .session_manager import SessionManager
    from .native_keyed_admission import KeyedNativePrompt
    from .native_send_admission import NativeSendPrompt
    from .native_turn_transport import NativeTurnAttempt
    from .native_content_origin import NativeContentSource
    from .runtime_custody import RuntimeAdmission, RuntimeInstallation
    from .turn_custody import NativeTurnConsumer

from . import queued_recovery
from .adopted_turn import AdoptedTurnBusyError, host_gone, inspect_due, is_adopted
from .db_events import PendingPromptRemovedError
from .owned_passes import run_pass
from .prompt_enqueue import admit_or_queue_behind_stop, enqueue_row, note_stop_notice
from .session_state import publish
from .session_status import SessionStatus
from .session_manager import DaemonDrainingError, Session, log
from .session_stop import SESSION_NOT_RUNNING, SESSION_STOPPED
from .transport import SpawnTarget
from .session_routing import CommandKind, preempting, routed
from .turn_admission import (
    TeardownRacedError, admissible, admission_epoch, defer_kick, require_admissible, resume_epoch,
    send_gate, take_deferred_kick, teardown_active,
)


class _TurnCustody(TypedDict, total=False):
    runtime_admission: RuntimeAdmission
    native_consumer: NativeTurnConsumer


class SessionStoppedError(ValueError):
    """A ``no_resume`` prompt reached a STOPPED session. A ``ValueError``, so the
    turns route answers 409 with this message, which starts with ``code``."""

    code = SESSION_STOPPED


class SessionNotRunningError(ValueError):
    """A ``no_resume`` prompt reached a session whose client isn't running (a
    crash, not a stop): nothing can take the notice, but the session still needs
    stopping. A 409 whose message starts with ``code``."""

    code = SESSION_NOT_RUNNING


class _SessionPromptMixin:
    """Prompt admission, queueing, and usage tracking helpers."""

    async def enroll_native_turn_transport(
        self, session_id: str, installation: RuntimeInstallation, admission: RuntimeAdmission,
    ) -> None:
        """Explicit internal opt-in; no negotiation, spawn, resume or history upgrade."""
        from .native_turn_transport import NativeTurnTransport
        from .runtime_custody import RuntimeCustodyError

        self = cast("SessionManager", self)
        if self._draining:
            raise DaemonDrainingError("native transport enrollment")
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(f"Session {session_id} not found")
        async with session._turn_start_lock:
            owner = session._native_turn_transport
            if owner is not None:
                owner.require_current()
                if owner.installation != installation or owner.admission != admission:
                    raise RuntimeCustodyError("Native transport enrollment cannot replace its owner")
                return
            owner = NativeTurnTransport.capture(self, session, installation, admission)
            session._native_turn_transport = owner
            owner.client._native_turn_transport = owner

    @routed(CommandKind.SUBMIT)
    async def submit_prompt(
        self, session_id: str, prompt: str, *, no_resume: bool = False,
        expected_native_session_id: str | None = None,
    ) -> int:
        """Atomically start a turn against conditional idle teardown."""
        self = cast("SessionManager", self)
        if self._draining:
            raise DaemonDrainingError("turn")
        resolved = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(resolved)
        if not session:
            raise KeyError(f"Session {resolved} not found")
        async with session._turn_start_lock:
            if self._sessions.get(resolved) is not session:
                raise KeyError(f"Session {resolved} not found")
            if expected_native_session_id is not None:
                if not expected_native_session_id or session.acp_session_id != expected_native_session_id:
                    raise ValueError("expected_native_mismatch: retained native conversation changed")
                no_resume = True
            return await self._submit_prompt_locked(resolved, prompt, no_resume=no_resume)

    async def _submit_prompt_locked(
        self, session_id: str, prompt: str, *, no_resume: bool = False,
        delivery_id: str | None = None,
        native_admission: KeyedNativePrompt | NativeSendPrompt | None = None,
        pending_prompt_id: int | None = None,
        pending_prompt_caller_id: str | None = None,
        teardown_epoch: int | None = None,
    ) -> int:
        """Submit a prompt to a session, returning the turn index.

        The prompt is sent to the ACP subprocess. Streaming events
        (agent_message, tool_call_start, etc.) flow to the EventLog in
        real time. The prompt runs as a background task so the HTTP
        request can return immediately -- callers consume output via SSE.

        If the session process has died (e.g. after a server restart)
        but the ACP session ID is available, the process is
        automatically re-spawned and the session resumed before
        delivering the prompt.

        A stop, end or resync takes the lifecycle lock, not this caller's
        turn-start lock, so admission re-checks :mod:`turn_admission`'s epoch
        (``teardown_epoch``, captured by a caller that awaited before this,
        else here) after every await; the last check has no await before the
        turn is committed.
        """
        from .cold_outages import assert_prompt_allowed, reconnect_admitted_before_drain

        self = cast("SessionManager", self)
        if self._draining and not reconnect_admitted_before_drain(
            self, session_id, delivery_id, prompt=prompt, no_resume=no_resume,
        ):
            raise DaemonDrainingError("turn")
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        epoch = admission_epoch(session) if teardown_epoch is None else teardown_epoch
        from .managed_stop_state import prompt_fenced

        if prompt_fenced(self, session_id):
            raise ValueError("exact_stop_requires_resume: Exact stop requires explicit resume")
        assert_prompt_allowed(self._db, session_id, delivery_id)
        if session.status not in (SessionStatus.IDLE, SessionStatus.STOPPED) or session._stop_settling:
            state = "stopping" if session._stop_settling else session.status.value
            raise ValueError(f"Session {session_id} is {state}, not idle")
        require_admissible(session, epoch)
        # A reattached Host's own turn. A disconnected client is recovered
        # first (below), and the recovered Host's turn is checked after that.
        if self._client_running(session) and await preempting(self._hosted_turn_live(session)):
            raise AdoptedTurnBusyError(f"Session {session_id} is running, not idle")
        require_admissible(session, epoch)
        if no_resume and session.status == SessionStatus.STOPPED:
            raise SessionStoppedError(f"{SessionStoppedError.code}: Session {session_id} is stopped")
        native_owner = session._native_turn_transport
        if native_owner is not None:
            native_owner.require_current()
        else:
            from .acquisition_launch_owner import require_unassociated_session

            require_unassociated_session(self, session, operation="prompt")

        # Auto-resume if the process is dead but session is recoverable
        if not session.client or not session.client.is_running:
            if no_resume:  # re-checked here: a stop may have landed since admission
                raise SessionNotRunningError(
                    f"{SessionNotRunningError.code}: Session {session_id} has no running client")
            from .hosting_policy import require_session_hosting

            await preempting(require_session_hosting(self, session, operation="implicit resume"))
            require_admissible(session, epoch)
            # Re-checked after the await: a concurrent resume may have attached it.
            if not self._client_running(session):
                log.info(
                    "Session %s (%s) process is dead -- auto-%s",
                    session_id,
                    session.name,
                    (
                        "resuming"
                        if session.acp_session_id
                        else "creating a fresh ACP session"
                    ),
                )
                prior = (session.status, session.client)
                publish(session, status=SessionStatus.STOPPED)  # so resume_session accepts it
                # A `send`/prompt must land a working session, so opt into the
                # end+create last resort: if the stop->resume ladder is exhausted,
                # recreate a fresh ACP session in place rather than failing the send
                # (#1468).
                with resume_epoch(session, epoch):  # a stop that lands first keeps it stopped
                    try:
                        await self.resume_session(
                            session_id, drain=False,
                            allow_recreate=session.target.type != "remote-acp",
                        )
                    except TeardownRacedError:
                        # Refused before it acted: the mark was never persisted,
                        # so undo it unless a stop since made STOPPED durable.
                        row = self._db.get_session(session_id) or {"status": "stopped"}
                        if (session.status is SessionStatus.STOPPED and session.client is prior[1]
                                and row["status"] != SessionStatus.STOPPED.value):
                            publish(session, status=prior[0])
                        raise
                    except ValueError:
                        # A concurrent resume attached it first: take that client.
                        attached = self._client_running(session)
                        if session.status != SessionStatus.IDLE or not attached:
                            raise
                require_admissible(session, epoch)
            # A resume (ours or a concurrent one) sets IDLE and attaches a new
            # client -- possibly a reattached Host still running the turn it had.
            if await preempting(self._hosted_turn_live(session)):
                raise AdoptedTurnBusyError(f"Session {session_id} is running, not idle")
            require_admissible(session, epoch)

        from .remote_relationships import assert_admission
        await preempting(assert_admission(self, session))
        require_admissible(session, epoch)  # no await from here to the commit
        if self._draining and not reconnect_admitted_before_drain(
            self, session_id, delivery_id, prompt=prompt, no_resume=no_resume,
        ):
            raise DaemonDrainingError("turn")
        if native_admission is not None:
            from .native_keyed_admission import validate_holder
            validate_holder(self, session_id, session, native_admission)
        turn_index = session.turn_count
        now = time.time()
        native_attempt = native_owner.attempt(turn_index, prompt) if native_owner is not None else None
        custody: _TurnCustody = ({
            "runtime_admission": native_owner.admission, "native_consumer": native_owner.consumer,
        } if native_owner is not None else {})

        # Persist turn skeleton
        if native_admission is not None:
            admitted = self._db.create_turn(
                session_id, turn_index, prompt, now, delivery_id=delivery_id,
                native_admission=native_admission,
                **custody,
            )
            assert admitted is not None
            if not admitted["inserted"]:
                return int(admitted["receipt"]["turn_index"])
        elif pending_prompt_id is not None:
            self._db.create_turn(
                session_id, turn_index, prompt, now, delivery_id=delivery_id,
                pending_prompt_id=pending_prompt_id,
                pending_prompt_native_session_id=(
                    session.acp_session_id
                    if session.client and session.client.acp_session_id == session.acp_session_id else None
                ),
                **custody,
            )
        elif delivery_id is None:
            self._db.create_turn(session_id, turn_index, prompt, now, **custody)
        else:
            self._db.create_turn(session_id, turn_index, prompt, now, delivery_id=delivery_id, **custody)
        session.turn_count += 1
        if pending_prompt_id is not None and session.event_log:
            session.event_log.append("prompt_dequeued", {
                "queue_id": pending_prompt_id,
                "caller_id": pending_prompt_caller_id,
            })

        # Cancel any pending out-of-turn content bracket (#2835) synchronously,
        # BEFORE this new turn's `running` is written and the prompt task is
        # created. A due settle timer would otherwise fire between here and the
        # background task starting, injecting a spurious `idle` into the new
        # turn. Doing it here (on the loop, with no await before the task is
        # scheduled) guarantees the cancel wins that race.
        cancel_ooo = getattr(session.client, "_cancel_out_of_turn", None)
        if callable(cancel_ooo):
            # Real clients expose a sync canceller; tolerate a test double that
            # returns a coroutine by closing it (never a coroutine in prod).
            _maybe = cancel_ooo()
            if inspect.iscoroutine(_maybe):
                _maybe.close()

        # Update status
        publish(session, status=SessionStatus.RUNNING)
        # Reset the live-stall clock at turn start. `last_output_at` only
        # advances on an ACP frame, so after a long idle gap it still points at
        # the *previous* turn's last frame. Without this reset, the live-stall
        # watchdog (reconcile_wedged_running) sees the brand-new turn as
        # "silent for <entire idle gap>", judges it stalled, and interrupts it
        # (ACP session/cancel) before it can emit its first frame -- surfacing
        # as a phantom "Operation cancelled by user" on the first resend after
        # an idle gap > live_stall_interrupt_after_s (#4122). Silence must be
        # measured within the current turn; a genuine stall is still caught,
        # measured from turn-start. Synchronous (no await before the prompt task
        # is scheduled), so it wins the race against the watchdog.
        session.last_output_at = now
        self._db.update_session_status(session_id, SessionStatus.RUNNING.value, now)

        if session.event_log:
            # Persist the user's prompt as a durable, replayable event -- not
            # just a row in the turns table -- so every consumer (other tabs,
            # other relay instances, and history replayed on resume/open) sees
            # the prompt bubble, not only the agent's response. This mirrors
            # what the agent's load-time replay emits during a resync, keeping
            # live and replayed histories consistent.
            from .native_send_admission import NativeSendPrompt
            provenance = (
                {"source": "agent-bridge", "caller_id": native_admission.caller_id}
                if isinstance(native_admission, NativeSendPrompt) else {}
            )
            session.event_log.append("user_message", {"content": prompt, **provenance})
            session.event_log.append("session_state_changed", {
                "status": SessionStatus.RUNNING.value,
                "turn_index": turn_index,
            })

        from .native_content_origin import capture_source

        content_source = capture_source(session)
        # Run the prompt as a background task
        if native_attempt is not None:
            prompt_task = self._run_prompt(session, turn_index, prompt, native_attempt=native_attempt)
        elif content_source is not None:
            prompt_task = self._run_prompt(session, turn_index, prompt, content_source=content_source)
        else:
            prompt_task = self._run_prompt(session, turn_index, prompt)
        with send_gate(session, epoch):  # its send re-checks the epoch
            publish(session, prompt_task=self._start_turn_task(session, prompt_task))

        # The child is now busy: tell its session host it is NOT reapable so a
        # front lost mid-turn never self-reaps a running turn (#51).
        await self._notify_host_reapable(session)

        session.touch()
        return turn_index

    async def submit_or_queue_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        caller_id: str | None = None,
        no_resume: bool = False,
    ) -> dict[str, Any]:
        """Send a prompt now, or durably queue it if the session is busy.

        The durable counterpart to :meth:`submit_prompt`. Where ``submit_prompt``
        rejects a busy session (409), this persists the follow-up to the
        ``pending_prompts`` table so it survives a caller remount, an NF crash,
        and a bridge/host restart, then drains it -- FIFO, exactly once -- on the
        next turn-settle (or on resume). This is the send-or-queue seam host CLI
        agents and Neuron Forge both submit through.

        Returns a dict describing the outcome:
          - ran now:   ``{"queued": False, "turn_index": int, "status": str}``
          - enqueued:  ``{"queued": True, "queue_id": int, "position": int,
                          "status": str}``

        A prompt is enqueued (rather than run) when the session is actively
        running a turn, when the daemon is draining for redeploy, or when a
        queue already exists (a new submit joins the back of the line -- never
        jumps ahead of already-queued follow-ups). Otherwise it runs immediately
        via ``submit_prompt`` (which auto-resumes a recoverable STOPPED session).
        ``no_resume`` refuses a STOPPED session instead (:class:`SessionStoppedError`),
        decided under the session's lock so a concurrent stop can't be undone.

        Admission is one Submit step of the session's owner; the kick runs
        after it, so a Stop refusing the kick's resume cannot undo a queued
        row. A prompt submitted while a Stop or End is running or queued, or
        whose admission one refuses, is queued behind it
        (:func:`~agent_bridge.prompt_enqueue.queue_behind_stop`), so the Stop
        is not undone by an auto-resume.
        """
        result, kick_session, epoch = await admit_or_queue_behind_stop(
            cast("SessionManager", self), session_id, prompt,
            caller_id=caller_id, no_resume=no_resume,
        )
        if kick_session is not None:
            with resume_epoch(kick_session, epoch):
                await self._kick_pending_drain(kick_session, allow_resume=not no_resume)
        return result

    @routed(CommandKind.SUBMIT)
    async def _admit_or_queue_prompt(
        self, session_id: str, prompt: str, *, caller_id: str | None, no_resume: bool,
    ) -> tuple[dict[str, Any], Session | None, int]:
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        async with session._turn_start_lock:
            if self._sessions.get(session_id) is not session:
                raise KeyError(f"Session {session_id} not found")
            if no_resume and session.status == SessionStatus.STOPPED:
                raise SessionStoppedError(f"{SessionStoppedError.code}: Session {session_id} is stopped")
            epoch = admission_epoch(session)  # the one the queued admission decides under
            result, kick_session = await self._submit_or_queue_prompt_locked(
                session,
                prompt,
                caller_id=caller_id,
                no_resume=no_resume,
            )
        return result, kick_session, epoch

    async def _submit_or_queue_prompt_locked(
        self,
        session: Session,
        prompt: str,
        *,
        caller_id: str | None = None,
        no_resume: bool = False,
    ) -> tuple[dict[str, Any], Session | None]:
        """Admit or queue one prompt while conditional teardown is excluded.

        ``no_resume`` (a stop's wind-down notice) never hands off, resumes, or
        respawns: each of those would undo a stop racing this admission."""
        self = cast("SessionManager", self)
        session_id = session.session_id
        from .managed_stop_state import prompt_fenced

        if prompt_fenced(self, session_id):
            raise ValueError("exact_stop_requires_resume: Exact stop requires explicit resume")

        # Context-pressure handoff (opt-in, prompt-triggered): a prompt into an
        # already-saturated session that is idle rolls the worktree to a fresh
        # successor FIRST, then delivers this prompt to it. This is the only way
        # forward for a minimal consumer -- a phone -- that can *only* send the
        # next message and has no manual session-creation affordance. Unlike the
        # proactive path this ignores `unwatched_only`: the sender is explicitly
        # asking for the next turn. A live turn is left to the proactive
        # turn-settle path (it would be handed off mid-turn otherwise); the
        # successor is fresh, so this never recurses.
        if no_resume:  # a stop is under way: the notice must not leave a successor behind
            note_stop_notice(session)
        epoch = admission_epoch(session)
        # A turn a reattached Host still runs is live, though no local task
        # owns it. A disconnected client's Host is checked after its recovery.
        adopted_live = self._client_running(session) and await preempting(self._hosted_turn_live(session))
        if (not no_resume and admissible(session, epoch) and not adopted_live
                and session.status in (SessionStatus.IDLE, SessionStatus.STOPPED)
                and self._is_over_critical(session)
                and self._auto_handoff_eligible(session)):
            session._handoff_pending = False
            successor = await self.handoff_session(
                session_id, reason="context-pressure-prompt"
            )
            delivered = await self.submit_or_queue_prompt(
                successor.session_id, prompt, caller_id=caller_id
            )
            # Name the session that actually took the prompt, so a caller that
            # goes on to act on "its" session (a cooperative stop) follows it.
            return ({**delivered, "session_id": delivered.get("session_id") or successor.session_id}, None)

        turn_live = (  # a stop, end or resync under way counts: queue it, kick nothing
            session.status == SessionStatus.RUNNING or not admissible(session, epoch)
            or adopted_live
            or (session._prompt_task is not None and not session._prompt_task.done())
        )
        queue_nonempty = self._db.count_pending_prompts(session_id) > 0
        # During a redeploy drain we must not start a new turn, but we can still
        # persist the follow-up -- it delivers after the restart resumes.
        must_queue = turn_live or queue_nonempty or self._draining

        if not must_queue:
            stop_requested = session._stop_requested
            if not no_resume:
                # An ordinary prompt starting a turn (nothing queued ahead of it,
                # so the notice already ran) means the stop was abandoned. One
                # merely queued behind the notice says nothing, so it's left set.
                session._stop_requested = False
            try:
                turn_index = await self._submit_prompt_locked(
                    session_id, prompt, no_resume=no_resume, teardown_epoch=epoch,
                )
            except (AdoptedTurnBusyError, TeardownRacedError):
                # The implicit resume reattached a Host still running its own
                # turn, or a stop, end or resync started: this prompt queues,
                # and the heartbeat delivers it once that turn or teardown ends.
                session._stop_requested = stop_requested
                turn_live = True
            except asyncio.CancelledError:  # preempted before it was sent
                session._stop_requested = stop_requested
                raise
            else:
                return (
                    {
                        "queued": False,
                        "turn_index": turn_index,
                        "status": session.status.value,
                    },
                    None,
                )

        queued = enqueue_row(self, session, prompt, caller_id)
        # If no turn is live to drain the queue on settle -- and we are not
        # mid-drain -- kick delivery now, resuming a recoverable STOPPED session
        # if needed. A live turn's settle tail (or the post-restart resume) will
        # drain otherwise. Arm recovery HERE, at admission -- not later inside
        # the kick's resume_session() call -- so an explicit stop racing this
        # admission cannot leave the session dormant despite a queued prompt
        # already committed to running it (review of #3058).
        kick_session = session if not turn_live and not self._draining else None
        if not admissible(session, epoch):
            defer_kick(session)  # the heartbeat kicks it once that teardown ends
        if kick_session is not None and session.status == SessionStatus.STOPPED and not no_resume:
            from .acquisition_worktree_writer import DELIVERY_KEY
            from .creation_worktree_writer import JOURNAL_KEY as CREATION_WRITER_KEY

            if not {DELIVERY_KEY, CREATION_WRITER_KEY}.intersection(session.target.venue or {}):
                self._set_background_recovery_enabled(session, True)
        return queued, kick_session

    async def _kick_pending_drain(self, session: Session, *, allow_resume: bool = True) -> None:
        """Start draining a queue when no turn-settle will do it for us.

        For an IDLE session with a live client, drain directly. For a
        recoverable STOPPED session (queue outlived a restart, or a fresh submit
        landed on a dormant session) or an IDLE one whose client disconnected,
        resume it -- ``resume_session`` drains as
        it lands IDLE -- unless ``allow_resume`` is off (a stop notice, whose
        session a racing stop may just have stopped). Best-effort: a failure here
        leaves the rows durably queued for the next resume/settle, never lost.
        """
        self = cast("SessionManager", self)
        from .managed_stop_state import prompt_fenced

        if prompt_fenced(self, session.session_id):
            return
        try:
            if session.status == SessionStatus.IDLE and self._client_running(session):
                await self._drain_pending_prompts(session)
            elif (allow_resume and session.status in (SessionStatus.STOPPED, SessionStatus.IDLE)
                    and session.acp_session_id):
                # STOPPED, or IDLE with a disconnected client: its fenced
                # recovery delivers what was queued behind the lost transport.
                await self.resume_session(session.session_id)
        except TeardownRacedError:
            defer_kick(session)  # a stopped session stays stopped; see _kick_held_queue
        except Exception as exc:
            log.warning(
                "Kick-drain for session %s failed (queue preserved): %s",
                session.session_id, exc,
            )

    async def _drain_pending_prompts(self, session: Session) -> None:
        """Deliver the next durable queued prompt, if the session can run it.

        Called from the turn-settle tail and the resume idle-tail. Atomically
        admits one queued row; the follow-up's own settle re-invokes this,
        so the queue drains one-per-turn in FIFO order. Only drains an IDLE
        session with a live client -- if the process is dead, a later resume
        drains instead, so a queued message is never lost to a dead process, and
        queue consumption and turn persistence commit atomically.
        """
        self = cast("SessionManager", self)
        async with session._turn_start_lock:
            if self._sessions.get(session.session_id) is not session:
                return
            await self._drain_pending_prompts_locked(session)

    async def _drain_pending_prompts_locked(self, session: Session) -> None:
        """Submit one queued prompt while teardown is excluded."""
        self = cast("SessionManager", self)
        from .managed_stop_state import prompt_fenced

        epoch = admission_epoch(session)
        if prompt_fenced(self, session.session_id) or teardown_active(session):
            return
        if session.status != SessionStatus.IDLE:
            return
        if not self._client_running(session):
            return
        if await self._hosted_turn_live(session):
            return  # the heartbeat kicks the drain once the Host's turn ends
        if not admissible(session, epoch):
            defer_kick(session)
            return
        while True:
            row = self._db.peek_pending_prompt(session.session_id)
            if row is None:
                return
            prompt = row["prompt"]
            turn_index = session.turn_count
            try:
                await self._submit_prompt_locked(
                    session.session_id, prompt, pending_prompt_id=row["id"],
                    pending_prompt_caller_id=row.get("caller_id"),
                    no_resume=True, teardown_epoch=epoch,
                )
            except TeardownRacedError:
                defer_kick(session)  # the row stays queued
                return
            except PendingPromptRemovedError:
                log.info(
                    "Queued prompt %d for session %s removed before admission; checking next",
                    row["id"], session.session_id,
                )
                continue
            except (Exception, asyncio.CancelledError) as exc:
                persisted = self._db.get_turn(session.session_id, turn_index) is not None
                log.error(
                    "Dequeued prompt for session %s interrupted: %s: %s -- %s",
                    session.session_id, type(exc).__name__, exc,
                    "turn already persisted" if persisted else "queue not consumed by admission",
                )
                if isinstance(exc, asyncio.CancelledError):
                    raise
            return

    def _clear_pending_queue(self, session: Session, *, reason: str) -> int:
        """Drop a session's whole durable queue; emit ``queue_cleared`` if any.

        The shared teardown path for interrupt/end (and any future rollback):
        mirrors NF's "queue cleared if cancelled, ended, or rolled" so queued
        follow-ups never resurface against a session the operator tore down.
        Returns how many rows were removed.
        """
        self = cast("SessionManager", self)
        removed = self._db.clear_pending_prompts(session.session_id)
        if removed and session.event_log:
            session.event_log.append("queue_cleared", {
                "removed": removed,
                "reason": reason,
            })
        return removed

    def list_pending_queue(self, session_id: str) -> list[dict[str, Any]]:
        """Snapshot a session's durable queue in FIFO order (route/CLI read)."""
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        if session_id not in self._sessions:
            raise KeyError(f"Session {session_id} not found")
        return self._db.list_pending_prompts(session_id)

    def remove_pending_prompt(self, session_id: str, queue_id: int) -> bool:
        """Drop one queued prompt by id (operator drops a chip). True if hit."""
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        removed = self._db.remove_pending_prompt(session_id, queue_id)
        if removed and session.event_log:
            session.event_log.append("prompt_removed", {"queue_id": queue_id})
        return removed

    def clear_pending_queue(self, session_id: str) -> int:
        """Clear a session's whole durable queue on operator request."""
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        return self._clear_pending_queue(session, reason="cleared")

    async def _run_prompt(
        self, session: Session, turn_index: int, prompt: str, *,
        native_attempt: NativeTurnAttempt | None = None,
        content_source: NativeContentSource | None = None,
    ) -> None:
        """Background task: send prompt via ACP and persist the result."""
        self = cast("SessionManager", self)
        try:
            if session.client is None:
                raise RuntimeError("Prompt consumer has no client")
            from .managed_stop_state import begin_prompt, record_completion

            consumer = session.client if native_attempt is None else native_attempt.owner.client
            source_matches = (
                content_source is not None
                and content_source.matches(session)
                and self._sessions.get(session.session_id) is session
            )
            begin_prompt(consumer)
            result = await (
                consumer.send_prompt(prompt) if native_attempt is None
                else consumer.send_prompt(prompt, native_attempt=native_attempt)
            )
            if session.client is consumer:
                record_completion(consumer)

            from .native_content_origin import completed_origin

            completed_at = time.time()
            response_text = result.get("response_text", "")
            stop_reason = result.get("stop_reason")
            origin = None
            if (
                source_matches
                and content_source is not None
                and content_source.matches(session)
                and self._sessions.get(session.session_id) is session
                and not result.get("error")
                and isinstance(response_text, str)
                and (stop_reason is None or isinstance(stop_reason, str))
                and not str(stop_reason).lower().startswith(("error", "cancel", "interrupted"))
            ):
                origin = completed_origin(
                    session_id=session.session_id, turn_index=turn_index,
                    native_session_id=content_source.native_session_id,
                    response_text=response_text, stop_reason=stop_reason, completed_at=completed_at,
                )
            # Persist completed turn
            self._db.update_turn(
                session.session_id,
                turn_index,
                response_text=response_text,
                thought_text=result.get("thought_text", ""),
                stop_reason=stop_reason,
                tool_calls_json=json.dumps(result.get("tool_calls", [])),
                completed_at=completed_at,
                native_content_origin_json=origin,
            )
            from .cold_outages import provider_result

            provider_result(self, session, turn_index, result)

            publish(session, status=SessionStatus.IDLE)
            self._db.update_session_status(
                session.session_id, SessionStatus.IDLE.value, time.time()
            )

        except asyncio.CancelledError:
            from .cold_outages import provider_result

            provider_result(self, session, turn_index, None)
            raise
        except Exception as exc:
            from .cold_outages import provider_result

            provider_result(self, session, turn_index, None)
            log.error(
                "Prompt failed for session %s turn %d: %s",
                session.session_id, turn_index, exc,
            )
            self._db.update_turn(
                session.session_id,
                turn_index,
                stop_reason=f"error: {exc}",
                completed_at=time.time(),
            )
            publish(session, status=SessionStatus.IDLE)
            self._db.update_session_status(
                session.session_id, SessionStatus.IDLE.value, time.time()
            )

        # Always drive the event log to a terminal state so no consumer is left
        # mirroring a turn that never ends. On the happy path this trails the
        # client's turn_complete; on failure it is paired with the client's
        # (now non-hanging) error -- either way the stream reaches idle, matching
        # the synthetic idle a resync would emit (issue #22).
        if session.event_log:
            session.event_log.append("session_state_changed", {
                "status": SessionStatus.IDLE.value,
            })

        # Turn done: refresh the session host's reapable state (idle + no active
        # background tasks), so a subsequently-lost front can self-reap the idle
        # child (#51).
        await self._notify_host_reapable(session)

        session.touch()

        # Deliver the next durable queued follow-up now that the turn settled.
        # One-per-turn FIFO: this drains a single row and submits it; that turn's
        # own settle re-enters here for the next. Atomic queue-to-turn commit, and
        # a no-op when the queue is empty or the process has since died.
        await self._drain_pending_prompts(session)

        # If a context-pressure handoff came due mid-turn and the queue is now
        # drained (session still idle), roll the worktree to a fresh successor.
        # A pending drained-prompt above leaves the session RUNNING, so this
        # no-ops until the queue empties -- the handoff then carries no work.
        self._schedule_auto_handoff_if_pending(session)

    def _handle_usage_update(
        self, session: Session, data: dict[str, Any]
    ) -> None:
        """Persist context usage and emit threshold warnings.

        Merge semantics: only the fields actually present in ``data`` are
        advanced. In particular ``usage_model`` is preserved unless a *real*
        model is reported -- copilot's ACP ``UsageUpdate`` carries ``model=None``
        every turn, so a naive overwrite kept wiping the model the client applied
        via ``session/set_config_option`` (dotfiles#790), leaving ``usage_model``
        perpetually NULL so ``status`` could never show the dispatched agent's
        model. The client re-emits the *applied* model through this same path
        (a model-only ``usage_update``), so the last-known model sticks.
        """
        self = cast("SessionManager", self)
        now = time.time()
        if "context_size" in data:
            session.context_size = data.get("context_size")
        if "context_used" in data:
            session.context_used = data.get("context_used")
        model = data.get("model")
        if model:
            session.usage_model = model
        session.last_usage_at = now

        ctx_size = session.context_size
        ctx_used = session.context_used
        self._db.update_session_usage(
            session.session_id,
            context_size=ctx_size,
            context_used=ctx_used,
            usage_model=session.usage_model,
            now=now,
        )

        # Check thresholds and emit warnings
        if ctx_size and ctx_used is not None and ctx_size > 0:
            pct = ctx_used / ctx_size * 100
            thresholds = self._thresholds

            if pct >= thresholds.critical and "critical" not in session._crossed_thresholds:
                session._crossed_thresholds.add("critical")
                if session.event_log:
                    session.event_log.append("context_critical", {
                        "context_size": ctx_size,
                        "context_used": ctx_used,
                        "context_pct": round(pct, 1),
                        "threshold": thresholds.critical,
                        "message": "Context window usage critical -- consider handoff",
                    })
                # Context-pressure handoff (opt-in): mark a handoff owed, then
                # fire it once the session is idle. Usage typically crosses
                # critical mid-turn, so the turn-settle path (_run_prompt) drives
                # the deferred cutover; if we are already idle (usage arrived out
                # of turn), _schedule_auto_handoff_if_pending fires it now.
                if self._auto_handoff_eligible(session):
                    session._handoff_pending = True
                    self._schedule_auto_handoff_if_pending(session)

            elif pct >= thresholds.warning and "warning" not in session._crossed_thresholds:
                session._crossed_thresholds.add("warning")
                if session.event_log:
                    session.event_log.append("context_warning", {
                        "context_size": ctx_size,
                        "context_used": ctx_used,
                        "context_pct": round(pct, 1),
                        "threshold": thresholds.warning,
                        "message": "Context window usage elevated -- prepare for handoff",
                    })

    def _host_reapable(self, session: Session) -> bool:
        """Is the child safe to free? True only when its turn has completed and
        no background sub-agents are still running (#51)."""
        self = cast("SessionManager", self)
        if (
            session.status != SessionStatus.IDLE or session.has_active_background_tasks
            or session._native_turn_transport is not None
            # A reattached Host may still run a turn this bridge did not start.
            or getattr(session.client, "adopted_hosted_turn", False) is True
        ):
            return False
        from .acquisition_launch_owner import session_association

        return session_association(self, session) is None

    def _is_codespace_target(self, target: "SpawnTarget") -> bool:
        """True if this target is a CodeSpace boundary agent -- structured
        ``codespace`` metadata, or a codespace-shaped ``spawn_command``. Such a
        target must run under a Session Host (never the process-owned path), so
        ``connect`` refuses to fall through to that path for one. A CodeSpace
        target that cannot be resolved to a spawner is a misconfiguration to
        surface, not to silently honor."""
        cs = getattr(target, "codespace", None)
        if isinstance(cs, dict) and cs.get("name"):
            return True
        sc = getattr(target, "spawn_command", None)
        if sc:
            try:
                from .session_host.codespace_transport import parse_codespace_target
                if parse_codespace_target(sc) is not None:
                    return True
            except Exception:
                pass
        return False

    @staticmethod
    def _client_running(session: Session) -> bool:
        client = session.client
        return client is not None and bool(client.is_running)

    def _session_host_client(self, session: Session) -> Any:
        """The session's host control channel, or None if not host-backed."""
        if session.client is None:
            return None
        return getattr(session.client, "session_host_client", None)

    async def _notify_host_reapable(self, session: Session) -> None:
        """Push the child's current reapable state to its session host, so the
        host can self-reap it if the front is later lost (#51). No-op for a
        non-host-backed session; best-effort so it never disturbs a turn."""
        hc = self._session_host_client(session)
        if hc is None or session._lifecycle_lock.locked():
            return
        with contextlib.suppress(Exception):
            await hc.send_status(self._host_reapable(session))

    async def _detach_host(self, session: Session, *, preserve_host: bool = False) -> None:
        """Detach without reaping a Host retained for frontend recovery."""
        hc = self._session_host_client(session)
        if hc is None:
            return
        with contextlib.suppress(Exception):
            await hc.detach(False if preserve_host else self._host_reapable(session))

    async def _kick_held_queue(self, session: Session) -> None:
        """Deliver a queue that no turn settle is left to drain.

        A prompt queued while a stop, end or resync ran is kicked once it
        ends; a stopped session stays stopped. A reattached Host that died
        leaves a disconnected adopted client no inspection can reach: once
        its launch is resolved ended (:func:`adopted_turn.host_gone`), its
        fenced recovery delivers what was queued behind it. A recovery that
        fails stays owed (:mod:`queued_recovery`) whatever client it leaves.
        """
        self = cast("SessionManager", self)
        sid, client, epoch = session.session_id, session.client, admission_epoch(session)
        if session._lifecycle_lock.locked() or teardown_active(session):
            return
        owed = queued_recovery.owed(session)
        if owed and self._client_running(session):
            queued_recovery.settle(session)  # recovered by another route
            return
        idle, stopped = SessionStatus.IDLE, SessionStatus.STOPPED
        recoverable = (idle, stopped) if owed else (idle,)
        resume = (
            not self._draining and not self._client_running(session)
            and session.status in recoverable
            and session.background_recovery_enabled
            and (queued_recovery.due(session) if owed else (
                is_adopted(client) and await host_gone(self, session)
            ))
            # A stop, end or resync that began during the read keeps the queue.
            and admissible(session, epoch) and session.client is client
            and session.status in recoverable and session.background_recovery_enabled
        )
        if not (take_deferred_kick(session) or resume):
            return
        if not self._db.count_pending_prompts(sid):
            if resume:
                queued_recovery.settle(session)  # nothing is left to deliver
            return
        with resume_epoch(session, epoch):
            await self._kick_pending_drain(session, allow_resume=resume)
        if not resume or self._sessions.get(sid) is not session:
            return
        if self._client_running(session) or admission_epoch(session) != epoch:
            # Recovered, or a stop, end or resync since took the session over.
            queued_recovery.settle(session)
            return
        if not session.background_recovery_enabled:
            return  # an explicit stop retired it
        failures = queued_recovery.note_failure(session)
        if self._can_background_dormant_after_failure(session, failures):
            try:
                await self.stop_session(sid, cancel_turn=False, allow_background_recovery=False)
            except Exception as exc:  # the next heartbeat retries; others still run
                log.warning("Dormant stop of session %s failed: %s", sid, exc)

    async def refresh_host_reapable(self) -> None:
        """Reconcile every host-backed session's reapable state to its host.

        A periodic backstop (called from the heartbeat) beneath the precise
        turn-boundary STATUS pushes: it catches an initial idle session that has
        run no turn yet, and background-sub-agent transitions that occur outside
        a turn boundary -- so the host's ``_last_reapable`` never drifts stale
        enough to reap a session that is actually busy, or to miss reaping a
        genuinely idle one (#51)."""
        self = cast("SessionManager", self)
        sessions = list(self._sessions.values())
        # Every due adopted Host is asked at once under one deadline; one now
        # reporting its turn ended delivers what was queued behind it.
        for session in await inspect_due(self, sessions):
            if (not session._lifecycle_lock.locked()
                    and self._db.count_pending_prompts(session.session_id) > 0):
                await self._kick_pending_drain(session, allow_resume=False)
        # A held queue's recovery may relaunch: each runs owned, under one budget.
        await run_pass(self, "held_queue", {
            session.session_id: functools.partial(self._kick_held_queue, session)
            for session in sessions
        })
        for session in sessions:
            await self._notify_host_reapable(session)
        from .managed_messages import drain_ready

        await drain_ready(self)
