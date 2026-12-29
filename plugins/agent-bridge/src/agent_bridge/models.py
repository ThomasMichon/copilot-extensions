"""Pydantic models for API requests, responses, and internal state."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from .acquisition_contract import WorktreeWriterRequirement
from .decision_config import DecisionRouterConfig
from .federation_config import FederationHubConfig, FederationSpokeConfig

from .cli_mode_models import (  # noqa: F401 -- re-exported public models
    CliModeReservationInfo as CliModeReservationInfo,
    CreateCliModeReservationRequest as CreateCliModeReservationRequest,
    LiveSessionVenue as LiveSessionVenue,
    RegisterLiveSessionRequest as RegisterLiveSessionRequest,
)
from .install_paths import effective_config_dir
from .live_message_models import (  # noqa: F401 -- re-exported public models
    AckMessagesRequest as AckMessagesRequest,
    AckMessagesResult as AckMessagesResult,
    LiveMessage as LiveMessage,
    LiveMessageDelivery,
    LiveMessageListResponse as LiveMessageListResponse,
    LiveMessageReceipt as LiveMessageReceipt,
    SendMessageRequest as SendMessageRequest,
    SendMessageResult as SendMessageResult,
)
from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION
from .preference_models import AcpDefaults, PreferencePolicyFields, SessionModes
from .session_start_models import StartSessionRequest  # noqa: F401 -- public model re-export
from .execution_identity_models import ExecutionSpaceConfigFields
from .session_status import SessionStatus
from .remote_acp_config import RemoteAcpBinding, RemoteAcpTarget, RemoteAuthApproval
from .prompt_models import (  # noqa: F401 -- preserved public model imports
    PendingPrompt,
    PendingQueueResponse,
    SubmitPromptRequest,
    SubmitPromptResponse,
)

# -- Platform defaults -------------------------------------------------------


def default_port() -> int:
    """The **legacy client-fallback** port constant (dotfiles #694).

    No longer the daemon's *bind* default: a primary daemon now binds an
    OS-assigned ephemeral port and advertises it through the routing table
    (``active.json``), so nothing well-known is reserved. This constant survives
    only as the client's **last-resort** fallback when no routing table exists
    yet (e.g. talking to a not-yet-migrated daemon). The former WSL "+1" (9281)
    is retired with the fixed bind -- an ephemeral bind cannot collide across the
    Windows/WSL boundary, so both contexts share the single fallback.
    """
    return 9280


# -- Session status ----------------------------------------------------------


class AttentionReason(str, Enum):
    """Stable reasons that may settle an attached attention wait."""

    TURN_COMPLETE = "turn_complete"
    TURN_CANCELLED = "turn_cancelled"
    FAILED = "failed"
    INPUT_REQUIRED = "input_required"
    PERMISSION_REQUIRED = "permission_required"
    UNREACHABLE = "unreachable"
    POLICY_REQUIRED = "policy_required"
    CONTRACT_CHANGED = "contract_changed"
    STOPPED = "stopped"
    ENDED = "ended"


# -- Agent config ------------------------------------------------------------


class AgentProfile(BaseModel):
    """An agent launch profile from the agent registry."""

    name: str
    description: str = ""
    target_type: Literal["local", "ssh", "command", "remote-acp"] = "local"
    cwd: str | None = None
    host: str | None = None
    user: str | None = None
    copilot_path: str | None = None
    copilot_args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)


# -- Session models ----------------------------------------------------------


class SessionInfo(BaseModel):
    """Public view of a session.

    ``session_id`` is agent-bridge's own internal identifier -- for a live
    bridge-hosted session it is an ephemeral escrow id, NOT a durable
    cross-system identity (agent-bridge prunes its own session store
    aggressively; nothing outside this bridge instance resolves it once the
    session ends). For a cold-store session (``at_rest=True``), ``session_id``
    already IS the durable Copilot ACP id, so the ambiguity only exists live.

    ``durable_session_id`` resolves that for every caller: use it, never
    ``session_id`` directly, for anything outliving the current request (a
    deep link, a dispatch-task binding, any persisted reference). It is
    ``acp_session_id`` when known, falling back to the live escrow
    ``session_id`` only when the CLI hasn't reported its ACP identity back
    yet. See ``visions/plugins/agent-bridge`` §*session and event ledger* for
    the incident this closes (agent-dispatch's ``owner_session_id`` was
    captured from this same escrow id, breaking every downstream deep link).
    """

    session_id: str
    name: str
    agent_name: str | None = None
    caller_id: str | None = None
    caller_session_id: str | None = None  # creating Copilot session (COPILOT_AGENT_SESSION_ID)
    acp_session_id: str | None = None  # ACP-sourced session id (durable identity)
    durable_session_id: str | None = None  # acp_session_id, or session_id if that's all there is
    target_dir: str | None = None
    subdir: str | None = None
    effective_cwd: str | None = None
    plugin_policy: Literal["inherit", "isolated"] | None = None
    target_type: Literal["local", "ssh", "command", "remote-acp"] = "local"
    target_host: str | None = None
    project: str | None = None  # resolved repo/binstub (agent-worktrees project)
    worktree_id: str | None = None  # agent-worktrees worktree ID
    mode: Literal["acp", "cli"] = "acp"
    elevated: bool = False
    read_only: bool = False
    status: SessionStatus
    pid: int | None = None
    turn_count: int = 0
    context_size: int | None = None
    context_used: int | None = None
    context_pct: float | None = None
    usage_model: str | None = None
    last_usage_at: str | None = None
    created_at: datetime
    updated_at: datetime
    # Liveness (#145): last_output_at advances on every ACP frame (the true
    # progress signal); last_heartbeat_at is a periodic transport-liveness beat;
    # liveness derives active/stalled/disconnected for a RUNNING session.
    last_output_at: str | None = None
    last_heartbeat_at: str | None = None
    liveness: str | None = None
    at_rest: bool = False
    stopping: bool = False
    resume_queued: bool = False
    client_running: bool | None = None
    remote_relationship: dict[str, Any] | None = None
    dispatch_origin: dict[str, Any] | None = None
    active_background_tasks: list[str] = Field(default_factory=list)
    active_background_shells: list[str] = Field(default_factory=list)
    active_schedules: list[str] = Field(default_factory=list)
    active_subscriptions: list[str] = Field(default_factory=list)
    reattach_pending: bool = False
    quiescent: bool = False
    busy_reasons: list[str] = Field(default_factory=list)


class WorktreeHandoffRequest(BaseModel):
    """External control-plane request to hand off a worktree's current session.

    Used by callers that already composed the successor's exact opening turn and
    want agent-bridge to perform only the in-place session swap. This is an
    optional integration point, not the mechanism agent-bridge's own
    ACP-hosted sessions depend on for auto-handoff.
    """

    session_id: str = Field(
        min_length=1,
        description="Current bridge or ACP session id expected to own the "
        "worktree right now.",
    )
    seed_text: str = Field(
        min_length=1,
        description="Exact opening-turn text to submit to the successor "
        "instead of asking the predecessor to author a continuation brief.",
    )
    handoff_token: str | None = Field(
        default=None,
        description="Opaque handoff correlation token carried on the "
        "session_handoff event and CLI response.",
    )


class TurnInfo(BaseModel):
    """Public view of a single turn."""

    turn_index: int
    prompt: str
    response_text: str = ""
    thought_text: str = ""
    stop_reason: str | None = None
    tool_calls: list[ToolCallInfo] = Field(default_factory=list)
    started_at: datetime | None = None
    completed_at: datetime | None = None


class ToolCallInfo(BaseModel):
    """A tool call within a turn."""

    tool_call_id: str
    title: str
    kind: str = ""
    status: str = ""
    content: list[str] = Field(default_factory=list)


# -- Fix forward references --
TurnInfo.model_rebuild()


# -- API requests ------------------------------------------------------------




class RetainedRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: StrictInt = Field(default=1, ge=1, le=1)
    operation_id: str = Field(min_length=1, max_length=1024, pattern=r"^[^\s\x00-\x1f]+$")
    journal_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    native_session_id: str = Field(min_length=1, max_length=1024)
    head_revision: StrictInt = Field(gt=0)
    bridge_installation: str = Field(min_length=1, max_length=4096)


class ResumeSessionRequest(BaseModel):
    """Request to resume a stopped session."""

    model_config = ConfigDict(extra="forbid")

    worktree_writer: WorktreeWriterRequirement | None = None
    retained_recovery: RetainedRecoveryRequest | None = None
    model: str | None = None
    effort: str | None = None

    @model_validator(mode="after")
    def _validate_resume_preferences(self) -> ResumeSessionRequest:
        from .resume_preferences import normalize_preference_value

        self.model = normalize_preference_value(self.model, "model")
        self.effort = normalize_preference_value(self.effort, "effort")
        if self.retained_recovery is not None and (self.model is not None or self.effort is not None):
            raise ValueError("Retained recovery cannot override model or effort")
        return self


class AnswerAskUserRequest(BaseModel):
    """Answer to a parked ``ask_user`` elicitation on a session.

    ``content`` maps each requested schema field to the human's value
    (str | int | float | bool | list[str]). ``action`` selects the reply kind:
    ``accept`` (submit ``content``), ``decline``, or ``cancel``.
    """

    tool_call_id: str
    request_id: str | None = None
    content: dict[str, Any] = Field(default_factory=dict)
    action: str = "accept"


class AnswerPermissionRequest(BaseModel):
    """Resolve the currently parked permission request on a live session."""

    request_id: str
    option_id: str


class CursorAckRequest(BaseModel):
    """Acknowledge delivery of events up to ``last_id`` for a caller.

    The delivery cursor advances only on these acks (after the client has
    flushed the content to its host), so an ungraceful client death never
    advances the cursor past undelivered content.
    """

    caller_id: str | None = None
    last_id: int = Field(ge=0)
    continuity_id: str | None = Field(
        default=None, min_length=1, max_length=128
    )


# -- API responses -----------------------------------------------------------


class StartSessionResponse(PreferencePolicyFields):
    session_id: str
    name: str
    status: SessionStatus
    subdir: str | None = None
    effective_cwd: str | None = None
    plugin_policy: Literal["inherit", "isolated"] | None = None
    caller_session_id: str | None = None  # recorded creating Copilot session (v24+)
    remote_relationship: dict[str, Any] | None = None
    # The responding daemon's HTTP wire-contract version + supported range, so a
    # (cross-host) caller can gate capabilities across version skew (dotfiles
    # #632). Defaulted to this build's constants at every construction site.
    protocol_version: int = HTTP_PROTOCOL_VERSION
    min_protocol_version: int = HTTP_PROTOCOL_MIN_SUPPORTED
    # Present only for an explicit harness-owned start fault. Contains boolean
    # cleanup evidence; never process output, credentials, or provider details.
    parity_fault_result: dict[str, Any] | None = None
    creation: dict[str, Any] | None = None


class ResyncSessionResponse(BaseModel):
    """Result of rebuilding a session's event log from the agent replay."""

    event_count: int
    latest_id: int
    status: SessionStatus


class ResultTruncation(BaseModel):
    """Deterministic clipping metadata for one bounded value."""

    truncated: bool = False
    original_chars: int | None = None
    emitted_chars: int | None = None


class ResultField(BaseModel):
    """One snapshot field with explicit evidence availability."""

    availability: Literal[
        "available",
        "partial",
        "not_yet_observed",
        "unknown_after_restart",
        "unsupported_for_target",
    ]
    value: Any | None = None
    reason: str | None = None
    detail_ref: str | None = None
    truncation: ResultTruncation | None = None


class ResultIdentity(BaseModel):
    """Existing authorities projected without minting a rival delegate ID."""

    logical_delegate_kind: Literal["worktree", "session"]
    logical_delegate_id: str
    requested_ref: str
    snapshot_session_id: str
    current_session_id: str
    native_session_id: str | None = None
    predecessor_id: str | None = None
    successor_id: str | None = None


class ResultFidelity(BaseModel):
    """What evidence the target can supply."""

    level: Literal["full", "reduced"]
    event_retention: Literal["durable", "process_lifetime"]
    unavailable: list[str] = Field(default_factory=list)


class ResultWorkItem(BaseModel):
    """One bounded, collapsed event projection."""

    event_id: int
    kind: str
    summary: str | None = None
    status: str | None = None
    timestamp: float
    detail_ref: str
    truncated: bool = False


class ResultIncrement(BaseModel):
    """Cursor-neutral accumulated work and its next opaque position."""

    availability: Literal["available", "not_yet_observed", "discontinuous"]
    items: list[ResultWorkItem] = Field(default_factory=list)
    position: str | None = None
    has_more: bool = False
    truncated_before: bool = False
    reason: str | None = None


class ResultCurrentState(BaseModel):
    """Current lifecycle/attention state composed from existing owners."""

    session_status: SessionStatus | Literal[
        "live",
        "wedged",
        "expired",
        "taken-over",
        "reserved",
    ]
    at_rest: bool = False
    liveness: str | None = None
    observer_only: bool = True
    retained_attention: bool = False
    context_pct: float | None = None
    usage_model: str | None = None
    attention: ResultField
    active_work: ResultField
    pending_input: ResultField
    pending_messages: ResultField = Field(default_factory=lambda: ResultField(
        availability="unsupported_for_target", reason="target does not expose a live inbox"
    ))


class ResultLimits(BaseModel):
    """Bounds applied to caller-controlled snapshot content."""

    max_items: int
    max_text_chars: int
    used_text_chars: int


class DelegatedResultSnapshot(BaseModel):
    """Bounded delegated-result projection for one target."""

    identity: ResultIdentity
    fidelity: ResultFidelity
    state: ResultCurrentState
    latest_result: ResultField
    incremental: ResultIncrement
    limits: ResultLimits


class AttentionIdentity(BaseModel):
    """Existing delegate and lineage identities observed by an attention wait."""

    logical_delegate_kind: Literal["worktree", "session"]
    logical_delegate_id: str
    requested_ref: str
    observed_session_id: str
    current_session_id: str
    successor_id: str | None = None


class AttentionReference(BaseModel):
    """One bounded, opaque reference associated with an attention boundary."""

    kind: Literal[
        "result",
        "input",
        "permission",
        "terminal",
        "policy",
        "successor",
    ]
    ref: str
    availability: Literal[
        "available",
        "resolved",
        "withdrawn",
        "unknown_after_restart",
        "unavailable",
    ] = "available"
    value: dict[str, Any] | None = None


class AttentionWaitResponse(BaseModel):
    """Cursor-neutral result of evaluating selected attention boundaries."""

    settled: bool
    reason: AttentionReason | None = None
    identity: AttentionIdentity
    position: str | None = None
    boundary_event_id: int | None = None
    reference: AttentionReference | None = None
    limitations: list[str] = Field(default_factory=list)


class SessionListResponse(BaseModel):
    sessions: list[SessionInfo]


# -- Live interactive-session registry (extension-backed) --------------------


class LiveSessionInfo(BaseModel):
    """Public view of a registered live interactive CLI session."""

    session_id: str
    machine: str | None = None
    cwd: str | None = None
    worktree_id: str | None = None
    repo: str | None = None
    branch: str | None = None
    pid: int | None = None
    role: str | None = None
    driven_by: str | None = None
    dispatch_origin: dict[str, Any] | None = None
    status: str = "live"
    #: Coarse turn-state from the represented event tail: "running" | "idle" | None.
    turn_state: str | None = None
    turn_state_source: Literal["registry"] | None = None
    undelivered_inbox_depth: int | None = None
    last_activity_at: float | None = None
    #: Timestamp of the most recent observed root ``assistant.turn_end``,
    #: tracked separately from inbound-message ``last_activity_at``.
    last_turn_completed_at: float | None = None
    #: Friendly liveness label computed on read: active / stalled / idle / None.
    liveness: str | None = None
    #: Operator-driven session's latest progress beat (parsed object) or None
    #: (Phase 7 Slice 7c), the live-session analogue of a task's latest_progress.
    latest_progress: dict[str, Any] | None = None
    #: True when this registration claimed a pending CLI-mode Session Host
    #: reservation for its worktree (agent-bridge-cli-mode-sessions Phase 2) --
    #: a durable, honest marker distinguishing an explicitly-allocated,
    #: human-attended CLI-mode session from an ordinary ambient live-session
    #: registration. Never set by the caller; the bridge derives it at
    #: registration time from ``cli_mode_reservations``.
    cli_mode: bool = False
    #: Where this session lives and how to reattach, for a remote-venue
    #: CLI-mode session (Phase 4); ``None`` for the ordinary local case.
    venue: LiveSessionVenue | None = None
    registered_at: float
    updated_at: float


class LiveSessionListResponse(BaseModel):
    live_sessions: list[LiveSessionInfo]


class SdkEventIn(BaseModel):
    """One raw Copilot extension SDK event, as forwarded by the extension: ``data``
    passes verbatim to the bridge-side translator; ``timestamp``/``id`` are
    forward-compat (the bridge assigns its own monotonic event ids); ``agentId``
    is the event envelope's sub-agent instance id, None for the main agent."""

    type: str
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: float | None = None
    id: str | None = None
    agentId: str | None = None

    @field_validator("timestamp", mode="before")
    @classmethod
    def numeric_timestamp(cls, value: Any) -> float | None:
        return value if type(value) in (int, float) else None


class SdkEventProducer(BaseModel):
    pid: StrictInt = Field(gt=0)
    process_started_at: float = Field(strict=True, gt=0, allow_inf_nan=False)


class IngestLiveEventsRequest(BaseModel):
    """A batch of SDK events pushed by a represented live session's extension."""

    events: list[SdkEventIn] = Field(default_factory=list)
    producer: SdkEventProducer | None = None


class IngestLiveEventsResult(BaseModel):
    """Result of an ingest batch: how many bridge events it produced."""

    ok: bool = True
    session_id: str
    ingested: int
    last_id: int
    replay_accepted: bool | None = None


class LiveProgressRequest(BaseModel):
    """An operator-driven session's progress beat (Phase 7 Slice 7c).

    The live-session analogue of the dispatched-task progress beat: a bounded,
    latest-only status line the agent emits when the extension nudges it.
    """

    summary: str
    phase: str = ""
    blocker: str | None = None
    pr: str | None = None


class CursorInfo(BaseModel):
    """Current delivery-cursor position for a caller on a session."""

    session_id: str
    caller_id: str | None = None
    last_acked_id: int = 0
    head_id: int = 0
    continuity_id: str | None = None
    cursor_registered: bool = False
    invalidation: dict[str, Any] | None = None
    """The session's current max event id (the live head). Lets a caller tell
    whether it is behind unseen history without reading the whole backlog."""


# -- SSE events --------------------------------------------------------------


class SseEventData(BaseModel):
    """Wire format for an SSE event."""

    id: int
    event: str
    data: dict[str, Any]
    timestamp: float


# -- Config models -----------------------------------------------------------


class ContextThresholds(BaseModel):
    """Configurable context window usage thresholds (percentages)."""

    warning: int = 75
    critical: int = 90


class AutoHandoffPolicy(BaseModel):
    """Opt-in policy for context-pressure-driven in-place handoff.

    A hosted session that fills its own context window is, absent this policy,
    a dead end: the daemon *warns* "consider handoff" at the critical threshold
    but can never act. When ``enabled``, that same threshold instead rolls the
    worktree in place -- retire the saturated child, spawn a seeded successor,
    announce the changeover -- so long-running work survives the ceiling.

    Off by default: this is the fail-safe boundary the vision requires
    (`context-pressure-drives-handoff`). Absent an explicit opt-in, context
    pressure changes nothing.
    """

    enabled: bool = False
    unwatched_only: bool = Field(
        default=True,
        description="Only fire the *proactive* (usage-driven) handoff for a "
        "session with no attached watcher (zero event subscribers), so a human "
        "streaming the session is never rolled out from under. A prompt "
        "submitted into a saturated session always hands off first regardless "
        "-- the sender is explicitly asking for the next turn (the phone case).",
    )


class PhasedTimeouts(BaseModel):
    """Separate timeouts (seconds) for the distinct phases of a ``send``.

    A single coarse timeout cannot distinguish a slow codespace cold-start
    from a hung turn. These let each phase be bounded independently.
    """

    codespace_boot: float = Field(
        default=300.0,
        description="Max seconds to wait for a Shutdown codespace to boot.",
    )
    ssh_connect: float = Field(
        default=120.0,
        description="Max seconds (with retry) to establish the SSH connection "
        "to a target -- patient for wake-on-LAN / ProxyJump / slow boot.",
    )
    session_start: float = Field(
        default=240.0,
        description="Max seconds for the ACP handshake (client start/streams + "
        "initialize) of a freshly spawned session.",
    )
    session_new: float = Field(
        default=1200.0,
        description="Max seconds for the cold ACP session/new call. Distinct "
        "from (and larger than) session_start because a first session/new on a "
        "large workspace loads the workspace + skills/instructions and can far "
        "exceed the fast initialize handshake.",
    )
    command: float = Field(
        default=1800.0,
        description="Max seconds to wait for a single turn/command to complete.",
    )
    session_host_ready: float = Field(
        default=90.0,
        description="Max seconds to wait for a freshly launched LOCAL Session "
        "Host process to bind its loopback port and write its state file "
        "(port + child_pid). Distinct from session_start/session_new (which "
        "bound the ACP handshake AFTER the host is up): this bounds the host "
        "process's own cold start -- python interpreter spin-up + agent_bridge "
        "import + child spawn. A heavy or elevated launch (e.g. a base_repo "
        "singleton whose enlistment launch cmd is slow, or an elevated "
        "sub-daemon host cold-started under AV real-time scanning) can exceed a "
        "tight 30s budget, which previously surfaced as a spurious "
        "LAUNCH_ACP/new_session internal error. Raise this in config.yaml if a "
        "local host still times out on a very slow box. Also bounds remote "
        "credential-relay admission and reconnect readiness, including each "
        "fresh SSH probe's transport establishment; the relay ping itself "
        "retains its separate three-second response limit.",
    )


class RetentionConfig(BaseModel):
    """Garbage-collection policy for completed/disconnected sessions.

    agent-bridge's ``sessions.db`` is a *relay log* of cross-agent turns and
    events -- it is **not** the canonical Copilot session history (that lives
    in each target machine's ``~/.copilot/session-state`` and is archived
    separately by the session-sync flow). GC therefore only prunes the
    bridge's own metadata for **terminal** sessions older than the retention
    window; live sessions are never touched. The default 7-day window also
    gives session-sync time to archive before the relay copy is reclaimed.
    """

    enabled: bool = True
    max_age_hours: float = Field(
        default=168.0,
        description="Prune terminal sessions whose last update is older than "
        "this many hours (default 7 days).",
    )
    statuses: list[str] = Field(
        default_factory=lambda: ["ended", "failed", "stopped"],
        description="Terminal session states eligible for GC. Live states "
        "(created/starting/running/idle) are never pruned.",
    )
    vacuum: bool = Field(
        default=True,
        description="Compact (VACUUM) the DB after pruning so freed pages are "
        "returned to the filesystem -- SQLite never shrinks the file otherwise.",
    )
    vacuum_min_free_mb: float = Field(
        default=128.0,
        description="Only VACUUM when at least this many MB of freelist "
        "(reclaimable) pages exist, to avoid churn on a healthy DB.",
    )
    sweep_interval_hours: float = Field(
        default=12.0,
        description="Hours between background GC sweeps while the daemon runs. "
        "0 disables periodic sweeps (startup + manual `gc` only).",
    )


class TopologyProfile(BaseModel):
    """A topology profile pointing to external config files."""

    machines_yaml: str | None = None
    agents_config: str | None = None
    source_repo: str | None = Field(
        default=None,
        description="Stable source repository captured by adoption; a configuration "
        "locator, not an execution-space identity.",
    )
    # System-wide spawn defaults applied to every **derived** agent in this
    # profile (the topology roster synthesized from machines.yaml). Derived agents
    # otherwise carry no copilot args, so the model target lived, redundantly, on
    # each hand-authored acp-agents.json entry. Setting it once here lets the
    # derived roster be the single source of the machine lanes while still spawning
    # with the intended model/args. Empty by default (no behavior change); an
    # explicit agents_config entry still wins and can override per agent.
    default_copilot_args: list[str] = Field(default_factory=list)
    default_env: dict[str, str] = Field(default_factory=dict)


class RepoBridgeConfig(BaseModel):
    """In-repo agent-bridge config.

    A repo that a topology profile derives its roster from can carry its own
    agent-bridge settings *in the repo*, so they travel with the code to every
    machine that syncs it -- rather than being pinned in each machine's local
    ``~/.agent-bridge/config.yaml``. The canonical path is
    ``<repo>/.copilot-extensions/agent-bridge/config.yaml`` with legacy
    ``<repo>/.agent-bridge/config.yaml`` fallback. An explicit marketplace
    overlay can live under
    ``<repo>/.copilot-extensions/agent-bridge/marketplaces/<marketplace-id>/config.yaml``.
    Currently the multi-machine system spawn defaults
    (``default_copilot_args`` / ``default_env``): the repo declares the model
    target once, and every machine's derived roster inherits it on sync. Extra
    keys are ignored so the file can grow without breaking older daemons.
    """

    model_config = {"extra": "ignore"}

    default_copilot_args: list[str] = Field(default_factory=list)
    default_env: dict[str, str] = Field(default_factory=dict)
    remote_acp_bindings: dict[str, RemoteAcpBinding] = Field(default_factory=dict)
    session_modes: SessionModes = Field(default_factory=SessionModes)
    acp_defaults: AcpDefaults = Field(default_factory=AcpDefaults)


class ServiceConfig(ExecutionSpaceConfigFields):
    """Root config loaded from ~/.agent-bridge/config.yaml."""
    # Unknown keys are ignored (pydantic default, pinned explicitly): a config
    # written by an OLDER build carrying a since-removed field -- notably the
    # retired ``session_host_enabled`` toggle (dotfiles#1478) -- loads cleanly as
    # the current always-on shape and the stale key is dropped on the next write.
    model_config = {"extra": "ignore", "hide_input_in_errors": True}

    # Schema version marker for the config-migrate framework. A real field (not
    # an ignored extra) so it round-trips through model_dump / save_config. Keep
    # in sync with agent_bridge.config_migrations.CONFIG_VERSION.
    schema_version: int = 2
    windows_scheduled_task: Literal["preserve", "enabled", "absent"] = "preserve"
    session_modes: SessionModes = Field(default_factory=SessionModes)
    acp_defaults: AcpDefaults = Field(default_factory=AcpDefaults)
    remote_acp: dict[str, RemoteAcpTarget] = Field(default_factory=dict)
    remote_acp_bindings: dict[str, RemoteAcpBinding] = Field(default_factory=dict)
    remote_acp_auth_sources: dict[str, RemoteAuthApproval] = Field(default_factory=dict)
    consumer_telemetry_harnesses: dict[str, str] | None = Field(
        default=None,
        description="Trusted local harness roots keyed by admitted caller_id. "
        "Null preserves explicitly unbound legacy telemetry. An object enables "
        "bound selection; callers absent from it export nothing.",
    )

    # Port 0 is the "unset" sentinel: the daemon binds an OS-assigned ephemeral
    # port and advertises it via active.json (dotfiles #694 -- no fixed 9280/9281
    # reservation). A positive value pins a fixed port (config- or --port-set);
    # clients still fall back to default_port() when no routing table exists.
    port: int = 0
    bind: str = "127.0.0.1"
    db_path: str = Field(
        default_factory=lambda: str(effective_config_dir() / "sessions.db")
    )
    log_level: str = "info"
    topologies: dict[str, TopologyProfile] = Field(default_factory=dict)
    context_thresholds: ContextThresholds = Field(default_factory=ContextThresholds)
    auto_handoff: AutoHandoffPolicy = Field(default_factory=AutoHandoffPolicy)
    timeouts: PhasedTimeouts = Field(default_factory=PhasedTimeouts)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    worktree_discovery_interval: float = Field(
        default=0,
        description="Seconds between periodic worktree discovery sweeps. "
        "0 disables periodic crawling (on-demand only).")
    agent_roster_cache_interval: float = Field(
        default=60.0, ge=1.0, allow_inf_nan=False,
        description="Agent-roster cache rescan interval while the roster has "
        "readers (Phase 3b), seconds (floor 1.0).")
    agent_roster_cache_idle_interval: float = Field(
        default=300.0, ge=0.0, allow_inf_nan=False,
        description="Agent-roster cache rescan interval once no reader has "
        "asked for the roster for 5 minutes, seconds. A value not above "
        "agent_roster_cache_interval disables idle backoff.")
    idle_shutdown_seconds: int = Field(
        default=0,
        description="If > 0, the daemon exits after this many seconds with no "
        "active sessions. Used by the elevated sub-daemon so it does not linger "
        "once no host needs it; the persistent task restarts it headlessly. "
        "0 disables (the primary daemon stays up indefinitely).",
    )
    enable_credential_relay: bool = Field(
        default=True,
        description="If True, this daemon starts the shared credential relay "
        "(loopback port 9857) during startup. The primary daemon owns the relay; "
        "the elevated sub-daemon seeds this False so it never re-binds (and thus "
        "never evicts) the primary's relay -- local elevated agents reuse the "
        "primary's relay on the same host.",
    )
    session_host_stale_reap_seconds: int = Field(
        default=0,
        description="Version-mux sprawl bound (Phase 4, #1765). When > 0, a "
        "Session Host whose wire protocol this build no longer speaks (a rare "
        "breaking host-layer change) and whose child never idles is force-reaped "
        "once it has outlived this many seconds, so an immortal session cannot "
        "pin an old on-disk install forever. A stranded host whose child has "
        "already stopped is always reaped regardless. 0 disables the age bound "
        "(the default -- such a host then strands until its child's own stop).",
    )
    graceful_cancel_settle_seconds: int = Field(
        default=45,
        description="Redeploy graceful-cancel settle budget (Session-Host mode). "
        "On drain/shutdown the daemon assertively-but-nicely cancels in-flight "
        "turns (ACP session/cancel) instead of killing or blocking on them, then "
        "waits up to this many seconds for the cancelled turns to reach their own "
        "stop (capturing final streamed messages) before stopping. Mid-turn "
        "sessions are flagged to receive a 'Resume' nudge once the restarted "
        "frontend reattaches. Only consulted when cancel_turns_on_redeploy is "
        "set; the default detach-only redeploy neither cancels nor settles.",
    )
    cancel_turns_on_redeploy: bool = Field(
        default=False,
        description="Whether a frontend redeploy/cutover/shutdown cancels the "
        "remote agent's in-flight turn (dotfiles#1661). Default False = the "
        "invariant: a frontend restart is a transport event, NOT an explicit "
        "host cancel, so in-flight turns are left running on their Session Host "
        "(which buffers frames -- 'tmux for the agent') and the restarted "
        "frontend reattaches and continues the SAME turn with no gap. Cancelling "
        "the remote task is reserved for explicit host actions (interrupt_turn / "
        "an explicit stop). Set True only to restore the legacy "
        "cancel-then-Resume redeploy behavior.",
    )
    idle_reap_ttl_seconds: int = Field(
        default=600,
        description="Idle-session reaper TTL (#1826, ownership inversion). When "
        "> 0, a session that is IDLE (the agent reached its own stop, not "
        "mid-turn), has ZERO active subscribers (no SSE stream / front watching "
        "it), and has been idle-and-unwatched for at least this many seconds is "
        "STOPPED -- freeing its Copilot child while preserving state for resume "
        "(a fresh child + load_session replay). This lets the back-end own "
        "session process lifetime by connection + state, so a front (Neuron "
        "Forge) need only connect/disconnect and never reaps for resource "
        "reasons. Never touches a running/mid-turn session (goal 1) nor one with "
        "a live subscriber or active background sub-agents. Complementary to "
        "session_host_stale_reap_seconds (which bounds a never-idle stranded "
        "old-version host). Default 600s: armed by default so an idle Session "
        "Host child can't leak indefinitely if a consumer crashes/forgets to "
        "DELETE its session -- the natural complement to always-on Session "
        "Hosts. 0 disables.",
    )
    idle_reap_sweep_seconds: int = Field(
        default=120,
        description="How often the idle-session reaper sweep runs, in seconds "
        "(#1826). Clamped to a 30s floor. Only meaningful when "
        "idle_reap_ttl_seconds > 0.",
    )
    session_host_unexpected_reap_seconds: int = Field(
        default=60,
        description="Session-host self-reap grace after an UNEXPECTED disconnect "
        "(#51). A Session Host continuously learns whether its child is REAPABLE "
        "(its turn completed with no active background sub-agents) via the "
        "front's STATUS beat. When the front is lost: a GRACEFUL detach (the "
        "front sent DETACH, e.g. a clean stop / drain / redeploy) reaps a "
        "reapable child promptly; an UNEXPECTED drop (a bare socket EOF -- a daemon "
        "crash or network loss) instead waits this many seconds before the host "
        "self-reaps the idle child, so a quick reattach still wins. A non-reapable "
        "(mid-turn / active background work) child is never self-reaped -- it "
        "stays alive so a reattach resumes it. The STOPPED session remains "
        "resumable from disk + worktree (fresh child + load_session replay), so "
        "freeing the idle child loses nothing; it only reclaims memory much "
        "sooner than the daemon-side idle_reap_ttl_seconds backstop. This applies "
        "to a Session Host on the legacy lifetime policy; a local Host on the "
        "``acp`` policy never self-reaps -- the bridge owns its lifetime (a stop "
        "with reap_host, and the idle_reap_ttl_seconds backstop for a legacy "
        "dormant STOPPED session). 0 disables "
        "the unexpected-grace timer (the graceful fast path still acts).",
    )
    session_host_active_reap_seconds: int = Field(
        default=1800,
        description="Bounded keep-alive for an ACTIVE (mid-turn / active "
        "background-work) child after an UNEXPECTED disconnect (#145). The "
        "unexpected-grace above only frees an already-idle child; a still-active "
        "child is otherwise held until its own stop. When > 0, a detached Session "
        "Host holds a mid-turn front-less child for this many seconds so a "
        "reconnecting front (laptop wake, tunnel re-established, SSH re-attached) "
        "can resume the in-flight turn/tool call, and only after the window "
        "elapses with no reattach does the host let the child go. The session "
        "stays resumable (fresh child + load_session replay), so letting go loses "
        "no persisted work. Default 1800s (30 min): a severed connection during a "
        "long build/tool call keeps the task alive for half an hour to give the "
        "client a chance to reconnect and recover control. A reattach cancels the "
        "timer. 0 disables (legacy: an active child lives indefinitely).",
    )
    live_stall_interrupt_after_s: int = Field(
        default=900,
        description="Live-stall interrupt threshold (#2427, Phase 5). When > 0, "
        "the staleness watchdog interrupts a RUNNING session that is liveness "
        "'stalled' (its ACP transport is up but no frame has flowed for "
        "_STALL_AFTER_S = 180s) AND still has a live in-daemon prompt task "
        "(_prompt_task) once its silence (now - last_output_at) exceeds this many "
        "seconds. The interrupt is a graceful ACP session/cancel (interrupt_turn, "
        "#899), never a task-cancel or child kill: the in-flight send_prompt "
        "returns/raises, the runner settles the session to IDLE with a terminal "
        "session_state_changed, and consumers converge instead of watching a "
        "frozen 'Responding...' forever. This is the live-stall case the Sub-B "
        "watchdog (reconcile_wedged_running) otherwise leaves untouched because a "
        "live prompt task looks like a real turn. Deliberately DISTINCT from and "
        "much larger than the 180s stall threshold, because a legitimately long "
        "tool call also shows a live task + 'stalled' liveness -- the long "
        "threshold plus the graceful (non-killing) cancel are what make aborting "
        "acceptable. Set conservatively; 0 disables the live-stall interrupt "
        "entirely (the runner-less resync path is unaffected).",
    )
    federated_endpoint: str | None = Field(
        default=None,
        description="Optional shorthand URL pointing this daemon at a federated hub.",
    )
    federation: FederationSpokeConfig | None = Field(
        default=None,
        description="Optional spoke-side federation settings (inactive when unset).",
    )
    hub: FederationHubConfig | None = Field(
        default=None,
        description="Optional zero-agent federated hub mode configuration.",
    )
    decision_router: DecisionRouterConfig = Field(
        default_factory=DecisionRouterConfig,
        description="Lazy-started resident decision-model prompt router configuration.",
    )

    @model_validator(mode="after")
    def _normalize_federation_shorthand(self) -> ServiceConfig:
        if self.federated_endpoint:
            shorthand_cfg = FederationSpokeConfig(endpoint=self.federated_endpoint)
            if self.federation is None:
                self.federation = shorthand_cfg
            elif not self.federation.endpoint:
                self.federation = FederationSpokeConfig.model_validate(
                    {**self.federation.model_dump(), "endpoint": shorthand_cfg.endpoint}
                )
            elif self.federation.endpoint != shorthand_cfg.endpoint:
                raise ValueError(
                    "Conflicting federated_endpoint and federation.endpoint values"
                )
            # Keep federation.endpoint as the sole persisted source so saving
            # and reloading never leaves a stale duplicate shorthand behind.
            self.federated_endpoint = None
        return self
