"""Context-pressure auto-handoff helpers."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from functools import wraps
import time
import uuid
from typing import TYPE_CHECKING, Any, cast

from .session_state import publish
from .session_status import SessionStatus
from .acquisition_worktree_writer import (
    current, handoff_state, lineage_errors, require_target, session_writer,
)
from .acquisition_contract import AcquisitionRefused
from .pending_stop import StopUnconfirmedError
from .session_manager import DaemonDrainingError, Session, _workspace_key, log

if TYPE_CHECKING:
    from .session_manager import SessionManager


def _exclude_native_enrollment(
    method: Callable[..., Awaitable[Session]],
) -> Callable[..., Awaitable[Session]]:
    @wraps(method)
    async def run(manager: SessionManager, session_id: str, **kwargs: Any) -> Session:
        resolved = manager._resolve_ref(session_id) or session_id
        session = manager._sessions.get(resolved)
        if session is None:
            raise KeyError(f"Session {resolved} not found")
        if session._handoff_in_progress:
            raise ValueError(f"Session {resolved} handoff is already in progress")
        session._handoff_in_progress = True
        try:
            return await method(manager, resolved, **kwargs)
        finally:
            session._handoff_in_progress = False

    return run


class _SessionHandoffMixin:
    """Context-pressure auto-handoff helpers."""

    def _auto_handoff_eligible(self, session: Session) -> bool:
        """Is this session a candidate for policy-driven in-place handoff?

        False unless the operator opted in (`auto_handoff.enabled`), and never
        for a single-checkout (command/CodeSpace) agent -- those cannot host
        predecessor and successor at once, so the spawn-then-retire cutover does
        not apply (their retire-before-spawn variant is deferred, mirroring the
        guard in ``handoff_session``)."""
        self = cast("SessionManager", self)
        if not self._auto_handoff.enabled:
            return False
        if session._native_turn_transport is not None:
            return False
        from .acquisition_launch_owner import session_association

        if session_association(self, session) is not None:
            return False
        if session.target.type == "remote-acp":
            return False
        if _workspace_key(session.agent_name, session.target, session.caller_id):
            return False
        return True

    @staticmethod
    def _is_over_critical(session: Session) -> bool:
        """True once the session has crossed the critical context threshold."""
        return "critical" in session._crossed_thresholds

    def _schedule_auto_handoff_if_pending(self, session: Session) -> None:
        """Fire a deferred context-pressure handoff if one is owed and the
        session has settled to idle. Called at turn-settle (and after an
        out-of-turn usage update). No-op unless a handoff is pending, the
        session is idle, and the policy still permits it.

        The ``unwatched_only`` preference is honored here (proactive path): a
        session a human is streaming is left pending -- not rolled out from
        under -- and re-evaluated on its next settle. The prompt-triggered path
        (`submit_or_queue_prompt`) bypasses this and hands off directly, because
        the sender is explicitly asking for the next turn."""
        self = cast("SessionManager", self)
        if not session._handoff_pending or session._stop_settling:
            return
        if session._stop_requested:  # a cooperative stop's notice settled: the stop comes next
            session._handoff_pending = False
            return
        if session.status != SessionStatus.IDLE:
            return
        if not self._auto_handoff_eligible(session):
            session._handoff_pending = False
            return
        if self._auto_handoff.unwatched_only and session.subscriber_count > 0:
            return  # a human is attached; defer until unwatched
        session._handoff_pending = False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._run_auto_handoff(session.session_id))
        self._auto_handoff_tasks.add(task)
        task.add_done_callback(self._auto_handoff_tasks.discard)

    async def _run_auto_handoff(self, session_id: str) -> None:
        """Perform a policy-driven handoff and migrate unbound legacy follow-ups.
        Managed inputs retain their original native binding and receipt.
        Best-effort: a failed handoff logs and leaves the
        predecessor current (``handoff_session`` never orphans the worktree)."""
        self = cast("SessionManager", self)
        try:
            pending = [dict(row) for row in self._db.execute_read(
                "SELECT p.* FROM pending_prompts p WHERE p.session_id=? "
                "AND NOT EXISTS (SELECT 1 FROM managed_message_receipts m WHERE m.queue_id=p.id) "
                "ORDER BY p.id",
                (session_id,),
            )]
        except Exception:
            pending = []
        try:
            successor = await self.handoff_session(
                session_id, reason="context-pressure"
            )
        except Exception as exc:
            log.warning("Auto-handoff of %s failed: %s", session_id, exc)
            return
        for row in pending:
            try:
                await self.submit_or_queue_prompt(
                    successor.session_id,
                    row["prompt"],
                    caller_id=row.get("caller_id"),
                )
            except Exception as exc:
                log.warning(
                    "Auto-handoff could not transfer queued prompt %s from %s to %s: %s",
                    row.get("id"),
                    session_id,
                    successor.session_id,
                    exc,
                )
                continue
            with contextlib.suppress(Exception):
                self._db.remove_pending_prompt(session_id, row["id"])

    @staticmethod
    def _build_handoff_prompt(session: Session) -> str:
        """The self-contained instruction that asks a retiring child to author
        its own continuation brief. Deliberately does NOT depend on any handoff
        skill being installed in the child -- the structure is inlined here so a
        plain ``copilot --acp`` child produces a usable brief."""
        return (
            "SYSTEM: Your context window is nearly full and this session is about "
            "to be handed off to a fresh successor session in the SAME worktree. "
            "Author a CONTINUATION BRIEF that lets the successor resume your work "
            "with no access to this conversation. Respond with the brief ONLY -- "
            "no preamble, no questions, no offer to continue.\n\n"
            "Write the brief in Markdown with these sections:\n"
            "## Objective -- the goal you are pursuing (1-3 sentences).\n"
            "## State -- what is done, what is in progress, and key decisions or "
            "findings so far.\n"
            "## Files -- files created or modified and their purpose.\n"
            "## Next steps -- the concrete next actions, in order.\n"
            "## Gotchas -- pitfalls, constraints, or context the successor must "
            "know.\n\n"
            "Be specific and self-contained: name paths, commands, ids, issue and "
            "PR numbers, and branch names explicitly rather than referring to "
            "'the above'."
        )

    @staticmethod
    def _build_seed_prompt(brief: str) -> str:
        """Wrap a continuation brief as the successor's opening turn."""
        return (
            "You are the successor session continuing work in this worktree after "
            "an automatic context handoff. The previous session has been retired "
            "because its context window filled. Below is its continuation brief -- "
            "pick the work up from it and keep going.\n\n"
            "----- CONTINUATION BRIEF -----\n"
            f"{brief}\n"
            "----- END BRIEF -----"
        )

    def _synthesize_handoff_brief(self, session: Session) -> str:
        """Fallback brief built from session-side state, used when the child
        cannot author one (dead client, errored turn, empty reply)."""
        self = cast("SessionManager", self)
        rows = self._db.execute_read(
            "SELECT prompt FROM turns WHERE session_id=? ORDER BY turn_index ASC "
            "LIMIT 1",
            (session.session_id,),
        )
        first_prompt = rows[0]["prompt"] if rows else "(original request unknown)"
        return (
            "## Objective\n"
            f"Continue the work started in the predecessor session for worktree "
            f"`{session.caller_id or 'unknown'}` (agent "
            f"`{session.agent_name or 'unknown'}`).\n\n"
            "## State\n"
            f"The predecessor ran {session.turn_count} turn(s) before its context "
            "window filled. An agent-authored brief could not be produced, so this "
            "is a minimal synthesized handoff.\n\n"
            "## Original request\n"
            f"{first_prompt}\n\n"
            "## Next steps\n"
            "Re-establish context from the worktree itself -- recent git log, "
            "modified files, and any effort/plan/README docs -- then resume the "
            "original request above."
        )

    async def _run_turn_sync(self, session: Session, prompt: str) -> str:
        """Run one prompt to completion synchronously and return the agent's
        reply text. Unlike :meth:`submit_prompt` (which backgrounds the turn and
        returns only a turn index), this awaits ``turn_complete`` so the caller
        gets the response text -- exactly what handoff-brief authoring needs.

        The session must be IDLE with a live client. Status is driven RUNNING for
        the duration and restored to IDLE afterward so watchdogs and the
        concurrency guard see a coherent state.
        """
        self = cast("SessionManager", self)
        from .acp_turn_continuity import flush_superseded_out_of_turn

        flush_superseded_out_of_turn(session)
        turn_index = session.turn_count
        native_owner = session._native_turn_transport
        if native_owner is None:
            from .acquisition_launch_owner import require_unassociated_session

            require_unassociated_session(self, session, operation="handoff prompt")
        native_attempt = native_owner.attempt(turn_index, prompt) if native_owner is not None else None
        now = time.time()
        self._db.create_turn(
            session.session_id, turn_index, prompt, now,
            runtime_admission=native_owner.admission if native_owner is not None else None,
            native_consumer=native_owner.consumer if native_owner is not None else None,
        )
        session.turn_count += 1
        publish(session, status=SessionStatus.RUNNING)
        session.last_output_at = now
        self._db.update_session_status(
            session.session_id, SessionStatus.RUNNING.value, now
        )
        result: dict[str, Any] | None = None
        try:
            assert session.client is not None
            result = await (
                session.client.send_prompt(prompt) if native_attempt is None
                else native_attempt.owner.client.send_prompt(prompt, native_attempt=native_attempt)
            )
        except Exception as exc:
            self._db.update_turn(
                session.session_id,
                turn_index,
                stop_reason=f"error: {exc}",
                completed_at=time.time(),
            )
            raise
        finally:
            publish(session, status=SessionStatus.IDLE)
            self._db.update_session_status(
                session.session_id, SessionStatus.IDLE.value, time.time()
            )
        text = ""
        if isinstance(result, dict):
            text = result.get("response_text", "") or ""
        self._db.update_turn(
            session.session_id,
            turn_index,
            response_text=text,
            stop_reason=(result or {}).get("stop_reason")
            if isinstance(result, dict) else None,
            completed_at=time.time(),
        )
        return text

    @_exclude_native_enrollment
    @session_writer
    async def handoff_session(
        self,
        session_id: str,
        *,
        reason: str | None = None,
        seed: bool = True,
        seed_text: str | None = None,
        handoff_token: str | None = None,
    ) -> Session:
        """Hand a hosted session off to a fresh successor in the same worktree.

        The in-place, bridge-native analogue of the interactive context handoff:

        1. Build the successor's opening prompt: either use an externally
           supplied seed verbatim, or ask the retiring child to author a
           continuation brief (synthesize one from session state if it cannot)
           and wrap it as the warm-start prompt.
        2. Spawn a successor with the SAME target (same worktree, agent, caller).
        3. Record a durable two-way predecessor/successor link.
        4. Announce the changeover with a ``session_handoff`` event on BOTH the
           predecessor's and the successor's event streams, so every caller --
           a UI following the worktree, a bridge-as-agent host, a CLI reader --
           follows the baton in place rather than staring at a retired session.
        5. Seed the successor's opening turn with the brief so it resumes warm.
        6. Retire the predecessor (``stop_session`` -> STOPPED/resumable, its
           transcript and succession link preserved).

        Ordering is spawn-then-retire so a failed successor spawn leaves the
        predecessor untouched and current -- a handoff never orphans the
        worktree. Returns the successor session.

        The self-authored-brief path is the normal and currently only
        self-contained route for agent-bridge's own ACP-hosted sessions,
        including usage-driven auto-handoff. ``seed_text`` is optional
        enrichment for an external caller that already composed the exact
        successor opening turn; it does not change the default ACP behavior or
        create any dependency on Copilot CLI extensions being active in the
        hosted child.
        """
        self = cast("SessionManager", self)
        if self._draining:
            raise DaemonDrainingError("handoff")
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        retained = handoff_state(self._db, session_id)
        inputs = {
            "reason": reason, "seed": seed, "seed_text": seed_text, "handoff_token": handoff_token,
        }
        if retained is not None and retained["inputs"] != inputs:
            raise AcquisitionRefused("handoff_pending", "original handoff inputs cannot be replaced")
        if retained is not None and retained["stage"] == "completed":
            successor = self._sessions.get(retained["successor_id"])
            if successor is None or successor.acp_session_id != retained.get("native_session_id"):
                raise AcquisitionRefused("handoff_pending", "original successor is unavailable")
            require_target(successor.target)
            return successor
        from .acquisition_launch_owner import require_unassociated_session

        require_unassociated_session(self, session, operation="lifecycle handoff")
        if session._native_turn_transport is not None:
            from .runtime_custody import RuntimeCustodyError

            raise RuntimeCustodyError("Selected native transport lifecycle handoff is not enrolled")
        from .hosting_policy import require_session_hosting
        from .cold_outages import assert_prompt_allowed

        hosting_fence = await require_session_hosting(self, session, operation="handoff successor")
        require_unassociated_session(self, session, operation="lifecycle handoff")
        assert_prompt_allowed(self._db, session_id, None)
        # A cooperative stop announced before or at any point during this
        # handoff wins: never leave a successor the stop can't reach.
        def stop_arrived() -> bool:
            return hosting_fence.changed(self)

        # Single-checkout (CodeSpace/command) agents cannot host predecessor and
        # successor at once, so the spawn-then-retire ordering below does not
        # apply; that path needs retire-before-spawn and is deferred.
        if _workspace_key(session.agent_name, session.target, session.caller_id):
            raise ValueError(
                f"Session {session_id} is a single-checkout (command) agent; "
                "in-place handoff for those is not yet supported"
            )
        if session.status not in (SessionStatus.IDLE, SessionStatus.STOPPED):
            raise ValueError(
                f"Session {session_id} is {session.status.value}, not idle -- "
                "cannot hand off mid-turn"
            )

        # A live child is needed to author the brief; auto-resume a recoverable
        # STOPPED session, mirroring submit_prompt.
        if retained is None and (not session.client or not session.client.is_running):
            if not session.acp_session_id:
                raise RuntimeError(
                    f"Session {session_id} has no live child and no ACP id -- "
                    "cannot hand off"
                )
            publish(session, status=SessionStatus.STOPPED)
            await self.resume_session(session_id, drain=False)
            hosting_fence = hosting_fence.after_authorized_resume(self)

        assert_prompt_allowed(self._db, session_id, None)
        # 1. Resolve the successor's opening turn. External requestors may
        #    provide the exact prompt text; otherwise the predecessor authors a
        #    brief and agent-bridge wraps it as the successor seed.
        external_seed = (seed_text or "").strip()
        brief = ""
        seed_prompt = ""
        seed_source = "external" if external_seed else "agent-authored"
        if retained is not None:
            brief = retained["brief"]
            seed_prompt = retained["seed_prompt"]
            seed_source = retained["seed_source"]
        elif external_seed:
            brief = external_seed
            seed_prompt = external_seed
        else:
            try:
                brief = (
                    await self._run_turn_sync(
                        session, self._build_handoff_prompt(session)
                    )
                ).strip()
            except Exception as exc:
                log.warning(
                    "Handoff brief authoring failed for %s: %s", session_id, exc
                )
            if not brief:
                brief = self._synthesize_handoff_brief(session)
                seed_source = "synthesized"
            seed_prompt = self._build_seed_prompt(brief)
        if retained is None and session.event_log:
            session.event_log.append(
                "handoff_brief",
                {
                    "brief": brief,
                    "reason": reason,
                    "source": seed_source,
                    "handoff_token": handoff_token,
                },
            )

        # 2. Spawn the successor in the SAME worktree. Local worktree agents are
        #    unguarded, so predecessor + successor briefly coexist; the
        #    predecessor is retired only after the successor is confirmed up.
        #    A cooperative stop announced meanwhile wins: no successor it
        #    wouldn't reach (re-checked once the successor is up, too).
        if stop_arrived():
            raise RuntimeError(f"Handoff of {session_id} abandoned: a stop was requested")
        assert_prompt_allowed(self._db, session_id, None)
        recovering = retained is not None
        if retained is None and current() is not None:
            retained = handoff_state(self._db, session_id, create={
                "inputs": inputs, "successor_id": str(uuid.uuid4())[:12],
                "brief": brief, "seed_prompt": seed_prompt, "seed_source": seed_source,
            })
        if recovering:
            successor = self._sessions.get(retained["successor_id"])
            if successor is None:
                raise AcquisitionRefused("handoff_pending", "original successor start is unconfirmed")
            require_target(successor.target)
            if (
                retained.get("native_session_id") is not None
                and successor.acp_session_id != retained["native_session_id"]
            ):
                raise AcquisitionRefused("handoff_pending", "original successor native identity changed")
            if successor.status == SessionStatus.STOPPED and successor.acp_session_id:
                successor = await self.resume_session(successor.session_id, drain=False)
        else:
            from .placement_resume import handoff_anchor_kwargs

            if retained is not None:
                handoff_state(self._db, session_id, stage="spawning")
            successor = await self.start_session(
                session.target,
                agent_name=session.agent_name,
                caller_id=session.caller_id,
                caller_session_id=session.caller_session_id,
                mcp_servers=[dict(server) for server in session.mcp_servers],
                model=session.model_override,
                effort=session.effort_override,
                replace_session_id=session_id,
                creation_session_id=retained["successor_id"] if retained is not None else None,
                **handoff_anchor_kwargs(self._db, session),
            )
        if successor.status != SessionStatus.IDLE:
            # Spawn failed -- retain the predecessor and surface the failure so
            # the worktree is never left headless.
            if session.event_log:
                session.event_log.append("handoff_failed", {
                    "reason": reason,
                    "successor_id": successor.session_id,
                    "successor_status": successor.status.value,
                    "message": "successor failed to start; predecessor retained",
                })
            raise RuntimeError(
                f"Handoff of {session_id} aborted: successor "
                f"{successor.session_id} failed to start "
                f"({successor.status.value}); predecessor retained"
            )
        if stop_arrived():
            with contextlib.suppress(Exception):
                await self.end_session(successor.session_id, force=True)
            raise RuntimeError(f"Handoff of {session_id} abandoned: a stop was requested")
        if retained is not None and retained["stage"] in {"prepared", "spawning"}:
            retained = handoff_state(
                self._db, session_id, stage="started", native_session_id=successor.acp_session_id,
            )

        # 3. Persist the two-way succession link.
        now = time.time()
        self._db.link_succession(session_id, successor.session_id, now)
        session.successor_id = successor.session_id

        # 3b. Phase 4b (worktree-self-knowledge): write the succession into the
        #     agent-worktrees GROUND LAYER -- the authoritative, single-owner
        #     lineage the facility derives the head from. The `_db` link above is
        #     the bridge's *private* event bookkeeping; the source of truth is the
        #     ground layer (the vision's *derive-dont-duplicate*). One atomic
        #     write marks the predecessor `handed-off` + makes the successor the
        #     derived head; a companion note mirrors the handoff into the worktree
        #     record's history. LOCAL worktrees only (a remote worktree's ground
        #     layer lives on its own machine); best-effort / fail-open.
        gl_worktree = getattr(session.target, "worktree_id", None)
        gl_local = getattr(session.target, "type", None) == "local"
        gl_dir = getattr(session.target, "cwd", None)
        pred_acp = session.acp_session_id
        succ_acp = successor.acp_session_id
        if gl_local and gl_worktree and pred_acp and succ_acp and (
            retained is None or retained["stage"] == "started"
        ):
            from . import worktree_lineage
            # The successor's own start_session already registered it into the
            # ground layer (4a, synchronous), so link-succession finds it tracked.
            with lineage_errors():
                worktree_lineage.link_succession(
                    gl_worktree, pred_acp, succ_acp, worktree_dir=gl_dir,
                )
            with lineage_errors():
                worktree_lineage.note_handoff(
                    gl_worktree, pred_acp, title=(reason or "context-pressure"),
                    worktree_dir=gl_dir,
                )
        if retained is not None and retained["stage"] == "started":
            retained = handoff_state(self._db, session_id, stage="linked")

        # 4. Announce the changeover on BOTH event streams.
        payload = {
            "rolled_from": session_id,
            "rolled_to": successor.session_id,
            "predecessor_acp": session.acp_session_id,
            "successor_acp": successor.acp_session_id,
            "worktree_id": session.caller_id,
            "reason": reason or "context-pressure",
            "summary": brief[:1000],
            "seed_source": seed_source,
        }
        if handoff_token:
            payload["handoff_token"] = handoff_token
        if session.event_log:
            session.event_log.append("session_handoff", payload)
        if successor.event_log:
            successor.event_log.append("session_handoff", payload)

        # 5. Seed the successor's opening turn with the brief (fire-and-forget;
        #    the successor processes it as its first turn). Phase 4c: prepend the
        #    successor's ground-layer role + the worktree history digest, because
        #    the `sessionStart` role/digest hook CANNOT fire under `copilot --acp`
        #    -- so the ACP successor learns its lineage from its opening turn
        #    instead. Fail-open: a missing digest never blocks the warm seed.
        if seed and (retained is None or retained["stage"] == "linked"):
            if gl_local and gl_worktree and succ_acp:
                from . import worktree_lineage
                with lineage_errors():
                    role = worktree_lineage.session_role(
                        gl_worktree, succ_acp, worktree_dir=gl_dir,
                    )
                    digest = worktree_lineage.history_digest(
                        gl_worktree, succ_acp, worktree_dir=gl_dir,
                    )
                    header = worktree_lineage.build_succession_seed_header(
                        role, digest, predecessor=pred_acp,
                    )
                    if header:
                        seed_prompt = header + seed_prompt
            if retained is None:
                with contextlib.suppress(Exception):
                    await self.submit_prompt(successor.session_id, seed_prompt)
            else:
                retained = handoff_state(self._db, session_id, stage="seeding")
                await self.submit_prompt(successor.session_id, seed_prompt)
                retained = handoff_state(self._db, session_id, stage="seeded")
        elif retained is not None and retained["stage"] == "seeding":
            raise AcquisitionRefused("handoff_pending", "original successor seed outcome is unconfirmed")

        # 6. Retire the predecessor: STOPPED keeps it resumable and preserves its
        #    transcript + succession link (end_session would delete both).
        if retained is None:
            with contextlib.suppress(Exception):
                await self.stop_session(session_id, force=True)
        else:
            try:
                await self.stop_session(session_id, force=True)
            except StopUnconfirmedError as exc:
                raise AcquisitionRefused(
                    "handoff_pending", "original predecessor retirement is unconfirmed",
                ) from exc
            if session.status != SessionStatus.STOPPED:
                raise AcquisitionRefused("handoff_pending", "original predecessor retirement is unconfirmed")
            handoff_state(self._db, session_id, stage="completed")

        log.info(
            "Handoff: session %s -> %s (worktree %s)",
            session_id, successor.session_id, session.caller_id,
        )
        return successor
