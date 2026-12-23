"""Explicit version for the agent-bridge **HTTP wire contract** (dotfiles #632).

Plugin payloads update independently, so a client and the daemon it calls are
routinely at **different versions**. This module gives the HTTP surface an
explicit, advertised protocol version — distinct from the package
``__version__`` (a build stamp, not a contract) and from the ACP /
session-host ``PROTOCOL_VERSION``\\s (different transports) — so a client can
**gate a version-introduced capability on the daemon's advertised support**
instead of blind-sending a request an older daemon would ignore or reject. This
is the forward-compat half of the *version-skew-tolerant-contracts* invariant
(``visions/plugin-services`` → *interoperate-across-version-skew*).

Rules for evolving the contract:

- **Bump ``HTTP_PROTOCOL_VERSION``** when the HTTP surface gains a capability a
  client may need to *detect* (a new endpoint, a new request field with server
  behavior, a new response field a client depends on). Additive, tolerant-reader
  changes (a new optional field an old client simply ignores) do **not** require
  a bump — but bumping lets a newer client *know* the capability is present.
- **Raise ``HTTP_PROTOCOL_MIN_SUPPORTED``** only on a genuinely **breaking**
  change, and only after a deprecation window — it declares the oldest client
  contract this daemon still serves. It should move rarely.

The daemon advertises both on ``/health``; ``BridgeClient`` reads them (see
``daemon_protocol`` / ``daemon_supports``).
"""

from __future__ import annotations

# First version that exposes the harness-owned relay interruption capability.
RELAY_INTERRUPT_PROTOCOL_VERSION = 2

# First version that exposes the harness-only failed ACP handshake start fault.
FAILED_ACP_HANDSHAKE_PROTOCOL_VERSION = 3
FAILED_ACP_HANDSHAKE_FAULT = "failed-acp-handshake"

# First version that exposes target-scoped container recreation for parity.
CONTAINER_RECREATE_PROTOCOL_VERSION = 4
CONTAINER_RECREATE_FAULT = "container-recreate"

# First version whose machine list/detail responses expose static topology
# descriptions and capability breadcrumbs.
MACHINE_METADATA_PROTOCOL_VERSION = 5

# First version that exposes bounded delegated-result snapshots and opaque
# cursor-neutral result positions.
RESULT_SNAPSHOT_PROTOCOL_VERSION = 6

# First version that projects represented interactive sessions through the
# bounded result snapshot shape.
REPRESENTED_RESULT_SNAPSHOT_PROTOCOL_VERSION = 7

# First version that reports provider-target refresh failures consistently
# across direct session and worktree resume surfaces.
PROVIDER_TARGET_REFRESH_PROTOCOL_VERSION = 8

# First version that projects completed ACP turns as at rest on read surfaces.
AT_REST_PROJECTION_PROTOCOL_VERSION = 9

# First version that exposes cursor-neutral attention evaluation and waits.
ATTENTION_WAIT_PROTOCOL_VERSION = 10

# First version that exposes authenticated remote Bridge carrier operations.
REMOTE_OPERATIONS_PROTOCOL_VERSION = 11

# Carrier-backed mutating remote commands (create, stop/end, and live delivery).
REMOTE_COMMANDS_PROTOCOL_VERSION = 14

# First version that atomically ends a session only while it remains idle.
CONDITIONAL_IDLE_END_PROTOCOL_VERSION = 12

# First version that exposes one aggregate SSE connection for a caller's set of
# remote carrier subscriptions.
REMOTE_EVENT_MULTIPLEX_PROTOCOL_VERSION = 13

# First version that exposes GET /api/v1/dispatch-tasks/{id}/session --
# resolving an agent-dispatch task reference to its associated bridge session
# (agent-dispatch-session-worktree-history Phase 2, resolve-by-any-origin-
# reference).
DISPATCH_TASK_SESSION_PROTOCOL_VERSION = 15

# Generation 16: POST /api/v1/sessions no longer honors a "reclaim" request
# field (agent-bridge-cold-resume Phase 3, #6744) -- create's own session-
# lifecycle head-guard bypass was removed; the sole take-over primitive left
# is POST /worktrees/{id}/resume?reclaim=true. No new capability constant is
# exported for this (nothing to *gain*-detect) -- the generation bump alone
# signals the behavior change to a version-aware client.

# First version that exposes a bare (non-worktree-scoped) session transcript
# route -- GET /api/v1/sessions/{id}/transcript -- letting a solo session
# (one with no worktree_id) retire a direct archival-provider dependency in
# favor of agent-bridge's own cold-store fallback (a downstream consumer's
# session-worktree-archive-linkout Phase 2d follow-up).
BARE_SESSION_TRANSCRIPT_PROTOCOL_VERSION = 17

# First version whose remote fleet-carrier session.create request honors an
# optional copilot_args field (a charter-overlay --agent <charter> pass
# -through, mirroring BridgeClient.start_session's own copilot_args). Lets a
# newer agent-dispatch caller detect the capability and refuse cleanly rather
# than silently losing a requested charter against an older daemon.
REMOTE_SESSION_COPILOT_ARGS_PROTOCOL_VERSION = 18

# First version that exposes a represented live session's mode change
# (``POST /live-sessions/{id}/mode``) and its extension-side control poll
# (``/controls``, ``/controls/ack``). A caller gates ``/mode`` on it rather than
# posting to an older daemon that would 404.
LIVE_SESSION_MODE_PROTOCOL_VERSION = 19

# First version whose CLI-mode reservation release route honors
# ``unclaimed_only=true`` atomically in the DELETE predicate. A caller gates on
# it rather than sending the parameter to an older daemon that would ignore it
# and delete an already-claimed reservation.
CLI_MODE_UNCLAIMED_RELEASE_PROTOCOL_VERSION = 20

# First version that forwards a retired live-session id (a resume renamed the
# session) to its current registration: messages, controls, events and result
# tokens sent through the old handle reach the resumed session. A caller holding
# a pre-rename handle gates on it; an older daemon rejects the old id instead.
LIVE_SESSION_ALIAS_PROTOCOL_VERSION = 21

# First version whose GET /api/v1/agents honors the ``force_refresh`` and
# ``require_complete`` query parameters (pivot-streaming-transport Phase 3b:
# the agent-roster daemon-side background cache). Both are real request
# parameters with server behavior -- not an additive, tolerant-reader
# response field -- so a caller gates sending either on this rather than
# blind-sending them to an older daemon, which would silently ignore an
# unrecognized ``require_complete=true`` and still return its own old-shape
# response (harmless: the new client degrades to treating that ``200`` the
# same way it always has). Reverse skew (an old CLI never sending either
# parameter, talking to a new cached daemon) needs no gate at all -- the
# cache's own opportunistic single-flight refresh on any incomplete/
# uninitialized/stale namespace still fires for a plain, unparameterized GET.
AGENT_ROSTER_CACHE_PROTOCOL_VERSION = 22

# First version whose ``GET /api/v1/sessions/{id}/events`` honors
# ``before=<seq>&limit=<n>`` backward paging as a JSON response. A caller gates
# on it rather than sending ``before`` to an older daemon that would ignore it
# and open an SSE stream instead.
EVENTS_BEFORE_PAGING_PROTOCOL_VERSION = 23

# First version whose ``POST /api/v1/sessions`` records an optional
# ``caller_session_id`` (the creating Copilot session's id) on the new session
# and echoes it in the create response. A caller gates sending it on this
# rather than blind-sending it to an older daemon that would silently ignore it
# and lose the attribution; against an older daemon the client omits the field
# and warns once.
CALLER_SESSION_ID_PROTOCOL_VERSION = 24

# First version whose prompt submit (``POST /api/v1/sessions/{id}/turns``)
# names the session that took the prompt (``session_id``: a successor after a
# prompt-triggered handoff) and honors ``no_resume``: the prompt is never
# handed off, resumed or respawned for, so a stopped session refuses with 409
# (re-checked at turn start). A cooperative ``stop --grace`` depends on it, so
# against an older daemon it refuses rather than risk undoing a racing stop.
COOPERATIVE_STOP_PROTOCOL_VERSION = 25

# First version whose Session Host spawns on a CodeSpace (a fresh start, or a
# respawn on resume) ask the host's registered launch policy first
# (``agent-codespaces launch-check``). A host that registers a policy checks
# for it, since an older resident daemon launches without asking.
CODESPACE_LAUNCH_POLICY_PROTOCOL_VERSION = 26

# Current HTTP wire-contract version this build speaks -- bumped alongside the
# constant just above it.
TARGET_PREFERENCES_PROTOCOL_VERSION = 27

# First version whose ``POST /worktrees/{id}/resume`` honors ``strict=true``
# (the identity-preserving no-fresh-fallback contract, copilot-extensions#5699):
# a missing bridge session record or a failed resume each refuse (409) instead
# of silently starting a brand-new replacement conversation. This is a real
# behaviorful request parameter, not an additive/tolerant-reader field -- an
# older daemon simply ignores an unrecognized ``strict`` query parameter and
# falls through to its own pre-existing fresh-session-fallback behavior,
# silently defeating the exact history-loss guarantee this flag promises. A
# caller gates sending ``strict=true`` on this rather than risk that silent
# downgrade against an older, independently-installed daemon.
STRICT_RESUME_PROTOCOL_VERSION = 28

# First version that serves ``GET /api/v1/sessions/{ref}/attention/current``:
# a session's current attention reason, never a wait, for an owned session and
# for a represented (registered interactive) one. ``agent-bridge attention``
# gates on it and reports ``unsupported`` against an older daemon rather than
# sending a request it would 404 on.
CURRENT_ATTENTION_PROTOCOL_VERSION = 29

# Current HTTP wire-contract version this build speaks -- bumped alongside the
# constant just above it.
ACQUISITION_RETIREMENT_REVALIDATION_PROTOCOL_VERSION = 31
ACQUISITION_RETIREMENT_RECOVERY_PROTOCOL_VERSION = 32
NATIVE_BOUND_PROMPT_PROTOCOL_VERSION = 33
# Owner-qualified acquisition checks persisted project/path and the exact
# ground record. Older daemons must not silently ignore those safety facts.
ACQUISITION_WORKSPACE_PROTOCOL_VERSION = 34
# Keyed standalone allocation/embodiment has its own non-fallback endpoint.
WORKSPACE_CREATION_PROTOCOL_VERSION = 34
# Qualified machine/project/worktree resolution and remote waited peer replies.
QUALIFIED_LIVE_PEER_PROTOCOL_VERSION = 35
# Explicit no-worktree native creation for an exact provider-exec instance.
PROVIDER_CREATION_PROTOCOL_VERSION = 36
WORKTREE_RENDER_CACHE_PROTOCOL_VERSION = 37
# Configured remote ACP targets and live-token-qualified structured answers.
REMOTE_ACP_PROTOCOL_VERSION = 38
LIVE_MESSAGE_RECEIPT_PROTOCOL_VERSION = 39
# Ordinary worktree resume derives the exact native head in either execution mode.
WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION = 40
# Direct endpoint targets and inert plugin contributions with scoped source binding.
REMOTE_ACP_TARGETS_PROTOCOL_VERSION = 41
# Each current-attention reason names its boundary: ``since`` and the opaque
# attention ``position`` (``null`` without one). Below this the keys are absent,
# so a reader can tell an unsupported daemon from one that has no boundary.
ATTENTION_BOUNDARY_PROTOCOL_VERSION = 42
# Managed remote ownership is independent of the attention boundary capability.
REMOTE_ACP_OWNERSHIP_PROTOCOL_VERSION = 43
PLUGIN_READINESS_PROTOCOL_VERSION = 44
KEYED_NATIVE_PROMPT_PROTOCOL_VERSION = 45
STARTUP_PROGRESS_PROTOCOL_VERSION = 46
NEGOTIATED_DRAIN_PROTOCOL_VERSION = 47
RETAINED_INBOX_PROTOCOL_VERSION = 48
# Ordinary message ingress associates and recovers keyed retained admissions.
# HTTP 48 exposes the transport only, not this producer guarantee.
RETAINED_INBOX_PRODUCER_PROTOCOL_VERSION = 49
# Original handoff recovery observations are available without reenrollment.
RETAINED_INBOX_RECOVERY_PROTOCOL_VERSION = 50
# Standard native sends retain an idempotency receipt across exact-context resume.
NATIVE_SEND_IDEMPOTENCY_PROTOCOL_VERSION = 51
# Optional read-only receipt observation, advertised by the running daemon.
NATIVE_SEND_RECEIPT_CAPABILITY = "native_send_receipt"
NATIVE_SEND_RECEIPT_CAPABILITY_VERSION = 1
NATIVE_SEND_NO_RESUME_CAPABILITY = "native_send_no_resume"
NATIVE_SEND_NO_RESUME_CAPABILITY_VERSION = 1
# First version that exposes the independently negotiated passive owner-membership feed.
OWNER_MEMBERSHIP_PROTOCOL_VERSION = 52
PORTABLE_MUX_CAPABILITY = "portable_mux"
READONLY_PLUGIN_CONTROLS_CAPABILITY = "readonly_plugin_controls"
PORTABLE_INBOX_CAPABILITY = "portable_inbox"
SUBTREE_TARGETING_CAPABILITY = "subtree_targeting"
SUBTREE_TARGETING_CAPABILITY_VERSION = 1
# First version whose keyed workspace creation retains ``no_pair`` as immutable
# request data and passes ``--no-pair`` to Agent Worktrees.
KEYED_WORKSPACE_NO_PAIR_PROTOCOL_VERSION = 53
HTTP_PROTOCOL_VERSION = 53

# Oldest client HTTP-contract version this daemon still serves (the low end of
# the supported range). Only ever raised after a deprecation window.
HTTP_PROTOCOL_MIN_SUPPORTED = 1

# Sentinel for a daemon whose ``/health`` predates protocol advertisement (any
# build older than this feature): it reports no version, so a reader treats it as
# ``UNVERSIONED`` and gates every versioned capability **off** rather than
# assuming support.
UNVERSIONED = 0
