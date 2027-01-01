"""Upstream ACP agent interface -- presents agent-bridge as an ACP agent.

Implements the ``Agent`` interface from the ``agent-client-protocol`` SDK
so that any ACP client (chat UIs, other Copilot CLI instances) can connect
to agent-bridge over stdio. The bridge routes prompts to downstream agents
and streams session updates back to the upstream client.

Usage::

    agent-bridge agent --agent my-agent

This spawns agent-bridge in ACP agent mode on stdio. The upstream client
connects via ``copilot --acp --stdio`` or equivalent.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, Literal, cast

from typing_extensions import TypedDict

from acp import (
    PROTOCOL_VERSION,
    Agent,
    RequestError,
)
from acp.agent.connection import AgentSideConnection
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    AllowedOutcome,
    AudioContentBlock,
    ClientCapabilities,
    CloseSessionResponse,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    Implementation,
    InitializeResponse,
    ListSessionsResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PermissionOption,
    PromptResponse,
    RequestPermissionResponse,
    ResourceContentBlock,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionInfo,
    SessionListCapabilities,
    SessionResumeCapabilities,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
)

from . import __version__
from .agent_registry import AgentResolver
from .events import SseEvent
from .session_status import SessionStatus
from .session_manager import Session, SessionManager
from .session_monitoring import session_host_reaping_tripped
from .session_host.host_record import is_unreapable
from .transport import SpawnTarget
from .privileged_plugins import PrivilegedContext

log = logging.getLogger("agent-bridge")

_StopReason = Literal["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"]
_ContentBlock = (
    TextContentBlock | ImageContentBlock | AudioContentBlock
    | ResourceContentBlock | EmbeddedResourceContentBlock
)
_PermissionCallback = Callable[
    [str, list[PermissionOption], ToolCallUpdate], Awaitable[RequestPermissionResponse],
]


class _SessionContext(TypedDict, total=False):
    caller_id: str | None
    caller_session_id: str | None
    caller_owner_ref: str | None
    copilot_args: list[str]
    env_overrides: dict[str, str]
    mcp_servers: list[dict[str, Any]] | None
    model: str | None
    effort: str | None


# Valid ACP stop reasons
_VALID_STOP_REASONS = frozenset({
    "end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled",
})
_SESSION_ROLE_META_KEY = "agent-bridge"
_DISPATCH_SINGLETON_PROVIDER = "agent-dispatch"
_SINGLETON_GUEST_JOIN_STATUSES = frozenset({
    SessionStatus.STARTING,
    SessionStatus.RUNNING,
    SessionStatus.IDLE,
})
_singleton_slot_locks: dict[str, asyncio.Lock] = {}
_singleton_slot_locks_guard = asyncio.Lock()


def _normalize_stop_reason(reason: str | None) -> _StopReason:
    """Clamp stop reason to ACP-valid values."""
    if reason and reason in _VALID_STOP_REASONS:
        return cast(_StopReason, reason)
    return "end_turn"


def _canonical_session_id(session_id: str, session: Any) -> str:
    """The bridge id of ``session``, which a caller may have named by its native ACP id."""
    raw = getattr(session, "session_id", None)
    return raw if isinstance(raw, str) and raw else session_id


def _extract_text(prompt: Sequence[_ContentBlock]) -> str:
    """Concatenate text content blocks from an ACP prompt."""
    parts = []
    for block in prompt:
        if isinstance(block, TextContentBlock):
            parts.append(block.text)
    if not parts:
        raise RequestError.invalid_params({"reason": "Prompt must contain at least one text block"})
    return "".join(parts)


def _event_to_acp_update(event: SseEvent) -> Any | None:
    """Convert an EventLog event to an ACP session update object.

    Returns None for events that have no ACP equivalent (e.g.,
    session_state_changed, permission events).
    """
    data = event.data
    etype = event.event

    if etype == "agent_message":
        text = data.get("text", "")
        if text:
            return AgentMessageChunk(
                session_update="agent_message_chunk",
                content=TextContentBlock(type="text", text=text),
            )

    elif etype == "agent_thought":
        text = data.get("text", "")
        if text:
            return AgentThoughtChunk(
                session_update="agent_thought_chunk",
                content=TextContentBlock(type="text", text=text),
            )

    elif etype == "tool_call_start":
        return ToolCallStart(
            session_update="tool_call",
            tool_call_id=data.get("tool_call_id", ""),
            title=data.get("title", ""),
            kind=data.get("kind"),
        )

    elif etype == "tool_call_update":
        return ToolCallProgress(
            session_update="tool_call_update",
            tool_call_id=data.get("tool_call_id", ""),
            status=data.get("status"),
        )

    elif etype == "usage_update":
        # Forward context window usage as ACP UsageUpdate
        ctx_size = data.get("context_size") or 0
        ctx_used = data.get("context_used") or 0
        return UsageUpdate(
            session_update="usage_update",
            size=ctx_size,
            used=ctx_used,
        )

    return None


@asynccontextmanager
async def _hold_singleton_slot_lock(slot_key: str) -> AsyncIterator[None]:
    """Acquire a per-slot lock and prune it once it goes fully idle."""
    async with _singleton_slot_locks_guard:
        lock = _singleton_slot_locks.get(slot_key)
        if lock is None:
            lock = asyncio.Lock()
            _singleton_slot_locks[slot_key] = lock
    await lock.acquire()
    try:
        yield
    finally:
        lock.release()
        async with _singleton_slot_locks_guard:
            waiters = getattr(lock, "_waiters", None)
            if (
                _singleton_slot_locks.get(slot_key) is lock
                and not lock.locked()
                and not waiters
            ):
                _singleton_slot_locks.pop(slot_key, None)


class BridgeAgent(Agent):
    """ACP Agent that routes to downstream agents via SessionManager.

    Each BridgeAgent instance targets a single agent name (set via
    ``--agent``). When the upstream client creates a session, BridgeAgent
    resolves the agent to a SpawnTarget and starts a bridge session.
    Prompts are forwarded downstream; streaming events are forwarded
    upstream as ACP session_update notifications.
    """

    def __init__(
        self,
        session_manager: SessionManager,
        *,
        resolver: AgentResolver | None = None,
        default_agent: str | None = None,
        adopt_session_id: str | None = None,
    ) -> None:
        self._sm = session_manager
        self._resolver = resolver
        self._default_agent = default_agent
        # When set, this connection "adopts" an already-running bridge session
        # instead of spawning a fresh one: session/new returns the existing id
        # (resuming it if stopped). Adopted sessions are NOT stopped on cleanup
        # -- they belong to whoever started them (e.g. an inter-agent `send`).
        self._adopt_session_id = adopt_session_id
        self._conn: AgentSideConnection | None = None
        self._owned_sessions: set[str] = set()
        self._adopted_sessions: set[str] = set()
        # Sessions this connection observes, counted as live subscribers so the
        # idle reaper never frees a session an ACP client is still connected to.
        self._subscribed_sessions: set[str] = set()
        # Each id a caller named a subscribed session by -> its canonical bridge id.
        self._subscribed_aliases: dict[str, str] = {}
        # Per session, the cancels this connection sent: a prompt whose
        # admission one of them refused reports ``cancelled``.
        self._cancels: dict[str, int] = {}

    def on_connect(self, conn: Any) -> None:
        """Called by the SDK when the upstream connection is established."""
        self._conn = conn

    # -- ACP Protocol Methods ------------------------------------------------

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        log.info(
            "Upstream ACP initialize (protocol=%d, client=%s)",
            protocol_version,
            client_info.name if client_info else "unknown",
        )
        from .privileged_plugins import capabilities

        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            **capabilities(),
            agent_info=Implementation(name="agent-bridge", version=__version__),
            agent_capabilities=AgentCapabilities(
                load_session=True,
                session_capabilities=SessionCapabilities(
                    list=SessionListCapabilities(),
                    close=SessionCloseCapabilities(),
                    resume=SessionResumeCapabilities(),
                ),
            ),
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **kwargs: Any,
    ) -> NewSessionResponse:
        from .privileged_plugins import apply_context, read_context

        context = read_context(kwargs, self._default_agent)
        # Adopt mode: bind this connection to an existing bridge session
        # (e.g. /acp/session/<id>) rather than spawning a new downstream agent.
        if self._adopt_session_id:
            if context is not None:
                raise RequestError.invalid_params(
                    {"reason": "Privileged preparation cannot adopt an existing session"},
                )
            return await self._adopt_existing(
                self._adopt_session_id, role="guest",
            )

        agent_name = self._default_agent
        target = await self._resolve_target(cwd, agent_name)
        if context is not None:
            target = apply_context(target, context)
            return await self._start_owned_session(target, agent_name, context=context)
        singleton_slot = self._singleton_slot_key(target)
        if singleton_slot is not None:
            async with _hold_singleton_slot_lock(singleton_slot):
                incumbent = self._latest_singleton_occupant(target)
                if incumbent is not None:
                    return await self._adopt_existing(
                        incumbent.session_id, role="guest",
                    )
                return await self._start_owned_session(target, agent_name)
        return await self._start_owned_session(target, agent_name)

    async def prompt(
        self,
        session_id: str | list[_ContentBlock],
        prompt: list[_ContentBlock] | str,
        message_id: str | None = None,
        **kwargs: Any,
    ) -> PromptResponse:
        # Preserve direct callers using Bridge's previous positional argument order.
        if isinstance(session_id, list) and isinstance(prompt, str):
            session_id, prompt = prompt, session_id
        if not isinstance(session_id, str) or isinstance(prompt, str):
            raise RequestError.invalid_params({"reason": "Prompt requires a session ID and content blocks"})
        text = _extract_text(prompt)
        session = self._sm.get_session(session_id)
        if not session:
            raise RequestError.invalid_params({"reason": f"Session '{session_id}' not found"})

        # Capture cursor BEFORE submitting so we don't miss early events
        cursor = session.event_log.latest_id if session.event_log else 0

        # Submit prompt (returns immediately, runs in background)
        from .turn_admission import TeardownRacedError

        cancels = self._cancels.get(session_id, 0)
        try:
            await self._sm.submit_prompt(session_id, text)
        except TeardownRacedError:
            if self._cancels.get(session_id, 0) == cancels:
                raise
            # This connection cancelled the turn while it was being admitted
            # (an implicit resume, say): ACP answers that prompt ``cancelled``.
            return PromptResponse(stop_reason="cancelled")

        # Stream events until turn completes
        stop_reason = await self._forward_events(session, session_id, cursor)

        return PromptResponse(stop_reason=_normalize_stop_reason(stop_reason))

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        session = self._sm.get_session(session_id)
        if session:
            from .turn_admission import drop_unsent_turn, teardown_fence

            # Fenced for every session, so an admission still awaiting (an
            # implicit resume with no client yet) is refused; only the cancel
            # RPC needs a client. Fenced until written, so a turn admitted
            # meanwhile is not cancelled.
            self._cancels[session_id] = self._cancels.get(session_id, 0) + 1
            with teardown_fence(session):
                drop_unsent_turn(session)
                if (client := session.client) is not None:
                    await client.cancel_prompt(force=True)

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        additional_directories: list[str] | None = None,
        **kwargs: Any,
    ) -> ListSessionsResponse:
        # Include both owned (created here) and adopted (pre-existing) sessions
        visible = self._owned_sessions | self._adopted_sessions
        sessions = [
            s for s in self._sm.list_sessions()
            if s.session_id in visible
        ]
        return ListSessionsResponse(
            sessions=[
                SessionInfo(
                    session_id=s.session_id,
                    cwd=s.target.cwd or "",
                    title=s.name,
                )
                for s in sessions
            ],
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[Any] | None = None,
        additional_directories: list[str] | None = None,
        **kwargs: Any,
    ) -> LoadSessionResponse | None:
        from .privileged_plugins import preference_options, read_context, receipt, require_bound_session

        context = read_context(kwargs, self._default_agent)
        session = self._sm.get_session(session_id)
        if not session:
            raise RequestError.invalid_params({"reason": f"Session '{session_id}' not found"})
        canonical_id = _canonical_session_id(session_id, session)  # before a resume rotates ids
        if context is not None:
            require_bound_session(session, context)
            if session.status != SessionStatus.STOPPED:
                receipt(session, context)
        if session.status == SessionStatus.STOPPED:
            permission_cb = self._make_permission_callback()
            # An upstream load must land a working session: opt into the
            # end+create last resort so a stale/unloadable (e.g. elevated
            # sub-daemon idle-exited) ACP session cold-recreates a fresh ACP
            # session under the same bridge id instead of 500ing -- mirrors
            # submit_prompt's auto-resume (dotfiles#1610).
            await self._sm.resume_session(
                session_id, permission_callback=permission_cb,
                allow_recreate=context is None,
            )
        self._track_session(session_id, canonical_id=canonical_id)
        if context is not None:
            return LoadSessionResponse(
                field_meta=receipt(session, context),
                config_options=preference_options(session, context),
            )
        return LoadSessionResponse()

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **kwargs: Any,
    ) -> ResumeSessionResponse:
        from .privileged_plugins import META_KEY

        if META_KEY in kwargs:
            raise RequestError.invalid_params({"reason": "Privileged context requires session/load"})
        session = self._sm.get_session(session_id)
        if not session:
            raise RequestError.invalid_params({"reason": f"Session '{session_id}' not found"})
        canonical_id = _canonical_session_id(session_id, session)
        if session.status == SessionStatus.STOPPED:
            permission_cb = self._make_permission_callback()
            # See load_session: cold-recreate rather than 500 a resumable
            # session (dotfiles#1610).
            await self._sm.resume_session(
                session_id, permission_callback=permission_cb,
                allow_recreate=True,
            )
        self._track_session(session_id, canonical_id=canonical_id)
        return ResumeSessionResponse()

    async def close_session(self, session_id: str, **kwargs: Any) -> CloseSessionResponse | None:
        # A native ACP id may have rotated since it was subscribed: end by the
        # canonical id. A refused end keeps this connection's state for a retry.
        target_id = self._subscribed_aliases.get(session_id, session_id)
        await self._sm.end_session(target_id)
        for sid in (session_id, target_id):
            self._owned_sessions.discard(sid)
            self._adopted_sessions.discard(sid)
        self._unsubscribe_session(session_id)
        return CloseSessionResponse()

    # -- Unsupported methods -------------------------------------------------

    async def fork_session(
        self, session_id: str, cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None, **kwargs: Any,
    ) -> Any:
        raise RequestError.method_not_found("session/fork")

    async def set_config_option(self, config_id: str, session_id: str, value: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("session/setConfigOption")

    async def set_session_mode(self, session_id: str, mode_id: str, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("session/setMode")

    async def set_session_model(self, model_id: str, session_id: str, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("session/setModel")

    async def authenticate(self, method_id: str, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("authenticate")

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        pass

    # -- Internal helpers ----------------------------------------------------

    def _track_session(self, session_id: str, *, canonical_id: str | None = None) -> None:
        """Record a session this connection observes.

        In adopt mode the session is pre-existing and must never be stopped on
        cleanup, so it is tracked as *adopted*; otherwise it is *owned* and
        torn down when the connection closes.
        """
        if self._adopt_session_id or session_id in self._adopted_sessions:
            self._adopted_sessions.add(session_id)
        else:
            self._owned_sessions.add(session_id)
        self._subscribe_session(session_id, canonical_id=canonical_id)

    def _subscribe_session(self, session_id: str, *, canonical_id: str | None = None) -> None:
        """Count this connection once as a live subscriber of the session.

        The subscription is held on the canonical bridge id, so a native ACP id
        that a cold recreation rotates can never leak it.
        """
        cid = canonical_id or _canonical_session_id(session_id, self._sm.get_session(session_id))
        self._subscribed_aliases[session_id] = cid
        add = getattr(self._sm, "add_subscriber", None)
        if cid not in self._subscribed_sessions and callable(add):
            add(cid)
            self._subscribed_sessions.add(cid)

    def _unsubscribe_session(self, session_id: str) -> None:
        """Drop this connection's subscription named by ``session_id``, if any."""
        cid = self._subscribed_aliases.pop(session_id, session_id)
        for alias in [a for a, c in self._subscribed_aliases.items() if c == cid]:
            del self._subscribed_aliases[alias]
        if cid not in self._subscribed_sessions:
            return
        self._subscribed_sessions.discard(cid)
        remove = getattr(self._sm, "remove_subscriber", None)
        if callable(remove):
            remove(cid)

    def _session_response(self, session_id: str, *, role: str) -> NewSessionResponse:
        """Build a session/new response with the bridge's owner/guest hint."""
        return NewSessionResponse(
            session_id=session_id,
            field_meta={_SESSION_ROLE_META_KEY: {"role": role}},
        )

    async def _start_owned_session(
        self, target: SpawnTarget, agent_name: str | None, *, context: PrivilegedContext | None = None,
    ) -> NewSessionResponse:
        """Start a fresh owned bridge session for this connection."""
        permission_cb = self._make_permission_callback()
        context_options: _SessionContext = {}
        if context is not None:
            context_options = {
                "caller_id": context.caller_id,
                "caller_session_id": context.caller_session_id,
                "caller_owner_ref": context.caller_owner_ref,
                "copilot_args": context.copilot_args,
                "env_overrides": context.env,
                "mcp_servers": context.mcp_servers,
                "model": context.model,
                "effort": context.effort,
            }

        from .placement_admission import PlacementAdmissionError

        try:
            session = await self._sm.start_session(
                target,
                agent_name=agent_name,
                permission_callback=permission_cb,
                placement_guarded=target.type == "local",
                **context_options,
            )
        except PlacementAdmissionError as exc:
            raise RequestError.invalid_params(exc.detail()) from exc

        if session.status == SessionStatus.FAILED:
            raise RequestError.internal_error(
                {"reason": f"Failed to start session for agent '{agent_name}'"},
            )

        self._owned_sessions.add(session.session_id)
        self._subscribe_session(session.session_id, canonical_id=session.session_id)
        log.info(
            "Upstream new_session -> bridge session %s (agent=%s)",
            session.session_id, agent_name,
        )
        response = self._session_response(session.session_id, role="owner")
        if context is not None:
            from .privileged_plugins import preference_options, receipt

            return NewSessionResponse(
                session_id=response.session_id,
                field_meta={**(response.field_meta or {}), **receipt(session, context)},
                config_options=preference_options(session, context),
            )
        return response

    def _singleton_slot_key(self, target: SpawnTarget) -> str | None:
        """Return the singleton-slot coordination key for guest-join targets."""
        venue = target.venue if isinstance(target.venue, dict) else None
        if (
            not target.worktree_id
            or not venue
            or venue.get("provider") != _DISPATCH_SINGLETON_PROVIDER
        ):
            return None
        # Phase 2.5b scopes the automatic guest-join path to dispatch-backed
        # worktree targets first. Codespace/container singleton auto-join
        # remains the explicit follow-on once this path is proven.
        return f"dispatch:{target.worktree_id}"

    def _latest_singleton_occupant(self, target: SpawnTarget) -> Session | None:
        """Return the newest live/starting session occupying ``target``."""
        for session in self._sm.list_sessions():
            if getattr(session.target, "worktree_id", None) != target.worktree_id:
                continue
            if session.status in _SINGLETON_GUEST_JOIN_STATUSES:
                return session
        return None

    async def _adopt_existing(
        self, session_id: str, *, role: str = "guest",
    ) -> NewSessionResponse:
        """Bind to an existing bridge session, resuming it if stopped."""
        session = self._sm.get_session(session_id)
        if not session:
            raise RequestError.invalid_params(
                {"reason": f"Session '{session_id}' not found"},
            )
        canonical_id = _canonical_session_id(session_id, session)
        if session.status == SessionStatus.STOPPED:
            # See load_session: cold-recreate rather than 500 a resumable
            # session on adopt (dotfiles#1610).
            await self._sm.resume_session(
                session_id, permission_callback=self._make_permission_callback(),
                allow_recreate=True,
            )
        self._adopted_sessions.add(session_id)
        self._subscribe_session(session_id, canonical_id=canonical_id)
        log.info(
            "Upstream new_session -> adopted existing bridge session %s",
            session_id,
        )
        return self._session_response(session_id, role=role)

    async def _resolve_target(self, cwd: str, agent_name: str | None) -> SpawnTarget:
        """Resolve agent name to a spawn target."""
        if agent_name and self._resolver:
            return await self._resolver.resolve_async(agent_name)
        # Fallback: local agent with upstream cwd
        return SpawnTarget(type="local", cwd=cwd, explicit_cwd=bool(cwd))

    def _make_permission_callback(self) -> _PermissionCallback:
        """Create a permission callback that forwards to upstream client."""
        conn = self._conn

        async def _forward_permission(
            session_id: str,
            options: list[PermissionOption],
            tool_call: ToolCallUpdate,
        ) -> RequestPermissionResponse:
            if not conn:
                # No upstream connection -- auto-approve
                return RequestPermissionResponse(
                    outcome=AllowedOutcome(
                        outcome="selected", option_id="allow_always",
                    ),
                )
            return await conn.request_permission(
                options=options,
                session_id=session_id,
                tool_call=tool_call,
            )

        return _forward_permission

    async def _forward_events(
        self,
        session: Session,
        session_id: str,
        cursor: int,
    ) -> str | None:
        """Forward EventLog events upstream until turn completes.

        Returns the stop_reason from the turn_complete event.
        """
        if not session.event_log:
            return None

        conn = self._conn
        prompt_task = session._prompt_task

        while True:
            # Wait for events with short timeout so we can check task status
            events = await session.event_log.wait_for_events(cursor, timeout=2.0)

            for event in events:
                cursor = event.id

                # Forward as ACP session update
                acp_update = _event_to_acp_update(event)
                if acp_update and conn:
                    await conn.session_update(session_id, acp_update)

                # Terminal events (ignore synthetic out-of-turn completions)
                if event.event == "turn_complete" and not event.data.get("untracked"):
                    return event.data.get("stop_reason")
                if event.event == "error":
                    return "end_turn"

            # Check if prompt task finished without a terminal event
            if prompt_task and prompt_task.done():
                # Drain any remaining events
                remaining = session.event_log.get_events(cursor)
                for event in remaining:
                    cursor = event.id
                    acp_update = _event_to_acp_update(event)
                    if acp_update and conn:
                        await conn.session_update(session_id, acp_update)
                    if event.event == "turn_complete":
                        return event.data.get("stop_reason")
                # Task done but no turn_complete -- something went wrong
                return "end_turn"

    def _should_reap_host_on_cleanup(self, session_id: str, session: Any) -> bool:
        """Whether a cleanup stop should also free the session's local Session Host.

        Nothing reattaches a disconnected caller's stopped session, so a local
        Host left behind would hold its process tree forever; the session stays
        resumable from its persisted conversation. A remote Host keeps the plain
        stop, and so does a protected 0-turn session that resumes by reattaching,
        a session whose Host was adopted with a turn this bridge did not start,
        and a ``core_v2`` session that is unattached or reattached after a restart
        (its background sub-agents from before the restart are unknown). The
        Session Host reaping KillSwitch restores the plain stop for every session.
        """
        if session_host_reaping_tripped():
            return False
        if getattr(session, "turn_count", 0) <= 0:
            is_protected = getattr(self._sm, "_is_protected_zero_turn", None)
            if callable(is_protected) and is_protected(session) is True:
                return False
        client = getattr(session, "client", None)
        if getattr(client, "adopted_hosted_turn", False) is True:
            return False
        canonical_id = _canonical_session_id(session_id, session)
        venue_id = getattr(session, "venue_id", None)
        if isinstance(venue_id, str):
            if not venue_id.startswith("local") or client is None:
                return False
            adopted = getattr(self._sm, "_adopted_hosts", None)
            if isinstance(adopted, set) and canonical_id in adopted:
                return False
            get_actor = getattr(getattr(self._sm, "_engine", None), "get_actor", None)
            actor = get_actor(canonical_id) if callable(get_actor) else None
            return actor is not None and getattr(actor, "reattached_host", False) is not True
        host_index = getattr(self._sm, "_host_index", None)
        rec = host_index.get(canonical_id) if host_index is not None else None
        if rec is None or is_unreapable(rec):
            return False  # no launch, or one that may still run unknown work
        return getattr(rec, "boundary", "local") == "local"

    async def cleanup(self, *, preserve_hosts: bool | Callable[[], bool] = False) -> None:
        """Stop all owned sessions on disconnect, reaping their local Session Hosts.

        A daemon stop or drain (``preserve_hosts``, re-read before each stop, or
        a draining manager) instead detaches like the shutdown path: Hosts and
        turns survive for the successor frontend to reattach.
        A session still hosting active background sub-agents is deliberately
        left running (SessionBusyError): the owning caller disconnecting must
        not kill a PR daemon or another agent session that work is waiting on.
        It stays adopted by the bridge and can be reattached later.
        Every subscription this connection held is released at the end.
        """
        from .session_manager import SessionBusyError

        try:
            seen: set[str] = set()
            for owned_id in list(self._owned_sessions):
                # A native ACP id may have rotated since: stop by the bridge id.
                sid = self._subscribed_aliases.get(owned_id, owned_id)
                if sid in seen:
                    continue
                seen.add(sid)
                session = self._sm.get_session(sid)
                if not session or session.status not in (
                    SessionStatus.RUNNING, SessionStatus.IDLE, SessionStatus.STARTING,
                ):
                    continue
                preserve = bool(
                    preserve_hosts() if callable(preserve_hosts) else preserve_hosts
                ) or bool(getattr(self._sm, "is_draining", False))
                cancel_turn = bool(getattr(self._sm, "cancel_turns_on_redeploy", False))
                try:
                    if preserve:
                        await self._sm.stop_session(
                            sid, cancel_turn=cancel_turn, allow_background_recovery=True,
                            reap_host=False,
                        )
                    else:
                        await self._sm.stop_session(
                            sid, reap_host=self._should_reap_host_on_cleanup(sid, session),
                        )
                    log.info("Stopped owned session %s on cleanup", sid)
                except SessionBusyError:
                    log.info(
                        "Owned session %s has active background tasks -- left "
                        "running on cleanup", sid,
                    )
                except Exception:
                    log.warning("Failed to stop session %s on cleanup", sid, exc_info=True)
        finally:
            self._owned_sessions.clear()
            for sid in list(self._subscribed_sessions):
                self._unsubscribe_session(sid)
