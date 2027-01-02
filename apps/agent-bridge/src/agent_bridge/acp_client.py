"""ACP client -- wraps a Copilot CLI subprocess running in ACP mode.

Uses the ``agent-client-protocol`` SDK for protocol framing. Implements
the ``Client`` interface to receive streaming session updates (response
chunks, thoughts, tool calls, permissions) and routes them to the
session's EventLog for SSE consumers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import signal
import sys
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from acp import PROTOCOL_VERSION
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AcceptElicitationResponse,
    AgentMessageChunk, AgentPlanUpdate, AgentThoughtChunk, AllowedOutcome,
    CancelElicitationResponse, ConfigOptionUpdate, DeclineElicitationResponse,
    DeniedOutcome, EnvVariable, HttpHeader, HttpMcpServer,
    Implementation,
    McpServerStdio,
    PermissionOption,
    RequestPermissionResponse,
    SessionInfoUpdate,
    SseMcpServer,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
    UserMessageChunk,
)

from . import __version__
from .acp_callbacks import _BridgeClientImpl
from .acp_current_requests import CurrentRequests
from .acp_subagents import (
    SubagentAttribution,
    client_capabilities,
    subagent_event_meta,
)
from .session_activity import SessionActivityTracker
from .procgroup import safe_killpg, terminate_windows_tree
from .remote_acp_client import RemoteAcpClientMixin
from .acp_preferences import (
    AcpPreferencesMixin, _ACP_MODEL_CONFIG_ID, _ACP_EFFORT_CONFIG_ID,
    _ACP_MODEL_ENV, _ACP_EFFORT_ENV, _ACP_PROPAGATE_OFF_ENV, _first_env,
)
from .acp_continuation import IdleAcpTransport, idle_operation
from .acp_host_streams import AcpHostStreamsMixin
from .acp_prompts import AcpPromptMixin
from .acp_turn_continuity import (
    AcpTurnContinuityMixin, OutOfTurnTracker, UntrackedTurnRecord,
    apply_initial_request_id, install_unmatched_response_observer,
)
from .privileged_plugins import lifecycle_rpc
from .runtime_custody import RuntimeCustodyError

if TYPE_CHECKING:
    from .events import EventLog
    from .local_launch_owner import LocalLaunchOwner
    from .acquisition_host_transport import AcquisitionHostTransport
    from .native_turn_transport import NativeTurnTransport
    from .retained_session_recovery import RetainedRecovery

log = logging.getLogger("agent-bridge")

# Tool-call statuses that mean the call has finished. Mirrors
# events._TERMINAL_TOOL_STATUSES / render._TERMINAL_TOOL_STATUS, duplicated here
# so the ACP client has no dependency on the event-log or display layers.
_TERMINAL_TOOL_STATUSES = frozenset(
    {
        "completed", "complete", "success", "succeeded",
        "failed", "error", "cancelled", "canceled",
    }
)

# ACP MCP server transports agent-bridge can mount per session.
_McpServer = HttpMcpServer | SseMcpServer | McpServerStdio


def build_mcp_servers(
    specs: list[dict[str, Any]] | None,
) -> list[_McpServer]:
    """Convert caller-supplied MCP server dicts into ACP schema objects for
    ``session/new`` / ``session/load``.

    Each spec's ``type`` selects the transport and defaults to ``stdio``:
      - ``stdio``: ``{name, command, args?, env?}`` (``env`` a name->value map)
      - ``http`` / ``sse``: ``{name, url, headers?}`` (``headers`` a name->value map)

    ``None`` (or an empty list) yields ``[]`` -- the historic behavior of an
    empty per-session toolset -- so existing callers are unaffected.
    """
    servers: list[_McpServer] = []
    for spec in specs or []:
        kind = str(spec.get("type") or "stdio").lower()
        name = spec.get("name")
        if not name:
            raise ValueError(f"MCP server spec missing 'name': {spec!r}")
        if kind == "stdio":
            command = spec.get("command")
            if not command:
                raise ValueError(f"stdio MCP server {name!r} missing 'command'")
            env = [
                EnvVariable(name=str(k), value=str(v))
                for k, v in (spec.get("env") or {}).items()
            ]
            servers.append(
                McpServerStdio(
                    name=name,
                    command=command,
                    args=[str(a) for a in (spec.get("args") or [])],
                    env=env,
                )
            )
        elif kind in ("http", "sse"):
            url = spec.get("url")
            if not url:
                raise ValueError(f"{kind} MCP server {name!r} missing 'url'")
            headers = [
                HttpHeader(name=str(k), value=str(v))
                for k, v in (spec.get("headers") or {}).items()
            ]
            servers.append(
                HttpMcpServer(type="http", name=name, url=url, headers=headers)
                if kind == "http"
                else SseMcpServer(type="sse", name=name, url=url, headers=headers)
            )
        else:
            raise ValueError(
                f"unknown MCP server type {kind!r} for {name!r} "
                "(expected stdio, http, or sse)"
            )
    return servers


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None: 
    """Terminate a spawned agent process **and its child tree**.

    ``proc.terminate()`` only signals the direct child. On Windows that child
    is the ``cmd.exe`` batch wrapper, which orphans the ``pwsh -> copilot`` (or
    ``python -> ssh``) tree beneath it -- leaving processes that hold the
    worktree directory open after a session ends. Kill the whole tree.
    """
    pid = proc.pid
    if sys.platform == "win32":
        await terminate_windows_tree(proc)
    else:
        # POSIX: agent spawns use start_new_session, so the child leads its
        # own process group -- signal the whole group, then escalate. Guard
        # against ever signaling the bridge's own group (see procgroup /
        # #1001): if the child unexpectedly shares our group, fall back to
        # the direct child only.
        if not safe_killpg(pid, signal.SIGTERM):
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
    with contextlib.suppress(TimeoutError, asyncio.TimeoutError, ProcessLookupError):
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        return
    # Last resort if still alive.
    with contextlib.suppress(ProcessLookupError):
        if sys.platform != "win32":
            safe_killpg(pid, signal.SIGKILL)
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=3.0)


class ToolCallRecord:
    """Tracks a single tool call during a turn."""

    __slots__ = ("content", "kind", "raw_input", "status", "title", "tool_call_id")

    def __init__(
        self, tool_call_id: str, title: str, kind: str, status: str, *, raw_input: Any = None,
    ) -> None:
        self.tool_call_id = tool_call_id
        self.title = title
        self.kind = kind
        self.status = status
        self.raw_input = raw_input
        self.content: list[str] = []

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "title": self.title,
            "kind": self.kind,
            "status": self.status,
            "content": self.content,
        }


# --- Model / effort propagation over ACP (dotfiles#790) --------------------
#
# Copilot IGNORES the ``--model`` / ``--reasoning-effort`` / ``--context`` CLI
# flags when it runs as an ACP server (``--acp``): a dispatched agent falls back
# to the account-default model (e.g. ``gpt-5.6-sol``) regardless of the launch
# flags. The session's model is instead chosen by the ACP *client* via
# ``session/set_config_option`` against the ``model`` / ``reasoning_effort``
# *select* options copilot advertises in the ``session/new`` (and
# ``session/load``) response. This is agent-bridge's single, standard mechanism
# for setting a dispatched agent's model -- applied uniformly on every session
# create and resume, for CodeSpace, elevated-local, and container dispatch alike.

# ACP select-option ids copilot advertises.

# Env overrides (bridge-native names first, agent-codespaces aliases for
# back-compat with the retired ``acp-model-flags`` seam).




def _host_copilot_model_settings() -> dict[str, str]:
    """Read ``model`` / ``effortLevel`` from the host ``~/.copilot/settings.json``.

    The daemon runs on the operator's host, so this is the caller's own default
    model. Degrade-safe: returns ``{}`` on any error (missing file / bad JSON).
    """
    try:
        override = os.environ.get("COPILOT_HOME", "").strip()
        path = os.path.join(override if override and os.path.isabs(override) else os.path.join(os.path.expanduser("~"), ".copilot"), "settings.json")
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return {}
    out: dict[str, str] = {}
    if isinstance(data, dict):
        model = data.get("model")
        effort = data.get("effortLevel")
        if isinstance(model, str) and model.strip():
            out[_ACP_MODEL_CONFIG_ID] = model.strip()
        if isinstance(effort, str) and effort.strip():
            out[_ACP_EFFORT_CONFIG_ID] = effort.strip()
    return out


def resolve_acp_model_config(*, repo_root: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """Resolve model/effort for a dispatched ACP session.

    Precedence: env override -> in-repo/machine-local ``acp_defaults`` /
    ``acp-defaults.json`` -> host ``~/.copilot/settings.json``. Opt out with
    ``AGENT_BRIDGE_MODEL_PROPAGATE=0``.
    """
    from .acp_defaults import config_acp_model_defaults

    off = _first_env(_ACP_PROPAGATE_OFF_ENV)
    if off is not None and off.lower() in ("0", "false", "no", "off"):
        return {}
    cfg = _host_copilot_model_settings()
    cfg.update(config_acp_model_defaults(repo_root=repo_root))
    if model := _first_env(_ACP_MODEL_ENV):
        cfg[_ACP_MODEL_CONFIG_ID] = model
    if effort := _first_env(_ACP_EFFORT_ENV):
        cfg[_ACP_EFFORT_CONFIG_ID] = effort
    return cfg


class AcpClient(RemoteAcpClientMixin, AcpHostStreamsMixin, AcpPreferencesMixin, AcpPromptMixin, AcpTurnContinuityMixin):  # type: ignore[misc]
    """Wraps a single Copilot CLI subprocess running in ACP mode."""

    def _resolve_caller_preferences(self) -> dict[str, str]:
        if self._remote_transport is not None:
            return {}
        if self._pre_resolved_caller_preferences is not None:
            return dict(self._pre_resolved_caller_preferences)
        return resolve_acp_model_config(repo_root=self._repo_root) if self._repo_root is not None else resolve_acp_model_config()

    MAX_STDERR_LINES = 50
    # Cap the number of child-stderr lines persisted as ``acp_child_log`` events
    # per client -- enough to capture the startup/resume window (where an ACP
    # launch hang prints its "Resuming…"/extension-reload output) without letting
    # a chatty child grow the event log unbounded. #1468.
    MAX_CHILD_LOG_EVENTS = 200

    def __init__(
        self,
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_permission: (
            Callable[
                [str, list[Any], Any],
                Any,  # Awaitable[RequestPermissionResponse]
            ]
            | None
        ) = None,
        model_override: str | None = None, effort_override: str | None = None,
        resume_preferences: dict[str, str] | None = None,
        preference_source: str = "caller-settings", context_override: str | None = None,
        target_preferences: dict[str, Any] | None = None,
        launch_preferences: dict[str, str] | None = None,
        confirmed_preferences: dict[str, str] | None = None,
        provider_intent: bool = False, local_target_settings: bool = False,
        repo_root: str | os.PathLike[str] | None = None,
        caller_preferences: dict[str, str] | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_permission = on_permission
        # Per-session model / reasoning-effort override (highest precedence).
        self.model_override = model_override
        self.effort_override = effort_override
        self.resume_preferences: dict[str, str] = dict(resume_preferences or {})
        self._repo_root = repo_root
        self._pre_resolved_caller_preferences = dict(caller_preferences) if caller_preferences is not None else None
        self._initialize_preferences(
            preference_source, context_override, target_preferences,
            launch_preferences, confirmed_preferences, provider_intent,
        )
        self._local_target_settings = local_target_settings

        self._process: asyncio.subprocess.Process | None = None
        self._connection: ClientSideConnection | None = None  # type: ignore[assignment]
        self._acp_session_id: str | None = None
        self._native_turn_transport: NativeTurnTransport | AcquisitionHostTransport | None = None
        self._acquisition_launch: LocalLaunchOwner | None = None

        # Auto-approve all permission requests (agent-bridge default).
        # Ignored when on_permission is set.
        self.auto_approve = True

        # Streaming output buffers for the current turn
        self._response_chunks: list[str] = []
        self._thought_chunks: list[str] = []
        self._tool_calls: dict[str, ToolCallRecord] = {}
        self._prompt_complete = False

        # In-process async activity tracking (background sub-agents, attached
        # background shells, and native scheduled prompts). See session_activity.
        self._activity = SessionActivityTracker(self._emit)
        # Sub-agent attribution from Copilot's raw session-event feed.
        self._subagent_attr = SubagentAttribution(
            self._emit, lambda: not (self._loading_session and self._suppress_replay),
            lambda: self._acp_session_id,
            on_root_idle=self._on_root_native_idle,
            on_subagent_tool=self._on_subagent_tool_attributed,
        )
        self._prompt_error: str | None = None
        self._stop_reason: str | None = None
        self._pending_permission_future: asyncio.Future[RequestPermissionResponse] | None = None
        self._pending_permission_id: str | None = None
        self._pending_permission_options: set[str] = set()
        self.current_requests = CurrentRequests()

        # Parked ``ask_user`` elicitations, keyed by tool_call_id. Each future
        # resolves to a CreateElicitationResponse once a human answers (via
        # :meth:`resolve_elicitation`), the agent withdraws it, or the session
        # shuts down. Empty except while a question is outstanding.
        self._pending_elicitations: dict[
            str,
            asyncio.Future[
                AcceptElicitationResponse
                | DeclineElicitationResponse
                | CancelElicitationResponse
            ],
        ] = {}
        # Question metadata (message + requested form schema) parallel to
        # ``_pending_elicitations``, so the parked questions can be *surfaced*
        # (e.g. in ``status``) for a human/host to answer -- the elicitation
        # backstop (dotfiles#1275). Kept in lockstep with the futures above.
        self._pending_ask_user_meta: dict[str, dict[str, Any]] = {}

        # True only while awaiting a prompt turn result. Distinguishes a
        # real mid-turn crash from an idle/just-resumed process exit.
        self._prompt_in_flight = False
        # Out-of-turn content bracketing & untracked-run tracking (#2835).
        self._out_of_turn = OutOfTurnTracker()
        self._initial_request_id: int | None = None
        self._on_untracked_turn: Callable[[UntrackedTurnRecord], int | None] | None = None
        # True while load_session replays conversation history.
        self._loading_session = False
        # When False during a load, the replayed history is emitted as normal
        # events (resync rebuilds the log from the agent's authoritative
        # replay instead of suppressing it).
        self._suppress_replay = True

        # Completion event -- set when prompt completes or permission requested
        self._completion_event = asyncio.Event()

        # One prompt at a time
        self._prompt_lock = asyncio.Lock()

        # Stderr capture
        self._stderr_buffer: list[str] = []
        self._stderr_task: asyncio.Task[None] | None = None

        # Session-Host mode: the child lives in a Session Host that outlives
        # this frontend; ACP is relayed over a stream pair, there is no local
        # process to own, and teardown DETACHES (never reaps the child) --
        # goal 1's intentional-only reaping. See session_host/.
        self._host_mode = False
        self._host_child_pid: int | None = None
        self._host_child_exit_code: int | None = None
        self._host_closer: Any = None  # async () -> None, called on shutdown
        # In host mode, tracks whether the relayed transport to the Session Host
        # is still up. A loopback/forwarded socket drop (host + child survive)
        # flips this False via :meth:`mark_transport_lost`, which is what makes
        # ``is_running`` report the child as unreachable so the session's
        # liveness derives ``disconnected`` and the reattach driver fires (P1).
        self._host_transport_alive = True
        self._connection_loss_error: str | None = None  # type: ignore[assignment]
        # Set when the transport is marked lost, so an in-flight ``send_prompt``
        # can be woken instead of hanging forever awaiting a reply from a dead
        # reader -- the wedged-``running`` root cause (issue #22).
        self._transport_lost_event = asyncio.Event()
        self._idle_operations = 0
        self._idle_transport: IdleAcpTransport | None = None
        self._idle_event_log: EventLog | None = None

    @property
    def pid(self) -> int | None:
        if self._host_mode:
            return self._host_child_pid
        return self._process.pid if self._process else None

    @property
    def acp_session_id(self) -> str | None:
        return self._acp_session_id

    @property
    def host_child_exit_code(self) -> int | None:
        return self._host_child_exit_code if self._host_mode else None

    @property
    def is_running(self) -> bool:
        if self._host_mode:
            return self._connection is not None and self._host_transport_alive
        return self._process is not None and self._process.returncode is None

    def mark_transport_lost(self) -> None:
        """Record that the host-mode relayed transport dropped (P1).

        Called by the ACP stream adapter when the host->front relay ends while
        the Session Host's child is still alive -- the transport died, not the
        child. Makes ``is_running`` False so the session reads ``disconnected``
        and the frontend's ``recover_disconnected_hosts`` driver reattaches by
        cursor. Idempotent; a no-op outside host mode.
        """
        if self._host_mode:
            self._host_transport_alive = False
            self._activity.complete_waiter_history = False
            if self._connection_loss_error is None:
                self._connection_loss_error = "ACP transport lost"
            # Wake any in-flight prompt so the turn terminates instead of
            # hanging on a reply that will never arrive (issue #22).
            self._transport_lost_event.set()

    def mark_host_child_exited(self, exit_code: int) -> None:
        """Latch a terminal Session Host child exit and wake any prompt.

        Unlike a transport loss, child death cannot be repaired by reconnecting
        this client. The marker may arrive before host-mode initialization, so
        it intentionally persists across :meth:`start_streams`.
        """
        first_notice = self._host_child_exit_code is None
        self._host_child_exit_code = exit_code
        self._host_transport_alive = False
        self._connection_loss_error = (
            f"Session Host child exited (code={exit_code})"
        )
        self._transport_lost_event.set()
        if first_notice:
            self._emit("host_child_exit", {"exit_code": exit_code})

    @property
    def _background_tasks(self) -> dict[str, str]:
        return self._activity.background_tasks

    @_background_tasks.setter
    def _background_tasks(self, value: dict[str, str]) -> None:
        self._activity.background_tasks = value

    @property
    def active_background_tasks(self) -> list[str]:
        return self._activity.active_background_tasks

    @property
    def active_background_shells(self) -> list[str]:
        return self._activity.active_background_shells

    @property
    def active_schedules(self) -> list[str]:
        return self._activity.active_schedule_ids

    @property
    def has_active_background_tasks(self) -> bool:
        return self._activity.has_any_active

    # -- Lifecycle -----------------------------------------------------------

    @idle_operation
    async def start(self, process: asyncio.subprocess.Process) -> None:
        """Initialize ACP protocol on an already-spawned subprocess."""
        self._process = process

        if not process.stdin or not process.stdout:
            raise RuntimeError("Process must have piped stdin and stdout")

        # Start stderr reader (keep a reference so the task is not GC'd)
        if process.stderr:
            self._stderr_task = asyncio.create_task(self._read_stderr())

        await self._init_connection(process.stdin, process.stdout)

    async def _init_connection(
        self, input_stream: asyncio.StreamWriter, output_stream: asyncio.StreamReader,
    ) -> None:
        """Initialize the ACP connection over the supplied write/read streams."""
        self.current_requests.invalidate()
        client_impl = _BridgeClientImpl(self)
        if self._idle_transport is None:
            self._connection = ClientSideConnection(client_impl, input_stream, output_stream)
            apply_initial_request_id(self._connection, self._initial_request_id)
            self._initial_request_id = None
            install_unmatched_response_observer(
                self._connection,
                is_loading=lambda: self._loading_session,
                on_stale_response=self._on_stale_prompt_response,
            )
        else:
            self._connection = ClientSideConnection(client_impl, self._idle_transport)
        self._subagent_attr.install_route(self._connection)
        self._initialize_result = await self._subagent_attr.call_with_meta(
            self._connection.initialize,
            protocol_version=PROTOCOL_VERSION,
            client_capabilities=client_capabilities(subagent_event_meta()),
            client_info=Implementation(
                name="agent-bridge",
                version=__version__,
            ),
            retry_overrides={"client_capabilities": client_capabilities({})},
        )
        self.current_requests.bind(client_impl, self._connection, self._process)

    @idle_operation
    async def new_session(
        self,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
        timing_callback: Callable[[str, float], None] | None = None,
        acquisition_launch: LocalLaunchOwner | None = None,
    ) -> str:
        """Create a new ACP session. Returns the ACP session ID.

        ``mcp_servers`` optionally mounts a per-session MCP toolset (see
        :func:`build_mcp_servers`); ``None`` preserves the historic empty set.
        """
        if not self._connection:
            raise RuntimeError("ACP connection not initialized")
        if self._acquisition_launch is not acquisition_launch:
            raise RuntimeCustodyError("Session RPC requires its original acquisition owner")
        self.current_requests.session_changed(None)
        started = time.monotonic()
        servers = build_mcp_servers(mcp_servers)
        if timing_callback is not None:
            timing_callback("session_new_mcp_build", time.monotonic() - started)
        started = time.monotonic()
        self._subagent_attr.reset()
        method: Callable[..., Awaitable[Any]] = self._connection.new_session
        if acquisition_launch is not None:
            method = acquisition_launch.native_method(self, "new", method)
        result = await lifecycle_rpc(self,
            method,
            cwd=cwd, mcp_servers=servers,
        )
        if timing_callback is not None:
            timing_callback("session_new_rpc", time.monotonic() - started)
        self._acp_session_id = result.session_id
        self._activity.complete_waiter_history = self._remote_transport is None
        self.current_requests.session_changed(result.session_id)
        await self._adopt_remote_session()
        # Set the session's model/effort now that it exists (dotfiles#790):
        # copilot ignores the ``--model`` launch flag in ``--acp`` mode, so the
        # model is chosen here against the advertised select options.
        started = time.monotonic()
        new_before: Callable[[], None] | None = (
            partial(acquisition_launch.require_configuration, self) if acquisition_launch is not None else None
        )
        await self._apply_model_config(getattr(result, "config_options", None), before_effect=new_before)
        if timing_callback is not None:
            timing_callback("session_new_model_config", time.monotonic() - started)
        return cast(str, result.session_id)

    def adopt_session(self, acp_session_id: str) -> None:
        """Adopt an existing ACP session id without creating/loading it.

        Used on **reattach** (Session-Host mode): the surviving child still holds
        the session it created under the previous frontend; the new frontend
        re-establishes the ACP connection (via :meth:`start_streams`, which
        re-runs ``initialize``) and then adopts the same session id to resume
        driving it -- no ``new_session`` (which would fork a fresh one) and no
        respawn.

        NOTE: whether a live copilot child accepts a re-``initialize`` on an
        existing session was validated empirically against real copilot before
        Session-Host mode was shipped as the default (now the only mode,
        dotfiles#1478).
        """
        self._acp_session_id = acp_session_id
        self._activity.complete_waiter_history = False
        self.current_requests.session_changed(acp_session_id)
        self._preferences_ready = True

    @idle_operation
    async def load_session(
        self,
        cwd: str,
        session_id: str,
        suppress_replay: bool = True,
        mcp_servers: list[dict[str, Any]] | None = None,
        timing_callback: Callable[[str, float], None] | None = None,
        acquisition_launch: LocalLaunchOwner | None = None,
        recovery_operation: RetainedRecovery | None = None,
    ) -> None:
        """Reload a previously persisted ACP session (for resume).

        Per the ACP spec, the agent streams the entire conversation history
        back as session/update notifications during load. By default those
        events are suppressed (``suppress_replay=True``) because they are
        already persisted in this session's event log -- otherwise resume
        duplicates the last messages.

        Pass ``suppress_replay=False`` to let the replay flow through as
        normal events (the resync flow uses this to rebuild a truncated log
        from the agent's authoritative history).

        ``mcp_servers`` re-mounts the session's per-session MCP toolset on
        reattach/resume (see :func:`build_mcp_servers`); ``None`` preserves the
        historic empty set.
        """
        if not self._connection:
            raise RuntimeError("ACP connection not initialized")
        if self._acquisition_launch is not acquisition_launch:
            raise RuntimeCustodyError("Session RPC requires its original acquisition owner")
        if self._remote_transport is not None and not self._remote_can_load:
            raise PermissionError("Remote agent does not advertise session/load")
        self.current_requests.session_changed(None)
        self._cancel_out_of_turn(reason="load")
        self._activity.complete_waiter_history = False
        self._subagent_attr.reset()
        self._loading_session = True
        self._suppress_replay = suppress_replay
        result = None
        try:
            started = time.monotonic()
            servers = build_mcp_servers(mcp_servers)
            if timing_callback is not None:
                timing_callback("session_load_mcp_build", time.monotonic() - started)
            started = time.monotonic()
            method: Callable[..., Awaitable[Any]] = self._connection.load_session
            if acquisition_launch is not None:
                method = acquisition_launch.native_method(self, "load", method)
            if recovery_operation is not None:
                method = recovery_operation.native_method(self, session_id, method)
            result = await lifecycle_rpc(self,
                method,
                cwd=cwd, session_id=session_id,
                mcp_servers=servers,
            )
            if timing_callback is not None:
                timing_callback("session_load_rpc", time.monotonic() - started)
        finally:
            self._loading_session = False
            self._suppress_replay = True
            self._subagent_attr.reset_text_runs()
        self._acp_session_id = session_id
        self.current_requests.session_changed(session_id)
        await self._adopt_remote_session()
        # Re-assert the model/effort on resume: a reloaded session may report
        # the agent's default in its config options (dotfiles#790).
        started = time.monotonic()
        load_before: Callable[[], None] | None = (
            partial(acquisition_launch.require_configuration, self) if acquisition_launch is not None else (
                partial(recovery_operation.require_native, self, session_id) if recovery_operation is not None else None
            )
        )
        await self._apply_model_config(getattr(result, "config_options", None), resuming=True, before_effect=load_before)
        if timing_callback is not None:
            timing_callback("session_load_model_config", time.monotonic() - started)




    @idle_operation
    async def cancel_prompt(self, *, force: bool = False) -> None:
        """Cancel the current prompt via ACP session/cancel; ``force`` sends the
        (idempotent) cancel even when this client saw no turn in flight.
        """
        if self._remote_transport is not None:
            self._remote_cancel_answers(deliver_cancel=True)
        if self._connection and self._acp_session_id and (force or not self._prompt_complete):
            await self._connection.cancel(session_id=self._acp_session_id)

    @idle_operation
    async def shutdown(self) -> None:
        """Shut down the ACP connection.

        In **host mode** this DETACHES only -- the Session Host keeps the child
        alive across a frontend restart (goal 1: no inadvertent reaping). In
        the classic process-owning mode it tree-kills the child as before.
        """
        if self._remote_transport is not None:
            self._remote_cancel_answers()
        # Cancel any pending permission
        if self._pending_permission_future and not self._pending_permission_future.done():
            self._pending_permission_future.set_result(
                RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
            )
            self._pending_permission_future = None

        # Drop any pending out-of-turn settle timer so it can't fire after
        # teardown (it would touch a closed session's event log).
        self._cancel_out_of_turn(reason="disconnect")

        # Cancel any parked ask_user elicitations so the agent's blocked
        # `elicitation/create` calls unwind instead of hanging on teardown.
        for fut in self._pending_elicitations.values():
            if not fut.done():
                fut.set_result(CancelElicitationResponse(action="cancel"))
        self._pending_elicitations.clear()
        self._pending_ask_user_meta.clear()

        if self._connection:
            with contextlib.suppress(Exception):
                await self._connection.close()
            self._connection = None

        if self._host_mode:
            # Detach from the Session Host; the child survives. Reaping is a
            # separate, explicit act (the host's TERMINATE), not a shutdown.
            if self._host_closer is not None:
                with contextlib.suppress(Exception):
                    await self._host_closer()
                self._host_closer = None
        else:
            proc = self._process
            if proc and proc.returncode is None:
                await _terminate_process_tree(proc)
            self._process = None

        # The process (and the in-process sub-agents it hosted) is gone; drop
        # any background-task tracking so a discarded client never reports
        # stale active tasks.
        self._activity.clear()
        self._subagent_attr.reset()

    # -- Event emission ------------------------------------------------------

    def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        """Push event to the session's callback."""
        if event_type == "native_turn_started":
            self._activity.native_turn_active = True
        elif event_type == "native_turn_ended":
            self._activity.native_turn_active = False
        elif event_type in {"subagent_message", "subagent_thought"}:
            self._on_subagent_text_attributed(event_type, data)
        if self._on_event:
            try:
                self._on_event(event_type, data)
            except Exception:
                log.warning("Event callback error for %s", event_type, exc_info=True)

    # -- Session update handling ---------------------------------------------

    def _handle_session_update(self, update: Any) -> None:
        """Process ACP session update notifications."""
        # During load_session the agent replays the full conversation as
        # session/update notifications. By default those events are already
        # persisted, so ignore them to avoid duplicating prior messages on
        # resume. The resync flow clears suppression so the replay rebuilds
        # a truncated log from the agent's authoritative history.
        if self._loading_session and self._suppress_replay:
            return

        if isinstance(update, ConfigOptionUpdate):
            if (
                not self._loading_session
                and not getattr(self, "_applying_resume_preferences", False)
                and (self.preference_source != "target-settings" or self._preferences_ready)
            ):
                self._remember_preferences(getattr(update, "config_options", None))

        elif isinstance(update, AgentMessageChunk):
            content = update.content
            if isinstance(content, TextContentBlock):
                if not self._prompt_in_flight and not self._loading_session:
                    self._out_of_turn.note_content(
                        "message", content.text, emit=self._emit,
                        on_fire=self._on_out_of_turn_timer,
                    )
                self._response_chunks.append(content.text)
                self._subagent_attr.track_text("message", content.text)
                self._emit("agent_message", {"text": content.text})

        elif isinstance(update, UserMessageChunk):
            # User prompts are normally tracked by the client (the bridge
            # sends them via prompt()), so they are NOT emitted during a live
            # turn -- that would duplicate the consumer's own record. But on a
            # load replay (resync), the agent re-streams the user's turns as
            # the only source of them, so capture them there to preserve the
            # user's messages in the rebuilt log. ``content`` is the v2 user
            # message field the chat UX renders.
            if self._loading_session:
                content = update.content
                if isinstance(content, TextContentBlock):
                    self._emit("user_message", {"content": content.text})

        elif isinstance(update, AgentThoughtChunk):
            content = update.content
            if isinstance(content, TextContentBlock):
                if not self._prompt_in_flight and not self._loading_session:
                    self._out_of_turn.note_content(
                        "thought", content.text, emit=self._emit,
                        on_fire=self._on_out_of_turn_timer,
                    )
                self._thought_chunks.append(content.text)
                self._subagent_attr.track_text("thought", content.text)
                self._emit("agent_thought", {"text": content.text})

        elif isinstance(update, AgentPlanUpdate):
            entries = getattr(update, "entries", None)
            if entries and isinstance(entries, list) and len(entries) > 0:
                active = next(
                    (e for e in entries if getattr(e, "status", None) == "in_progress"),
                    entries[-1],
                )
                title = getattr(active, "title", None)
                if title:
                    self._emit("plan_update", {"title": title})

        elif isinstance(update, ToolCallStart):
            raw_input = getattr(update, "raw_input", None)
            tc = ToolCallRecord(
                tool_call_id=update.tool_call_id,
                title=update.title or "",
                kind=getattr(update, "kind", "other") or "other",
                status=getattr(update, "status", "pending") or "pending",
                raw_input=raw_input,
            )
            self._tool_calls[update.tool_call_id] = tc
            terminal_start = tc.status.lower() in _TERMINAL_TOOL_STATUSES
            if terminal_start:
                self._activity.pending_tool_starts.pop(tc.tool_call_id, None)
            else:
                self._activity.pending_tool_starts[tc.tool_call_id] = (tc.title, raw_input)
            sub_fields = self._subagent_attr.tool_call_fields(update, settled=terminal_start)
            if not self._prompt_in_flight and not self._loading_session and not sub_fields:
                self._out_of_turn.note_tool_start(
                    tc.tool_call_id, title=tc.title, kind=tc.kind, status=tc.status,
                    raw_input=raw_input, terminal=terminal_start,
                    emit=self._emit, on_fire=self._on_out_of_turn_timer,
                )
            self._emit("tool_call_start", {
                "tool_call_id": tc.tool_call_id,
                "title": tc.title,
                "kind": tc.kind,
                "raw_input": raw_input,
                **sub_fields,
            })
            if terminal_start:
                self._emit("tool_call_update", {
                    "tool_call_id": tc.tool_call_id,
                    "status": tc.status,
                    "content": [],
                    "raw_output": None,
                    **sub_fields,
                })
                self._scan_background_tasks(
                    tc.tool_call_id, None, None,
                    tool_title=tc.title, raw_input=raw_input, tool_status=tc.status,
                )

        elif isinstance(update, ToolCallProgress):
            status = getattr(update, "status", None)
            progress_title = getattr(update, "title", None)
            progress_raw_input = getattr(update, "raw_input", None)
            existing = self._tool_calls.get(update.tool_call_id)
            if existing is None and update.tool_call_id in self._activity.pending_tool_starts:
                p_title, p_raw_in = self._activity.pending_tool_starts[update.tool_call_id]
                existing = ToolCallRecord(
                    tool_call_id=update.tool_call_id,
                    title=p_title,
                    kind="other",
                    status=str(status or "in_progress"),
                    raw_input=p_raw_in,
                )
                self._tool_calls[update.tool_call_id] = existing
            if existing:
                if status:
                    existing.status = status
                if isinstance(progress_title, str) and progress_title:
                    existing.title = progress_title
                if progress_raw_input is not None:
                    existing.raw_input = progress_raw_input
                progress_content = getattr(update, "content", None)
                if progress_content:
                    for c in progress_content:
                        text = getattr(getattr(c, "content", None), "text", None)
                        if text:
                            existing.content.append(text)
            # Only the TERMINAL update carries the accumulated content + raw_output.
            # They are consumed solely at completion (render._render_tool_update
            # emits content only on a terminal status; the ACP-WS re-emit and
            # active_tool_call ignore content entirely). Sending the growing
            # accumulation on every in-progress update is O(n^2) in storage, CPU
            # (json.dumps), and SSE fan-out, and the per-event commit backpressures
            # the ACP read loop -- stalling a remote agent over SSH (dotfiles #99).
            terminal = bool(status) and str(status).lower() in _TERMINAL_TOOL_STATUSES
            if not terminal and (progress_title or progress_raw_input is not None):
                prev_t, prev_in = self._activity.pending_tool_starts.get(update.tool_call_id, ("", None))
                self._activity.pending_tool_starts[update.tool_call_id] = (
                    progress_title if isinstance(progress_title, str) and progress_title else prev_t,
                    progress_raw_input if progress_raw_input is not None else prev_in,
                )
            raw_output = getattr(update, "raw_output", None) if terminal else None
            had_pending_root_tool = update.tool_call_id in self._activity.pending_tool_starts
            sub_fields = self._subagent_attr.tool_call_fields(update, settled=terminal)
            if sub_fields:
                self._out_of_turn.remove_tool(update.tool_call_id)
            elif (
                not self._prompt_in_flight and not self._loading_session
                and (self._out_of_turn.open or self._subagent_attr.native_turn_active or had_pending_root_tool)
            ):
                eff_status = existing.status if existing is not None else status
                eff_terminal = terminal or (
                    bool(eff_status) and str(eff_status).lower() in _TERMINAL_TOOL_STATUSES
                )
                eff_title = (
                    existing.title if (existing is not None and existing.title)
                    else (progress_title if isinstance(progress_title, str) else None)
                )
                eff_raw_input = (
                    existing.raw_input if (existing is not None and existing.raw_input is not None)
                    else progress_raw_input
                )
                self._out_of_turn.note_tool_progress(
                    update.tool_call_id, status=eff_status, terminal=eff_terminal,
                    title=eff_title, raw_input=eff_raw_input,
                    content=list(existing.content) if (eff_terminal and existing) else None,
                    emit=self._emit, on_fire=self._on_out_of_turn_timer,
                )
            update_payload: dict[str, Any] = {
                "tool_call_id": update.tool_call_id,
                "status": status,
                "content": list(existing.content) if (terminal and existing) else [],
                "raw_output": raw_output,
                **sub_fields,
            }
            if isinstance(progress_title, str) and progress_title:
                update_payload["title"] = progress_title
            if progress_raw_input is not None:
                update_payload["raw_input"] = progress_raw_input
            self._emit("tool_call_update", update_payload)
            # A `task` tool's launch/completion is only legible in its terminal
            # text output, so scan it once the call has settled.
            if terminal:
                eff_title = existing.title if existing else (progress_title if isinstance(progress_title, str) else "")
                eff_raw_in = existing.raw_input if (existing and existing.raw_input is not None) else progress_raw_input
                self._scan_background_tasks(
                    update.tool_call_id,
                    existing.content if existing else None,
                    raw_output,
                    tool_title=eff_title,
                    raw_input=eff_raw_in,
                    tool_status=str(status) if status is not None else None,
                )

        elif isinstance(update, UsageUpdate):
            self._emit("usage_update", {
                "input_tokens": getattr(update, "input_tokens", None),
                "output_tokens": getattr(update, "output_tokens", None),
                "model": getattr(update, "model", None),
                "context_size": update.size,
                "context_used": update.used,
            })

        elif isinstance(update, SessionInfoUpdate):
            self._emit("session_info", {
                "session_id": getattr(update, "session_id", None),
            })

    def _scan_background_tasks(
        self,
        tool_call_id: str,
        content: list[str] | None,
        raw_output: Any,
        *,
        tool_title: str = "",
        raw_input: Any = None,
        tool_status: str | None = None,
    ) -> None:
        """Track background sub-agents, background shells, and native schedules."""
        if self._remote_transport is not None and self._loading_session:
            return
        self._activity.scan_settled_tool(
            tool_call_id,
            content,
            raw_output,
            tool_title=tool_title,
            raw_input=raw_input,
            tool_status=tool_status,
        )

    async def _handle_permission_request(
        self,
        options: list[PermissionOption],
        tool_call: ToolCallUpdate,
        *, producer: object | None = None, session_id: str | None = None,
    ) -> RequestPermissionResponse:
        """Handle a permission request from the agent."""
        option_dicts = [
            {"optionId": o.option_id, "name": o.name, "kind": o.kind}
            for o in options
        ]
        title = getattr(tool_call, "title", None) or "Unknown tool call"

        # Delegate to external callback if set (e.g., upstream ACP forwarding)
        if self._on_permission:
            session_id = self._acp_session_id or ""
            self._emit("permission_forwarding", {
                "title": title,
                "options": option_dicts,
            })
            return cast(RequestPermissionResponse, await self._on_permission(session_id, options, tool_call))

        if self.auto_approve:
            allow_option = next(
                (o for o in option_dicts if o.get("kind") == "allow_always"),
                next(
                    (o for o in option_dicts if o.get("kind") == "allow_once"),
                    option_dicts[0] if option_dicts else None,
                ),
            )
            option_id = allow_option["optionId"] if allow_option else "allow_always"

            self._emit("permission_resolved", {
                "title": title,
                "outcome": option_id,
                "auto": True,
            })

            return RequestPermissionResponse(
                outcome=AllowedOutcome(outcome="selected", option_id=option_id)
            )

        # Manual mode -- emit a correlated event and block. The correlation is
        # process-live for resolution and durable in the event log for replay.
        request_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[RequestPermissionResponse] = loop.create_future()
        self._pending_permission_future = future
        self._pending_permission_id = request_id
        self._pending_permission_options = {
            str(option["optionId"])
            for option in option_dicts
            if option.get("optionId")
        }
        self.current_requests.register(
            future, "permission", producer=producer, session_id=session_id,
        )
        try:
            self._emit("permission_request", {
                "request_id": request_id,
                "title": title,
                "options": option_dicts,
            })
        except Exception:
            self._pending_permission_future = None
            self._pending_permission_id = None
            self._pending_permission_options = set()
            raise
        self._completion_event.set()
        try:
            result = await future
            outcome = getattr(result, "outcome", None)
            if outcome is not None and hasattr(outcome, "model_dump"):
                outcome = outcome.model_dump(by_alias=True, mode="json")
            self._emit("permission_resolved", {
                "request_id": request_id,
                "outcome": outcome,
                "auto": False,
            })
            return result
        finally:
            if self._pending_permission_future is future:
                self._pending_permission_future = None
                self._pending_permission_id = None
                self._pending_permission_options = set()

    def has_pending_permission(self, request_id: str) -> bool:
        """Whether ``request_id`` is the currently answerable permission."""
        if self._remote_transport is not None:
            entry = self._remote_answers.get(request_id)
            return bool(self.is_running and entry and not entry["future"].done())
        return bool(
            request_id
            and request_id == self._pending_permission_id
            and self._pending_permission_future
            and not self._pending_permission_future.done()
        )

    def resolve_permission(self, request_id: str, option_id: str) -> bool:
        """Resolve the current manual permission request with one offered option."""
        if self._remote_transport is not None:
            return bool(self._remote_answer_permission(request_id, option_id))  # type: ignore[no-untyped-call]
        if not self.has_pending_permission(request_id):
            return False
        if option_id not in self._pending_permission_options:
            raise ValueError(f"Unknown permission option {option_id}")
        assert self._pending_permission_future is not None
        self._pending_permission_future.set_result(
            RequestPermissionResponse(
                outcome=AllowedOutcome(outcome="selected", option_id=option_id)
            )
        )
        return True

    async def _handle_elicitation(
        self, message: str, mode: Any, *, producer: object | None = None,
    ) -> AcceptElicitationResponse | DeclineElicitationResponse | CancelElicitationResponse:
        """Surface an ``ask_user`` elicitation and block on a human answer.

        Emits an ``ask_user_request`` event (question + requested schema) and
        parks a future keyed by the tool call. The future resolves when a human
        answers via :meth:`resolve_elicitation`, the agent withdraws the request
        (:meth:`_withdraw_elicitation`), or the session shuts down. The bridge
        never auto-answers -- an unanswered question simply keeps the turn
        parked, exactly as an interactive Copilot would wait at its terminal.

        Only *form* elicitations are supported; URL elicitations are declined
        (the bridge advertises only ``form`` capability, so a well-behaved agent
        will not send them).
        """
        tool_call_id = getattr(mode, "tool_call_id", None) or ""
        requested_schema = getattr(mode, "requested_schema", None)
        if requested_schema is None:
            # Not a form elicitation (e.g. URL mode) -- we don't handle it.
            return DeclineElicitationResponse(action="decline")

        schema_data: Any = None
        if hasattr(requested_schema, "model_dump"):
            schema_data = requested_schema.model_dump(
                by_alias=True, mode="json", exclude_none=True,
            )
        else:
            schema_data = requested_schema

        self._emit("ask_user_request", {
            "tool_call_id": tool_call_id,
            "message": message,
            "requested_schema": schema_data,
        })

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[
            AcceptElicitationResponse
            | DeclineElicitationResponse
            | CancelElicitationResponse
        ] = loop.create_future()
        # If the agent re-asks with the same tool_call_id, retire the stale
        # future so it never dangles.
        stale = self._pending_elicitations.pop(tool_call_id, None)
        if stale is not None and not stale.done():
            stale.set_result(CancelElicitationResponse(action="cancel"))
        self._pending_elicitations[tool_call_id] = fut
        self.current_requests.register(
            fut, "input", producer=producer, session_id=getattr(mode, "session_id", None),
        )
        self._pending_ask_user_meta[tool_call_id] = {
            "message": message,
            "requested_schema": schema_data,
        }
        self._completion_event.set()
        try:
            return await fut
        finally:
            # Drop our entry only if it is still the current one (a withdraw or
            # re-ask may have replaced it).
            if self._pending_elicitations.get(tool_call_id) is fut:
                self._pending_elicitations.pop(tool_call_id, None)
                self._pending_ask_user_meta.pop(tool_call_id, None)

    def resolve_elicitation(
        self,
        tool_call_id: str,
        content: dict[str, Any] | None,
        *,
        action: str = "accept",
        request_id: str | None = None,
    ) -> bool:
        """Resolve a parked ``ask_user`` elicitation with a human's answer.

        ``action`` selects the reply kind: ``accept`` (with ``content``),
        ``decline``, or ``cancel``. Returns ``True`` if a matching pending
        request was resolved, ``False`` if none was outstanding (already
        answered, withdrawn, or unknown tool call).
        """
        if self._remote_transport is not None:
            return bool(self._remote_answer_form(tool_call_id, content, action, request_id))  # type: ignore[no-untyped-call]
        fut = self._pending_elicitations.get(tool_call_id)
        if fut is None or fut.done():
            return False
        if action == "decline":
            fut.set_result(DeclineElicitationResponse(action="decline"))
        elif action == "cancel":
            fut.set_result(CancelElicitationResponse(action="cancel"))
        else:
            fut.set_result(AcceptElicitationResponse(action="accept", content=content or {}))
        self._pending_ask_user_meta.pop(tool_call_id, None)
        self._emit("ask_user_resolved", {
            "tool_call_id": tool_call_id,
            "action": action,
        })
        return True

    def _withdraw_elicitation(self, elicitation_id: str) -> None:
        """Drop a parked elicitation the agent no longer needs.

        ``elicitation_id`` correlates to the parked request's tool call. Form
        elicitations carry no distinct id, so if the id does not match a key we
        cancel the sole outstanding request when there is exactly one (the
        common case: an agent withdraws the single question it was blocked on).
        """
        fut = self._pending_elicitations.get(elicitation_id)
        if fut is None and len(self._pending_elicitations) == 1:
            elicitation_id, fut = next(iter(self._pending_elicitations.items()))
        if fut is not None and not fut.done():
            fut.set_result(CancelElicitationResponse(action="cancel"))
            self._pending_ask_user_meta.pop(elicitation_id, None)
            self._emit("ask_user_withdrawn", {"tool_call_id": elicitation_id})

    def has_pending_elicitation(self, tool_call_id: str) -> bool:
        """Whether an unanswered ``ask_user`` request is parked for a tool call."""
        if self._remote_transport is not None:
            return any(
                e["kind"] == "form" and e["tool_call_id"] == tool_call_id
                and not e["future"].done() for e in self._remote_answers.values()
            )
        fut = self._pending_elicitations.get(tool_call_id)
        return fut is not None and not fut.done()

    def pending_ask_user(self) -> list[dict[str, Any]]:
        """The parked ``ask_user`` questions awaiting a human answer.

        Each entry is ``{tool_call_id, message, requested_schema}`` for a still-
        outstanding elicitation, so ``status`` can surface what the dispatched
        agent is blocked on and the host can answer it (the elicitation backstop,
        dotfiles#1275). Empty when nothing is parked.
        """
        if self._remote_transport is not None:
            return [
                {**e["data"], "tool_call_id": e["tool_call_id"],
                 "request_id": token, "decision_id": e["decision_id"]}
                for token, e in self._remote_answers.items()
                if e["kind"] == "form" and not e["future"].done()
            ]
        out: list[dict[str, Any]] = []
        for tool_call_id, meta in self._pending_ask_user_meta.items():
            fut = self._pending_elicitations.get(tool_call_id)
            if fut is not None and not fut.done():
                out.append({"tool_call_id": tool_call_id, **meta})
        return out

    # -- Buffer management ---------------------------------------------------

    def _reset_buffers(self) -> None:
        """Reset buffers for a new turn."""
        self._response_chunks = []
        self._thought_chunks = []
        self._tool_calls = {}
        self._prompt_complete = False
        self._prompt_error = None
        self._stop_reason = None
        self._pending_permission_future = None
        self._pending_permission_id = None
        self._pending_permission_options = set()
        self.current_requests.changed()
        self._completion_event = asyncio.Event()

    def _build_turn_result(self) -> dict[str, Any]:
        """Build the structured result for a completed turn."""
        return {
            "response_text": "".join(self._response_chunks),
            "thought_text": "".join(self._thought_chunks),
            "tool_calls": [tc.to_dict() for tc in self._tool_calls.values()],
            "stop_reason": self._stop_reason,
            "error": self._prompt_error,
        }

    # -- Stderr reader -------------------------------------------------------

    async def _read_stderr(self) -> None:
        """Background task to capture child stderr.

        The child's stderr carries the ACP startup diagnostics -- notably the
        "Resuming…" / extension-reload output that an ACP launch/resume hang
        prints (#1468). It is **always captured** (previously gated behind
        ``AGENT_BRIDGE_DEBUG``, which hid exactly the output needed to diagnose a
        hang after the fact): the startup window is logged at INFO and persisted
        as bounded ``acp_child_log`` events so a hung/stalled launch leaves a
        queryable trace; past that window it is logged at DEBUG (and still kept in
        the rolling tail buffer) so a chatty long-running child does not bloat the
        log.
        """
        if not self._process or not self._process.stderr:
            return
        child_log_events = 0
        with contextlib.suppress(Exception):
            while True:
                line = await self._process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                self._stderr_buffer.append(text)
                if len(self._stderr_buffer) > self.MAX_STDERR_LINES:
                    self._stderr_buffer = self._stderr_buffer[-self.MAX_STDERR_LINES:]
                if child_log_events < self.MAX_CHILD_LOG_EVENTS:
                    # Startup window: the "Resuming…"/extension-reload output that
                    # diagnoses a launch/resume hang -- log loudly + persist.
                    log.info("[child stderr] %s", text)
                    self._emit("acp_child_log", {"text": text})
                    child_log_events += 1
                else:
                    # Past the startup window: keep capturing to the rolling tail
                    # buffer, but log at DEBUG so a chatty long-running child does
                    # not bloat the log (review feedback on #1468).
                    log.debug("[child stderr] %s", text)

        self._handle_child_exit()

    def stderr_tail(self, n: int = 10) -> str:
        """The last ``n`` captured child-stderr lines, as a diagnostic tail.

        Empty in host mode (the child's stderr lives in the Session Host, not
        this frontend client). Used to enrich the launch-timeout marker and the
        unexpected-exit error.
        """
        return "\n".join(self._stderr_buffer[-n:]) if self._stderr_buffer else ""

    def _handle_child_exit(self) -> None:
        """Handle the child process exiting.

        Only a real error if a prompt turn was actually in flight. An idle
        or just-resumed process exiting (e.g. after a stop) is not an
        "unexpected" crash and must not emit an error.
        """
        if self._prompt_in_flight and not self._prompt_error:
            rc = self._process.returncode if self._process else None
            stderr_tail = self.stderr_tail()
            self._prompt_error = (
                f"Child process exited unexpectedly (code={rc})"
                + (f"\n{stderr_tail}" if stderr_tail else "")
            )
            self._prompt_complete = True
            self._completion_event.set()
            self._emit("error", {"message": self._prompt_error})
