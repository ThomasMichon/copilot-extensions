# Agent Bridge -- Architecture

For an automated job, start with [Bridge in the task lifecycle](../../../docs/agent-lifecycle/bridge.md).
The [review snapshots](../../../docs/agent-lifecycle/review-snapshots.md) show
the Bridge control ID, native conversation ID and first turn separately.

## Service Design

Payload-local foreground commands retain the installation-context and completed
generation resolver, then admit that exact interpreter through the shared
prepared-only UV selector before application entry. Missing UV, selector or
finite capture support refuses with setup guidance and existing command-error
evidence; it does not acquire prerequisites or enter first-use provisioning.
Passive observation and configuration-only telemetry keep their no-provision
policy. Readiness retains isolated, no-bytecode execution, and ordinary
commands retain argv, native stdin, PowerShell object input, streams and exit
status. This command admission does not select a new generation or change the
separate service-launch and installer owners.

Agent Bridge runs as a persistent HTTP service on a loopback port. By default
it binds an **OS-assigned ephemeral** port and advertises the actual port
through its routing table (`active.json`), so nothing well-known is reserved
(dotfiles #694); clients discover it (`agent-bridge status` prints it). It
manages agent conversations across multiple Copilot CLI sessions,
spawning agent subprocesses locally or via SSH.

Managed authoring launch and cold resume honor
[repository-owned hosting eligibility](repository-hosting.md). Fresh caller and
receiver checks are independent of discovery, existing custody and source-only
access; opaque provider/relay protocols currently refuse before launch.

```
Copilot CLI sessions (multiple)
  |
  |  HTTP (loopback, discovered port)
  v
+--------------------------------------------+
|  agent-bridge (persistent, one per machine) |
|  +--------------------------------------+  |
|  |  Session Manager                     |  |
|  |  - Lifecycle (start/stop/resume/end) |  |
|  |  - Turn tracking + event log         |  |
|  |  - SQLite persistence (WAL mode)     |  |
|  +--------------------------------------+  |
|  |  Transport Layer                     |  |
|  |  - Local stdio spawn                 |  |
|  |  - SSH spawn (remote machines)       |  |
|  +--------------------------------------+  |
+--------------------------------------------+
```

### Key Components

| Module | File | Purpose |
|--------|------|---------|
| FastAPI app | `app.py` | HTTP server, routing, auth middleware |
| Session manager | `session_manager.py` | Session lifecycle, turn tracking |
| Recovery dormancy | `session_recovery_dormancy.py` | Explicit-stop dormancy, reconnect backoff, idle auto-dormancy (mixin) |
| Transport | `transport.py` | Local + SSH subprocess spawning |
| SSH carrier | `carrier.py` + vendored `ssh-manager` | One bounded, reconnecting framed stdio carrier per normalized SSH connection identity |
| ACP agent | `acp_agent.py` | Upstream ACP agent interface (stdio mode) |
| ACP client | `acp_client.py` | Downstream ACP client (subprocess comms) |
| Current ACP waiters | `acp_current_requests.py` + `session_current_requests.py` | Bounded, read-only callback/Future occurrences bound to the initialized producer, process and admitted session, optionally projected on the existing semantic observer |
| Preference authority | `session_preferences.py` | Optional execution-bound preference receipts and selected-state restoration; [contract and limits](session-preferences.md) |
| Sub-agent tracking | `acp_subagents.py` | Background-task detection and sub-agent attribution from Copilot's raw session-event feed |
| Events | `events.py` | SSE event log with durable IDs; content-free session, conversation, and tool-call telemetry reduction. Owned and represented sources are labeled; represented turn completion supplies its terminal idle boundary. |
| Config | `config.py` | Config loading, topology management |
| Client | `client.py` | HTTP client for CLI commands |
| Single-instance guard | `singleton.py` | OS-level lock: one daemon per config dir |
| Elevated sub-daemon | `elevated.py` | Windows admin sub-daemon launcher (ephemeral loopback port, discovered via its routing table) |
| CLI | `__main__.py` | Command-line interface |

The [strict local acquisition boundary](session-acquisition.md) exposes
protocol-30 task-bound CLI/ACP acquisition, native identity verification and
durable retry reconciliation. Local dispatch launch callers use it; remote/
fleet migration and native integration proof remain in the Phase 6 effort.

Protocol-36 provider-instance creation is a separate, explicit native-only
composition on the existing keyed sessions endpoint. `provider_creation.py`
retains the exact ready provider-exec target, launch intent and native result
in `provider_embodiments`, using the existing OS executor lease. It creates no
worktree and sends no prompt. Lost acknowledgement or restart can replay only
the retained session; missing or changed native history refuses rather than
repeating `session/new`. Ordinary local workspace creation and task acquisition
keep their existing owner and authority checks.

### Workspace command ownership

Local managed-project transport resolves new or retained workspaces through the
same owner execution boundary as acquisition and handoff checks. Same-cell
installations validate the Worktrees peer and invoke its canonical resolver;
legacy installations use the installed owner's completed-runtime resolver.
Bridge never treats its own `AGENT_RT_ROOT` as a sibling runtime, adds a sibling
package to its interpreter, or injects a sibling source directory on `PYTHONPATH`.
The owner receives the exact project/worktree and caller ownership metadata.
An unavailable or refused owner fails managed launch before a worker starts.
Zero-turn cleanup likewise addresses only the session's exact worktree through
that boundary using `cleanup --worktree-id <id> --automatic --include-unused`.
The owner rechecks dispatch provenance under its record lock: pending/retrying
allocations remain for owner conclusion, and concluded managed worktrees retain
their managed-GC route. An older owner that does not support automatic mode
refuses cleanup; bridge never retries without the protection.

An existing-checkout CodeSpace command target is a separate provider-owned
workspace, not a request to allocate a local managed worktree. Its spawn spec
and persisted resume target retain the provider command and remote workspace
without requiring Worktrees. CodeSpace claim, launch-policy, provenance and
session-ownership checks still apply; standalone routing does not waive them.

The contained `test_transport_owner_boundary` subprocess proof can additionally
exercise the real Worktrees cleanup harness by setting
`COPILOT_EXTENSIONS_WORKTREE_OWNER_TEST_PYTHON` to an independently prepared
Worktrees test interpreter. That optional lane runs the production bridge
zero-turn callback against the owner's actual parser, record locks and cleanup
decision. Pending/retrying and ordinary-unused cases intercept every removal;
neither plugin is imported into its sibling's interpreter.

## Single-Instance Guard

At most **one daemon may run per config dir + port**. On startup (`_cmd_start` in
`__main__.py`), before binding any port, the daemon takes an OS-level
**exclusive, non-blocking** lock (`singleton.py`). A second `agent-bridge start`
on the same port refuses cleanly and exits instead of spawning a duplicate
daemon -- duplicate daemons otherwise accumulate as zombies that re-bind the
service/relay ports and defeat restarts.

The lock is an OS byte-range lock (`fcntl.flock` on POSIX,
`msvcrt.locking` on Windows), so the kernel **releases it automatically when the
holder dies** (graceful exit, crash, kill, or power loss) -- there is never a
stale lock to detect or reclaim. It is keyed on the **config dir** and, for
callers that opt in, the **port**: the lock file is `<config_dir>/agent-bridge.lock`
by default, or `<config_dir>/agent-bridge.<port>.lock` when a port is supplied.
Port-keying lets an **active and a passive daemon coexist on one config dir**
(shared db/auth, different ports) during a [zero-downtime cutover](#zero-downtime-redeploy),
while two starts on the *same* port still collide. The primary daemon
(`~/.agent-bridge`) and the Windows elevated sub-daemon (`~/.agent-bridge/elevated`)
also have distinct config dirs, so each gets its own single instance.

## Command environment

PowerShell payload and management commands select `AGENT_RT_ROOT` only for
runtime resolution and the dispatched bridge child. They restore the caller's
previous value (including absence) when resolution or dispatch returns or
fails, so a later sibling command does not inherit the bridge's runtime owner.

## Credential Relay

Agent-bridge owns and hosts the shared credential relay during its FastAPI
lifespan (`app.py`). It builds a `credential_relay.RelayBuilder` and lets
optional provider plugins contribute sources/policy through `relay-profile`
CLI seams (`agent_registry.py` -> `register_credential_sources`). That process
boundary is the primary path: sibling runtimes keep ownership of their own
binstubs and venvs, and a sibling fix reaches the bridge without vendoring the
sibling into the bridge venv. A legacy in-process `register_relay` import remains
only as a degrade-safe fallback.

HTTP credential sources also register through this production path. An enabled,
attributed schema-v1 native provider opts in with `http_credentials_version: 1`;
its `relay-profile` advertises source IDs and scoped-field support. The bridge
derives provider-qualified references and calls the same provider command's
finite `http-credential <id> get` operation only after exact service approval.
Request fields use stdin and credentials use captured stdout, never argv or
bridge persistence. HTTP-only registration needs no relay TCP listener.
Listener-disabled daemons populate the same process-local HTTP source registry
without contributing or binding legacy TCP-relay profiles.
The source protocol and refusal rules are in [remote ACP](remote-acp.md).

If no provider contributes any sources, the relay is disabled and the bridge
still starts. If sources exist, the relay binds the provider-requested port
(`0` means an OS-assigned loopback port) or the relay library's default fallback,
then publishes the live port through `relay_state` so transports discover the
actual endpoint.

For SSH-spawned agents, the transport layer reads per-machine
`auth.hooks` from `machines.yaml` and converts them into SSH reverse port
forwards plus environment variable exports. This makes the local relay
available inside remote agent sessions without separate relay setup.

Stopped trusted-container sessions have a stricter resume boundary. The bridge
re-resolves the provider target, replaces any surviving reverse-forward against
the current live relay port, and verifies the container-side loopback listener
before ACP readiness or prompt delivery. A relay-enabled resume fails explicitly
when that readiness cannot be proven; fleets with relay disabled skip the gate.
This resume contract is separate from broader relay port-stability policy.

Session-Host sessions carry the relay's reverse-forward on a dedicated,
self-healing supervisor (`ssh_manager.SupervisedRelayForward`) owned per
session. That ownership ends with the session: the bridge stops a session's
relay supervisors -- and their whole SSH process tree, including a
`gh codespace ssh` ProxyCommand -- when the session is marked failed, ends, or
is explicitly stopped (a redeploy detach keeps it for the surviving turn, and a
later resume re-supervises it from the durable endpoint). A CodeSpace relay's
supervisor also checks the CodeSpace's state through the GitHub API before any
reconnect: it retires instead of reconnecting when the CodeSpace is stopped,
and backs off without connecting while it is in a transitional state (e.g.
starting or shutting down), so a relay never re-wakes a CodeSpace that was
stopped on purpose yet still recovers across a restart.

Teardown terminates a live SSH root together with its process tree on every
platform. A ProxyCommand child that has already outlived its root is swept only
where ownership can be proven safely: on Linux (with pidfds) by a
per-supervisor environment token, and on Windows by the registered ProxyCommand
owner. On other POSIX platforms such a stdio ProxyCommand is left to exit on
its own when its closed pipes reach EOF; it is never re-spawned, because the
retired supervisor does not reconnect.

The relay speaks the git credential protocol over TCP and supports the standard
`get`/`fill`, `store`/`approve`, and `erase`/`reject` shapes plus token actions
such as `get-github-token`, `get-azure-token`, and `get-access-token`; provider
profiles decide which sources and token gates are enabled.

**Single owner of the credential relay.** Only the **primary** daemon hosts the relay. The
Windows elevated sub-daemon sets `enable_credential_relay: false` in its seeded
config (`elevated.py` -> `_seed_config`), so it never re-binds -- and thus never
evicts -- the primary's relay; local elevated agents reuse the primary's relay on
the same host. The `enable_credential_relay` config flag (default `true`) gates
relay startup in the `app.py` lifespan.

## HTTP contract compatibility

The HTTP client selects the highest shared contract from its own supported range
and the running daemon's `/health` advertisement, then checks the operation's
feature floor. Package-release equality is not required. Negative, inverted or
disjoint numeric ranges cannot authorize a versioned operation.

The existing per-attempt request fence rechecks both range endpoints and required
capabilities before sending, including after a definite connection refusal or
peer replacement. A disjoint range produces a 426 response naming both ranges
without sending that attempt; an ambiguous prior mutation is never replayed.
Unversioned peers retain the documented legacy baseline, not assumed support for
versioned features. This implements the existing
[version-skew-safe contract pattern](../../../docs/patterns/service-contract-evolution.md)
without adding a handshake, changing wire generations or completing the separate
durable/session-pinning programme.

## Persistent SSH Carrier Foundation

Agent Bridge owns a persistent SSH carrier pool through the same
`ssh-manager.ConnectionManager` that owns ordinary SSH connections. A carrier
is keyed by the complete normalized SSH connection identity, not a display
alias, and opens exactly one long-lived `agent-bridge carrier --stdio` process
through `open_stdio_channel`. This gives native Windows and POSIX hosts the same
application-level multiplexing contract without depending on ControlMaster.

The versioned protocol uses bounded, length-prefixed frames for hello, request,
response, event, heartbeat, cancellation, and error envelopes. It supports
concurrent request IDs and replayable subscriptions, detects heartbeat and
subscription staleness, reconnects with bounded backoff, bounds output queues,
retires after an idle interval with no logical clients, and closes stdin before
reaping the SSH process tree.

The operation contract proxies exact session status, session-or-worktree live
resolution, cursor-based events, session create/stop/end, and represented live
message delivery. The remote carrier endpoint authenticates to its host-local
Bridge through the existing discovered HTTP endpoint and bearer-token flow,
then calls the same session, live-message, event, and cursor authorities used by
direct clients. Mutating requests are version-gated separately from the original
read/event contract and return structured results instead of CLI preambles. It
does not import Agent Dispatch, copy session state, or maintain a second event
log.

A controlled remote subscription requires a stable `caller_id`; no
anonymous/default cursor is used for it (read-only observers are described
under remote interactive ACP sessions). Actual event IDs, names, payloads, and
timestamps are forwarded unchanged. The local proxy acknowledges the hosting
Bridge only after its own authenticated API/CLI consumer accepts delivery, so a
carrier reconnect reopens from the durable hosting cursor. A replacement local
daemon can do the same after zero-downtime cutover. Event-log rebuilds persist a
per-caller invalidation marker, while continuity changes and non-contiguous
event IDs terminate the stream with an explicit `bridge_control` /
`full_reconcile` signal rather than an empty result. Unsupported operation
versions are rejected before a remote HTTP request or subscription is opened.
An aggregate `POST /api/v1/remote/events` surface accepts a bounded set of exact
host/session/caller identities and returns one SSE connection. Each logical
subscription retains its own hosting cursor and carrier lease, while events and
control signals carry their subscription identity in the envelope. Replacing
the set means replacing this one local stream; it never creates one local HTTP
connection per observed session. Carrier heartbeats and tool-progress envelopes
become SSE comments so ongoing remote activity keeps the aggregate connection
and its local consumer healthy without creating reconciliation wakes.
Agent Dispatch uses the authenticated local remote-operation API for fleet
create, status/activity, end, worktree resolution, and queued prompt delivery.
A raw SSH Bridge command remains only when the local daemon or required HTTP
generation is absent; a carrier operation failure never starts parallel direct
outreach.

## HTTP API

All endpoints require `Authorization: Bearer <token>` (except `/health`).
The token is generated on first run and stored in `~/.agent-bridge/auth.yaml`.

### Worktree discovery

`GET /api/v1/targets` combines managed sessions, registered Hosts, live CLI
registrations and discovered worktrees. Listing a workspace does not start
Copilot or create a session row. [Target inventory](target-inventory.md)
describes the separate metadata import and its current caller coverage.

`GET /api/v1/worktrees?render=true` (HTTP protocol 37) reads Agent Bridge's
published in-memory projection of Worktree Manager's existing list/DB/cache
owner. It does not run a foreground fleet crawl, SSH, Git, session-history
scan, or mux probe. Cold and stale reads schedule one owned refresh and return
promptly; the rendering target is under two wall seconds including
serialization. Existing group/row and in-memory Bridge session linkage shapes
are preserved. Unversioned cold requests still await the first unclassified
crawl, preserving old clients' inventory semantics. Ordinary non-render
listings, including the target inventory behind `agent-bridge list`, also
schedule that same owned refresh when a source is stale or failed, without
waiting for it. They share its single-flight holder, freshness window and
retry spacing below, so repeated listings never start overlapping source
reads. Restored (captured) caches never schedule one.

The additive `discovery` envelope distinguishes freshness (`fresh`, `stale`,
`unknown`, `unavailable`), completeness (`complete`, `incomplete`, `unknown`),
warming and pending refreshes. It carries projection epoch/generation and
per-source generation, age and bounded diagnostic codes. Valid complete empty
inventories replace prior rows; failed, malformed, incomplete or incompatible
source reads retain their last good rows without erasing healthy peers.
When a source includes `worktrees-reporting-context-v1` naming in its response,
discovery's descriptive `machine` uses that reporter's current execution name,
not the stored row label or the coordinator's hostname. Explicit unavailable
reporting withdraws the name; an absent envelope keeps the legacy fallback.
Malformed reporting retains the last good source inventory with a diagnostic.
The configured `agent_name`, worktree ID and routing/ownership checks remain
unchanged. This is consumer migration, not durable roster-field removal.
Freshness expires after 30 seconds or the configured discovery interval,
whichever is greater; automatic failed/stale retries have a 10-second minimum
spacing. Source replacement and shutdown fence late publication. A render
that replaces a source queues one current-epoch cache-allowed warm-up behind
any retired holder or continuation; it needs no second request to populate
the replacement projection, and repeated source changes never overlap reads.

`GET /api/v1/worktrees?refresh=true` joins that same shielded refresh holder
with at most a 10-second caller wall wait. It requests Worktree Manager's
existing `list --fresh` behavior, bypassing that owner's result cache. If a
cache-allowed warm-up is still running, one retained live-refresh continuation
waits for actual completion before admitting the fresh read; concurrent live
callers join that continuation, never an overlapping native scan. A source
rejecting `--fresh` retains its cached rendering rows and reports
`source-refresh-unsupported`, not a fabricated live success.
Its `refresh` evidence reports
complete/partial/failed, superseded, unavailable or timed-out outcomes and
whether work remains pending. The holder's completion duration and goal result
are separate from a caller's wait. Cancellation, wait expiry and the bounded
shutdown observation never release an unfinished holder. Existing 30-second
native list and 60-second classification execution policies are unchanged;
classification still backfills an unclassified warm-up. No sibling service
becomes mandatory and no new registry, persistent store or resident is added.

`BridgeClient.list_worktrees_for_render()` and `refresh_worktrees()` gate the
controls on `daemon_supports(WORKTREE_RENDER_CACHE_PROTOCOL_VERSION)`. Against
an older daemon, including protocol 36's provider-creation-only capability,
they send only the prior plain request, label missing freshness/completeness
unknown and do not promise prompt rendering or live refresh.
Each native read carries its holder's
captured source epoch into capability-verdict fences; a resolver replacement
before a child starts cannot cache a retired source's option rejection.
External rendering consumers must adopt this versioned opt-in;
their deployment is not implied by the server capability.

Current-roster-v1 source envelopes retain their `projection.observed_at` age.
Advisory/stale availability, non-current projection quality and expired or
invalid observation times cannot replace a source's last good rows or renew
their freshness. A plain `--fresh` projection read is not a live-refresh
acknowledgement: when an explicit refresh (`refresh=true`) receives an
unacknowledged current-roster-v1 envelope, Bridge invokes the producer's
explicit project-refresh operation (`list --json --mux-details --current --refresh`,
`worktrees-project-refresh-v1`) and requires a verified `project_refresh`
receipt matching `projection.generation` and
`1 <= revision <= projection.revision` with `ok: true`. Older residents that
lack `worktrees-project-refresh-v1` or omit `project_refresh` still report
`source-refresh-unsupported` rather than claiming the wall goal was met, while
malformed or mismatched receipts fail closed as `source-malformed`. Legacy
direct enumeration still uses its existing `--fresh` bypass. Passive
`inventory_only` sources stay on `list --json --passive` during `refresh=true`
so healthy passive inventory updates ordinary evidence without waking a
resident or poisoning completeness.

Multi-source discovery crawls bound in-flight source reads per crawl
(`MAX_CRAWL_CONCURRENCY = 4`). Fleet and local-only crawls share a slot for
each configured source. The slot spans the source read and its fallbacks,
not the entire fleet batch, so unrelated slow sources do not delay local
reads. Queued work holds no fan-out permit while waiting on its source slot
and rechecks shutdown and publication epoch before starting.

Each source also applies wall-overrun circuit admission (`ReaderAdmission`,
separate from the cutover snapshot wire schema).
Only actual native execution timeouts (`worktree_owner_timeout`) count as wall
overruns; generic errors and cancellation do not. Two consecutive native
overruns open a 60-second admission cooldown during which the source fails fast
with `source-circuit-open` without launching a native read, preserves its last
good rows, and does not trigger 10-second `needs_refresh()` retry churn on
healthy peers. After 60 seconds, one bounded recovery probe is admitted; only a
non-degraded native read closes the circuit, while a failed or passive-fallback
probe reopens the full 60-second cooldown. Exact-ID worktree probes and native
execution timeouts remain unchanged.

On Windows, passive Worktrees inventory uses the existing caller-owned
process boundary. Discovery and archived inventory share one slot per local
project. Returning rows or a native timeout requires confirmed settlement
of the original Job and its captured streams; cancelling a caller cannot
release the worker early. Archived reads of one project queue within the
request's existing shared deadline before taking a fan-out permit.
Unconfirmed cleanup suppresses replacement and
completed-cache capture. A later read can retry cleanup of the same retained
receipt, without launching a replacement on that attempt. This does not
change POSIX inventory, exact action probes, or termination targets.

### Session Management

```
POST   /api/v1/sessions                  # Start new session
GET    /api/v1/sessions                  # List sessions
GET    /api/v1/sessions/{id}             # Get session info
POST   /api/v1/sessions/{id}/turns       # Submit prompt
GET    /api/v1/sessions/{id}/events      # SSE event stream (resume from cursor); ?before=N&limit=M -> JSON backward page
GET    /api/v1/sessions/{id}/events/range # Random-access read by event id range
GET    /api/v1/sessions/{id}/cursor      # Read caller's delivery cursor
POST   /api/v1/sessions/{id}/cursor      # Ack delivery (advance cursor)
POST   /api/v1/sessions/{id}/stop        # Stop (preserve state)
POST   /api/v1/sessions/{id}/resume      # Resume stopped session
DELETE /api/v1/sessions/{id}             # End (full cleanup)

GET    /api/v1/live-sessions             # Registered live interactive CLI sessions
GET    /api/v1/live-sessions/resolve     # Resolve a session id OR worktree handle -> its live session
GET    /api/v1/live-sessions/{id}        # Fetch one registered live session
POST   /api/v1/live-sessions/{id}/mode   # Switch its agent mode (interactive/plan/autopilot); waits for the outcome
GET    /api/v1/live-sessions/{id}/controls # Extension: claim pending session controls (each returned once)
POST   /api/v1/live-sessions/{id}/controls/ack # Extension: report claimed controls applied or rejected
POST   /api/v1/live-sessions/{id}/events?replay=true # Extension: replay its transcript tail (answers control:replay-history)
GET    /api/v1/dispatch-tasks/{id}/session # Resolve an agent-dispatch task -> the session that worked it (live-then-cold-store, durable attachment history)

GET    /api/v1/remote/{host}/sessions/{id}/status
GET    /api/v1/remote/{host}/live-sessions/{id}
GET    /api/v1/remote/{host}/sessions/{id}/events
POST   /api/v1/remote/events             # Multiplex several remote subscriptions
POST   /api/v1/remote/{host}/sessions/{id}/cursor
GET    /api/v1/remote/{host}/sessions/{id}/cursor          # remote_acp_interactive: read-only cursor
GET    /api/v1/remote/{host}/sessions/{id}/events/range    # Range read, reassembled from frame-bounded chunks
POST   /api/v1/remote/{host}/sessions/{id}/turns           # Direct turn/queue proxy (not retried)
POST   /api/v1/remote/{host}/sessions/{id}/interrupt
GET    /api/v1/remote/{host}/sessions/{id}/queue
DELETE /api/v1/remote/{host}/sessions/{id}/queue[/{queue_id}]
GET    /api/v1/remote/{host}/sessions/{id}/attention/current
POST   /api/v1/remote/{host}/sessions/{id}/ask-user
POST   /api/v1/remote/{host}/sessions/{id}/permission
```

**Remote interactive ACP sessions.** The local daemon advertises the
`remote_acp_interactive` health capability and proxies the routes above over
the SSH carrier as operation version 2 (`session.*` operations in
`remote_acp_interactive.py`); `/status` and `/events` without `caller_id` use
the read-only variants. Mixed versions fail closed before anything is sent: an
older far router answers `501 unsupported_operation`, and the far side gates
each versioned daemon endpoint on its `/health` protocol (`?before=` paging
23, `attention/current` 29, request-scoped `ask-user` 38, turn `no_resume` 25,
turn `expected_native_session_id` 33) with `426`. Page and range responses are
trimmed to one carrier frame (1 MiB) on the far side's worker thread: a page
keeps its newest tail with `has_more: true`; a range asks the far daemon for at
most 1000 events and about one frame of bytes per chunk (`?limit=&max_bytes=`,
answered with `has_more`, so each far row is read once) and returns
`truncated`/`next_start`, which the local
daemon follows (at most 64 chunks) to return the local `{session_id, events}`
shape; the pending queue is chunked the same way into `{session_id, pending}`,
continuing after the last returned item's id (`after_id`) in the far queue's
exact returned order; if that anchor item disappears between chunks the read
fails with `409 queue_changed` (retry); a single
item larger than a frame is `413`.
`?before=` cannot be
combined with `?after=` (`422`), and the default page limit is 200.

Mutating routes (`turns`, `interrupt`, `queue` deletes, `ask-user`,
`permission`) are one framed, non-retried carrier attempt. A request over the
frame limit is refused before sending (`413 carrier_frame_limit_exceeded`); a
timeout or carrier/daemon failure after sending is
`remote_operation_outcome_unknown` (`504`/`503`, `reconnectable: false`), so
inspect remote state before retrying. `POST .../turns` mirrors local
`POST /sessions/{id}/turns` admission (`queue`, `caller_id`, `no_resume`,
`expected_native_session_id`; a native-bound prompt cannot be queued, `409`).
It is not keyed; exactly-once admission uses `POST .../native-prompt` or
`POST .../live-sessions/{id}/messages`.

A read-only `/events` stream (no `caller_id`) is an uncontrolled observer: it
does not own or advance a cursor, so it sends no `X-Agent-Bridge-Cursor`
header, only `X-Agent-Bridge-Continuity`. The far side checks the session and
`continuity_id` and opens the event stream before acknowledging, so a missing
session is a plain `404` (or `409 cursor_invalidated`) rather than a `200`
stream. Each durable event carries its id as the carrier position, so a carrier
reconnect resumes after the last delivered event. On every daemon, opening or
reconnecting the far stream checks continuity through the carrier's `/cursor`
check (`409 cursor_invalidated`); the explicit log-head check
(`409 replay_gap`) runs on far-side reconnect only. Updated
daemons also fence an uninterrupted live stream by that `continuity_id`, so a
live event-log rebuild ends it with `cursor_invalidated`; older pre-change
daemons have only the open/reconnect checks. The
id-less terminal `session_status` is forwarded as `event: session_status` and
ends the stream.

**Session controls.** A mode change (`POST .../mode`, protocol version 19,
`LIVE_SESSION_MODE_PROTOCOL_VERSION`) is queued as a `control:*` row in the
live-message table, but it is never delivered as a prompt: the session's
extension claims it from `/controls` and reports its outcome through
`/controls/ack`, and message and control acks never settle each other's rows.
The claim orders the requester's timeout against the application: at
`wait_timeout` an unclaimed control is withdrawn (`state: withdrawn`, it never
applies later); a claimed one is waited on briefly for its outcome, otherwise
reported `state: in_flight` with `applied: null` (it may still apply). A
control whose requester is gone (older than the longest wait plus that grace)
expires unapplied at the next poll.

**History replay after a restart.** A represented session's event log lives in
the daemon's memory only, while its registration is durable. When a session
registered in an earlier daemon generation has no log in this one, the bridge
queues a `control:replay-history` control on its next registration or ingest
(`live_backfill`), and holds its incoming live events. The extension answers by
posting the tail of the session's own `events.jsonl` to
`POST .../events?replay=true`. The bridge lands the replay first, keeping each
event's own timestamp, then the held events, and the store's event-id dedup
drops the overlap. Accepted replay can initialize an unset turn state and
advance a historical completion timestamp, but it cannot replace current
turn state or progress. If none arrives within 60 s, the held events are released, and a late
replay is ignored because it would land out of order. An extension that
predates the control rejects it.

**Event producer identity.** On a daemon advertising `live_event_producer: 1`
in `/health`, extensions qualify their registration and send its process
identity with live and replayed batches. An older daemon's valid handshake
selects the legacy wire (registration PID/start unchanged, event bodies
contain only `events`). Legacy delivery still represents events but does not
establish producer-fenced turn evidence. An unavailable handshake defers
event delivery without downgrading. An address change requires fresh
selection and registration, not a retry of an attempted POST on another daemon.
Failed reads use a short per-address cooldown. Replay may repeat a failed
health read on the original address before sending;
once a replay POST has been attempted, the extension does not resend it.
If a live POST fails or the bounded queue drops a root tool event, the
extension reports a sticky history gap for that producer. This can invalidate
idle without advancing the SDK clock; it does not resend the lost SDK event.
Only root events with explicit
SDK timestamps provide positive turn evidence for that exact registration.
Untimed signals cannot establish a current state or prove a tool finished.
If the bounded tool census becomes incomplete, the bridge does not claim
idle. Capacity pressure retains evidence for known current producers; it
cannot turn skipped observations into proof of an empty tool census. The
bridge rechecks registration before admitting held batches and
fences the turn write itself. A confirmed same-process rename keeps the SDK
ordering and tool evidence; delayed alias batches can still settle sub-agent
lifecycle without updating the new registration's turn state. Older
extensions without producer identity retain their existing compatibility
behavior.

**Session identity: `session_id` vs `durable_session_id`.** Every session
response also carries `acp_session_id` (the durable Copilot session id) and
`durable_session_id` (`acp_session_id` when known, else the non-durable
`session_id`). Persist or deep-link with `durable_session_id`, never
`session_id` directly -- see the `agent-bridge` skill's *Session identity*
section for the full contract and the incident that motivated it.

**Caller identity: `caller_id` vs `caller_session_id`.** Session rows
(`GET /api/v1/sessions`, `GET /api/v1/sessions/{id}`, the
`GET /api/v1/sessions/{id}/status` dict, and `agent-bridge --json sessions`)
carry two caller fields. `caller_id` is the caller-affinity and
delivery-cursor key -- by default the caller's agent-worktrees worktree
directory, so it names a folder, not a session (empty outside a managed
worktree). `caller_session_id` is the id of the Copilot session that created
the bridge session, captured by the CLI from `COPILOT_AGENT_SESSION_ID` (or
sent as `caller_session_id` on `POST /api/v1/sessions`). It is informational
only (never used for reuse or cursors), recorded only when it is a safe id
(alphanumeric plus `._:@-`, at most 128 chars), `null` otherwise, and carried
forward to handoff successors, worktree restarts, and parity container
recreation. The create response (`POST /api/v1/sessions`) echoes the recorded
value -- for a caller-affinity reuse, the reused session's own value. The
request field is gated on HTTP protocol version 24
(`CALLER_SESSION_ID_PROTOCOL_VERSION`): against an older daemon, which would
silently ignore it, `BridgeClient` omits the field, still creates the session,
and prints one stderr warning per process.

The SSE stream (`/events`) resumes from the caller's last-acked **delivery
cursor** when `after` is omitted and `caller_id` is supplied; pass an explicit
`?after=<id>` for a fixed start point. The cursor advances only via `POST
/cursor` acks (confirmed delivery), never from server-side production -- so an
ungraceful client death never skips output. `/events/range` is the only way to
re-read already-consumed content and never moves the cursor. See
[Streaming & the delivery cursor](../README.md#streaming--the-delivery-cursor)
in the README for the consumer model.

**Backward paging** (protocol version 23,
`EVENTS_BEFORE_PAGING_PROTOCOL_VERSION`): `GET .../events?before=<id>&limit=<n>`
is not a stream. It returns one JSON page
`{session_id, continuity_id, events, has_more}` with
the newest `limit` (default 200, max 1000) events whose id is `< before`, in
ascending id order; page further back with `before=<events[0].id>` until
`has_more` is false. Each page is one atomic snapshot of the session's event
log, so a concurrent resync rebuild can never yield a partial generation.
`continuity_id` names the log generation the ids belong to: pass it back as
`continuity_id=<value>` on the next page, and a resync that rebuilt the log in
between answers 409 `cursor_invalidated` (restart paging from the newest
events) instead of silently skipping or duplicating history. It never moves a
cursor and rejects (422) `after`,
`controlled`, or `transient`. Gate on the protocol version: an older daemon
ignores `before` and opens the SSE stream instead.

**Sub-agent attribution.** The bridge asks the Copilot ACP agent to mirror a
short list of its raw session events (delivered as
`github.com/copilot/sessionEvent` notifications) and uses them to attribute
work done by sub-agents (Copilot's `task` tool). The subscription is
`_meta["github.com/copilot"].events`, sent in `initialize`'s
`clientCapabilities._meta` -- the placement current Copilot CLI honors -- and,
for older agents, also as top-level request `_meta` on `initialize` /
`session/new` / `session/load`. An agent that rejects it as invalid params is
re-initialized without either; one that ignores it simply sends no raw events.
Clients rendering a session timeline can use the resulting events:

- `subagent_started` / `subagent_completed` / `subagent_failed` --
  `agent_id`, `parent_tool_call_id` (the launching `task` tool call),
  `agent_name`, `agent_display_name`, `agent_description`, `model`; completed
  adds `duration_ms`, `total_tool_calls`, `total_tokens`; failed adds `error`,
  `duration_ms`.
- `tool_call_start` / `tool_call_update` gain `agent_id` and
  `parent_tool_call_id` when the call was made by a sub-agent. Main-agent tool
  calls keep their exact previous shape (no keys added).
- `subagent_message` / `subagent_thought` -- `{agent_id, parent_tool_call_id,
  chunk_count}`. Copilot streams every agent's text as untagged
  `agent_message` / `agent_thought` chunks, so attribution is retroactive: this
  event says the last `chunk_count` `agent_message` (or `agent_thought`) events
  before it belong to `agent_id`. Text is never recorded twice.

Attribution is deliberately conservative and best-effort. A text run is
attributed only when the agent's completed raw message equals, exactly, the
concatenation of every chunk streamed since the previous message boundary; when
several agents stream concurrently and interleave, or the agent drops a mirrored
event under backpressure, the run is simply left unattributed (never
mislabelled as another agent's). An agent that ignores the request sends no raw
events and the bridge records exactly what it did before. Set
`AGENT_BRIDGE_SUBAGENT_EVENTS=0` on the daemon to stop requesting the feed.

The `/remote` endpoints are authenticated local proxy surfaces. Clients name a
topology host and exact hosting-Bridge session, never SSH arguments. Each
controlled or multiplexed remote event caller must provide a distinct stable
`caller_id` (a read-only `/events` observer omits it); response headers expose
the accepted cursor and event-log continuity, and cursor acknowledgements carry
that continuity back. `bridge_control` SSE events have no durable event ID and
request full reconciliation after cursor invalidation or a replay gap.
The aggregate endpoint emits `bridge_event` envelopes containing the exact
`host`, `session_id`, `caller_id`, durable `event_id`, event name, continuity,
timestamp, and payload. Any subscription-level gap or carrier failure emits one
identified `bridge_control` envelope so the consumer can run a full
reconciliation pass, acknowledge the identified subscription's authoritative
head and continuity when supplied, and reconnect the whole set from durable
cursors. Initialization-time subscription failures use the same identified SSE
control envelope instead of changing the aggregate response shape.

### Health

```
GET    /health                           # Service health (no auth); includes aggregate ssh_carriers health/counts, never payloads or SSH details
GET    /health?probe=liveness            # Constant liveness body for the serving watchdog; no slot, carrier or writer observation
```

A passive-started instance also reports `sessions_loaded` and, while unloaded,
`sessions_load_reason` in the full `/health` body; readiness never depends on
them. See [Ownership-gated session load](#5-ownership-gated-session-load-passive-instance).

### Admin / Deployment

```
POST   /api/v1/drain                     # Open the drain gate; wait for busy sessions to settle
POST   /api/v1/undrain                   # Release the drain gate (cutover rollback)
POST   /api/v1/shutdown                  # Clean daemon shutdown (releases this generation's session-host claims, then retires its own routing-table entry)
POST   /api/v1/relay/adopt               # Bind/adopt the provider-configured credential relay on this daemon
POST   /api/v1/session-hosts/reattach    # Run the session-host claim + reattach scan on demand; on a passive instance, trigger or join its ownership-gated session load (503 sessions_loading until owned)
POST   /api/v1/gc                        # Prune aged terminal/disconnected sessions
```

These back the zero-downtime redeploy flow -- see
[Zero-Downtime Redeploy](#zero-downtime-redeploy).
The separate [negotiated cold-drain contract](cold-drain.md) covers explicit
incompatible-preservation interruption and same-native reconnect; it does not
satisfy required-graceful rollout.

### Session States

The [hosted-session status](../src/agent_bridge/session_status.py) has eight
names. A fresh object starts as `created`; normal creation first **persists**
`starting`. ACP `session/new` returns the native conversation ID before a user
turn. A ready session is `idle`; an admitted turn moves it to `running` and
settlement normally returns it to `idle`.

| Observation | Interpretation |
|---|---|
| `stopped` | Bridge retains resumable metadata. The Session Host and child may still be alive. Reattaching to a surviving Host does not load the conversation in a new process. |
| `failed` | A lifecycle operation failed. The status alone does not establish that the native process exited. |
| `stopping`, `ended` | `stopping` is declared, not a required intermediate write. A successful end normally removes the control row; it does not settle a Dispatch reservation or remove a checkout. |

Operations enforce their own guards. The [transition diagram and operation table](../../../docs/agent-lifecycle/bridge.md#what-can-happen-to-a-hosted-session)
describe them. Live CLI registration and foreground-turn state are separate
from the hosted-session status.

These runtime states are not the complete caller-facing delegation model.
Logical delegate identity, caller attachment, transport liveness, and
caller-attention reasons are separate axes. Their current mapping and target
semantics are defined in
[Delegated-agent contract](delegation-contract.md).

## ACP Agent Mode

Agent-bridge can also run as a stdio ACP agent (not HTTP):

```bash
agent-bridge agent --agent my-agent
```

This presents agent-bridge as an ACP-compatible agent for chat UIs that
connect via ACP protocol directly. The bridge routes prompts to the named
downstream agent.

The Windows privileged relay retains this existing ACP channel and the
receiver's own target registry. Its optional, versioned launch-context metadata
carries verified controller source authority and explicit request overrides,
without forwarding ambient HOME or account state. The actual local elevated
owner prepares plugins in its allocated checkout before starting a fresh
Session Host. An older receiver or mismatched incumbent is refused before task
delivery, not recreated around. See
[privileged receiver preparation](startup-plugin-readiness.md#privileged-acp-receiver)
for the compatibility, cwd and acceptance boundaries.

## Deployment

### Declared lifecycle tier (per `service-lifecycle-supervision`)

- **Default tier: 2 — scheduled activation**, layered around the tier-1
  user-mode ensure path. `do_start` (POSIX) and `Invoke-Start`-equivalent
  (Windows) both prefer the registered scheduled mechanism but **fall back
  to a direct daemon launch** when it is unavailable or unregistered — the
  scheduled trigger is a convenience, never a prerequisite for `start`/
  `stop`/`update`/session-start readiness.
- **Availability promise:** starts with the user's session; restarts at
  logon; does not survive full logout or start before login (no concrete
  requirement for either has been identified).
- **Windows:** Scheduled Task, `AtLogOn`, 15-second delay, non-elevated.
- **POSIX:** systemd **user** unit (`~/.config/systemd/user/`); no
  requirement for lingering has been identified (the daemon is expected to
  restart at the next logon, not persist across a full logout).
- **macOS:** planned, not yet implemented.
- **No escalation:** no tier-3 (system service) or tier-4
  (container-managed) requirement has been identified for the standalone
  deployment shape.

### Platform-Specific Service Management

Daemon PID observation uses native OS argument vectors and the same exact
Bridge entrypoint parser on every platform. Windows uses the existing native
process-query dependency instead of starting PowerShell/CIM within each short
liveness probe. Missing, inaccessible or unrecognized processes remain negative
observations; process recognition does not replace the serving-health check.
Startup and launch-grace limits are unchanged.

| Platform | Service manager | Install location | Config |
|----------|----------------|-----------------|--------|
| Windows | Scheduled task + PID | `~/.agent-bridge/` | At-logon, 15s delay |
| Linux/WSL | systemd user unit | `~/.agent-bridge/` | `~/.config/systemd/user/` |
| macOS | Planned | -- | -- |

### Installer Actions

| Action | Description |
|--------|-------------|
| `stamp` | Fast first-install path: snapshot the payload and write the self-provisioning binstub; defers venv/service work to first use. |
| `provision` | First-use path invoked by the binstub when no runtime slot exists; equivalent to a full install from the stamped snapshot. When a runtime already exists, it reconciles only the Windows scheduled task without rebuilding the slot or restarting the daemon. A never-ran S4U task automatically enters the self-elevating repair path; routine `update` never rewrites it. |
| `install` | Full deploy: versioned venv slot, package/libs, binstub, service, manifest |
| `update` | Build/verify a new versioned slot, activate it, then use the ordinary cutover owner and confirm serving readiness; failed activation returns failure without a shell stop/start fallback. |
| `start` | Start the service (`--passive` for a cutover spare -- see below) |
| `stop` | Stop the service |
| `status` | Show service status |
| `uninstall` | Remove service (`--remove-config` for config too; `-DryRun`/`--dry-run` previews without changing anything) |

Windows closed-wheel `install` and `update` accept `-NoService` when all four
wheel inputs are supplied. This mode retains normal slot admission, construction,
import health, completion, activation, binstub and manifest publication, but does
not probe or transition a serving predecessor, migrate a legacy service, reconcile a
scheduled task, write/clear a service-update marker, start a daemon or collect old
slots. A same-content runtime is retained without requiring a serving daemon.
The caller owns stopping services beforehand, restoring only those previously
running, and verifying them afterward; installer success is runtime readiness,
not serving readiness. Other actions, partial wheel inputs, source repair,
`-RequireGracefulCutover`, `-NonInteractive` and `-ForceTaskRepair` are refused
before execution. Ordinary standalone install/update behavior is unchanged.

Completed numbered runtime slots are immutable for both `install` and `update`.
Before anything drains, stops, or rebuilds, the installer asks the shared
`versioned_runtime.py check-admission` primitive about `versions/<v>/`: an
already-active slot with the same payload is a no-op, and a completed but
inactive slot with the same payload is activated as-is (no venv recreation,
package reinstall, or provider pruning); a completed slot whose
recorded payload differs (or whose completion evidence cannot be verified) is
refused with a non-zero exit and a "bump the plugin version" message, leaving the
running daemon untouched (there is no `--force` override). An absent or
incomplete slot is built as before, unless the shared primitive refuses to prepare
it (for example, it is the selected runtime or still in use), in which case the
install fails instead of building over it. A refused completion-marker
publication fails the install rather than being ignored. Every mutation of a
newly built slot, including provider pruning, happens before its final health
check, payload verification, completion-marker publication and activation, so
a failure there publishes nothing and (for `update`) rolls back; nothing
rewrites a slot once it is published.

The payload hash compared by admission fingerprints everything the installer
installs into the slot: the plugin's `pyproject.toml` and its declared `README.md`
(embedded in the installed distribution metadata), `src/` and any plugin-local
`libs/`, plus every shared library it installs from outside the plugin directory
(the libraries it installs explicitly, resolved exactly as the build resolves
them, and the transitive `[tool.uv.sources]` path dependencies, e.g.
`../../libs/<lib>` in a checkout). Caches, build artifacts and each library's
own `tests/` are excluded, so building or testing never changes it. The hash is
computed once per transaction, under the install lock and before admission,
and that same value is published in the completion marker and the deploy
manifest. Because the build reads the sources after that point, a build is
followed by a recomputation that only verifies them: if they no longer hash to
the admitted value (an edit landed mid-install), the install fails with a
"sources changed during the build; re-run the install" error and publishes no
completion marker or deploy manifest and activates nothing. `install` leaves
the unpublished slot incomplete for the next build to clean; `update` treats it
as a failed update and rolls back. Because a shared-library edit now counts as a
content change, a completed slot built before this fingerprint covered shared
libraries is refused as different content until the plugin version changes;
the next version bump builds a fresh slot with the current fingerprint.

### Scheduled task: write-once bootstrap (decoupled from the runtime version)

On Windows the auto-start scheduled task is **write-once bootstrap
infrastructure**, deliberately decoupled from the runtime version so routine
updates rarely — in practice never — touch it:

- **The task's action is version-stable.** It launches the stable
  `~/.agent-bridge/start-agent-bridge.ps1` supervisor, which resolves the live
  runtime from the `current-version` marker at boot. A version cutover only
  rewrites the marker (and, if its content changed, the supervisor file) — both
  plain-file writes that need no elevation. The task's action/trigger/principal
  are byte-identical across every deploy.
- **The startup script admits its addressed runtime through prepared UV.**
  Install/update atomically refresh the script and co-deploy the canonical
  PowerShell selector and native captured-process support, including on
  content-current updates with an existing task. The setup-selected UV
  executable is bound independently of Task Scheduler's PATH; ordinary start
  performs no acquisition. Closed-wheel publication honors its explicit
  `-WheelUv` rather than discovering another UV on PATH.
  Current/LKG/newest routing, `-ResolveOnly` and the
  live-PID early return are retained. Selection precedes the cache query and
  worker launch. The exact executable is passed to the selector without changing
  the caller's or worker's PATH.
  The existing `Start-Process` PID, working directory, logs and Bridge
  configuration environment remain authoritative. `-NoService` and task-only
  scheduling/provisioning do not republish the prepared startup binding.
  Task-only registration reuses the retained launcher; a missing launcher
  requires ordinary install/update preparation before registering a task.
- **`update` never rewrites an existing task.** The routine update path calls
  `Ensure-ScheduledTask`, which *creates* the task only when it is **absent**
  (first install / after a manual removal, in the default non-elevated
  interactive AtLogOn mode) and otherwise leaves it **entirely untouched** —
  adopting whatever mode it already has, with zero Task Scheduler writes. This is
  what keeps a routine `update` from needing elevation and from churning or
  breaking a working auto-start (an S4U/boot task can only be modified with
  elevation; a failed rewrite used to purge a healthy task).
- **Mode changes and repair are explicit and elevation-aware.** Switching
  interactive ⇄ headless S4U, or repairing a broken/never-ran task, happens only
  when an operator runs the self-elevating **`scripts/repair-scheduled-task.ps1`**
  (it raises its own UAC prompt, removes the stale task, and registers the clean
  interactive task — reusing the existing action verbatim, and deliberately *not*
  starting an elevated daemon) or `install.ps1 provision` — which invokes that
  repair automatically for a never-ran S4U task and otherwise performs ordinary
  task reconciliation without touching the runtime or daemon. This never happens
  silently during a version update. If a routine step ever does need such a
  change it leaves the existing task intact and prints the one command to run.
- **Meanwhile the daemon self-heals** regardless of the task: any daemon-touching
  CLI command boots a down daemon on demand (persistence-correct detached
  spawn), and `service`/restart fall back to a direct spawn when a task can't be
  run on demand. So auto-start-at-logon is a convenience, not a dependency.

### Deploy Manifest

Legacy/default installs write `~/.agent-bridge/deploy-manifest.json`. When an
explicit valid installation context is active, agent-bridge instead keeps its
deploy manifest, `sessions.db`, routing table, host index, provider registry,
relay-port record, logs, and service identities under the selected installation
root. Cross-cell discovery rejects foreign standard `providers.d` roots, while
legacy execution with no installation context remains machine-global.

The installer writes `deploy-manifest.json` tracking:
- Schema version, installer type (plugin vs legacy)
- Source commit, branch, timestamp
- Plugin directory path

### Restart Behavior and What Survives

The current process model uses a **Session Host** for owned ACP sessions. The
Session Host is the stable process that owns the `copilot --acp` child and its
stdio pipes; the agent-bridge daemon is a frontend that attaches to the host over
a reattachable loopback protocol. The canonical Host lives in the independent
`agent-remote-driver` application; Bridge's `session_host/` modules are bounded
compatibility and startup-custody adapters. New keyed local launches execute a
retained core archive under a physical interpreter, not Bridge's venv. Their
launch-scoped admission channel asks the original Bridge owner to revalidate
the operation immediately before child creation; it does not import the
Bridge journal into the core. On Windows the host breaks
away from the daemon's job; on POSIX it runs in its own session, so a daemon
restart does not inherently close the child's pipes.

The legacy version-1 Session Host connection reads and validates the complete
`ATTACH` cursor and configured connect nonce before displacing its current
frontend or changing reap timers, detach state or the acknowledgement cursor.
An incomplete connection leaves the current frontend serving; a refused
connection closes only itself. A validated replacement still takes over the
single frontend and receives replay after its supplied cursor. This ordering
does not change the separate private-ticket attachment protocol.

New core ACP Hosts keep the same framing but refuse a competing controller.
An older cursor, including Bridge's cold cursor-zero bootstrap, resumes the
retained suffix without restoring already-trimmed history; future cursors
refuse. These Hosts do not interpret a legacy reapable boolean or detach as
automatic retirement. They retain the child until explicit stop or child exit;
structured pending-work-aware idle retirement remains unavailable. Retained
legacy receiving adapters keep their prior lifetime/replacement behavior.
Fresh remote creation also selects the current compact core, verifies its
runtime `--support-json` declaration before helper provisioning or child
launch, and explicitly requests headless native ACP with ACP lifetime.
The isolated archive supplies its own policy/dependency closure; the remote
guest does not need an installed coordination suite. Retained-host recovery
does not replace an old host to adopt these new-creation semantics.
The app's optional ACP WS endpoint is a separate access adapter to this Host,
not the transport Bridge uses internally or a replacement for durable TCP ACKs.

- **Idle / stopped sessions survive transparently.** Session metadata, turns,
  events, and host connection data are persisted to SQLite/host state. On startup
  (for a passive cutover instance, once it owns session maintenance)
  the daemon reattaches to compatible surviving Session Hosts; otherwise it can
  lazily resume from persisted Copilot state. An explicit `stop` marks the
  session dormant so startup/heartbeat recovery leaves it alone until an
  explicit `resume`/`send` re-arms it.
- **Background CodeSpace recovery does not wake unavailable venues.** Before
  reattaching a disconnected CodeSpace session, the heartbeat reads the exact
  target's state through the GitHub API, once per CodeSpace per pass. It honors
  explicitly pinned credentials; otherwise an inaccessible target is retried
  under the other authenticated GitHub accounts. All lookup commands share a
  30-second budget. Unavailable or unverifiable venues remain untouched; a later
  Available result permits recovery. Healthy attached sessions need no check.
- **Background reconnect is bounded.** Heartbeat-driven reconnect retries back
  off exponentially up to five minutes. An idle, unwatched session that keeps
  failing background recovery is parked dormant instead of hammering an
  unreachable target forever; an explicit `resume` or later `send` wakes it.
- **An idle daemon's heartbeat stays in memory.** The heartbeat still ticks
  every 15 seconds so reattach and wedge reconciliation keep their latency for
  any active work. When no session is RUNNING, holds a client, or has a retained
  non-terminal Session Host record, its maintenance steps are provable no-ops,
  so the tick skips them along with their governance rechecks. Owned cold
  recovery then repeats every 60 seconds after its last full pass instead of on
  every tick; the transition that makes cold recovery ready still runs a pass
  immediately. While idle, retrying a retained outage (a refused resume, or one
  whose background recovery was just re-enabled) therefore waits up to 60
  seconds rather than 15.
- **Active turns are preserved across frontend restarts when the Session Host
  survives.** A streaming `send`/`read`/`wait` reconnects through the routing
  table and resumes from the caller's acked delivery cursor. If a host is
  incompatible with the newly deployed frontend, version-mux leaves a live child
  stranded until it reaches its own stop rather than killing it mid-turn.
- **Drain is still the safe cutover boundary.** The installer-driven cutover
  opens the drain gate on the old daemon so no new work enters it, then retires
  it once busy sessions have settled (or force proceeds when explicitly told to).
- **Destructive recovery is executable and target-scoped.**
  `agent-bridge parity <container:...|codespace:...> --fault
  frontend-restart-hostindex-loss` stops the local frontend, removes only the
  harness-created session's local HostIndex row, restarts the frontend, and
  requires recovery from the far-side authority record to preserve the same
  Session Host PID, ACP child PID, and ACP session id through a second turn. The
  mode is explicit and refuses to run while another managed session is active.
  The companion `--fault relay-interruption` mode requires the auth probe,
  interrupts only that idle parity session's supervised credential-relay
  process, waits for the same owner handle to establish a replacement process,
  rejects duplicate ownership, and reruns the boolean-only credential consumers
  before the final continuity turn. The `--fault failed-acp-handshake` mode
  substitutes a deterministic JSON-RPC handshake rejection for one harness-only
  remote launch, then requires identity-checked Host/child death, removal of the
  far-side authority record, provider launch cleanup, local forward/relay/index/
  lock cleanup, and durable session removal before a normal launch may reacquire
  the same target. Inconclusive remote or ownership cleanup is fail-closed: the
  failed session and target ownership remain in place to block a duplicate.
  The container-only `--fault container-recreate` mode asks the provider to
  remove exactly the identity-checked trusted container instance and recreate
  its deterministic target name. The bridge transfers the existing target lock
  to the replacement launch without an unlocked window, treats the confirmed
  instance change as authoritative death of the old Host, and retires the old
  session/index/forward/relay only after the replacement reaches idle with a
  fresh Host, child, and ACP session. Provider, authority, or replacement-launch
  uncertainty keeps a durable failed owner and refuses a duplicate.

## Zero-Downtime Redeploy

A redeploy no longer has to hard-kill live work or strand clients on a dead
port. Three cooperating pieces make this work; all are **OS-agnostic and
app-level** (systemd and Windows Scheduled Tasks share almost no lifecycle
surface, so the drain/handoff logic does not live in the service manager). This
is the plugin's implementation of the repo-level
[`graceful-daemon-cutover`](../../../docs/patterns/graceful-daemon-cutover.md)
pattern.

### 1. Routing table (`<config_dir>/active.json`)

Clients resolve the daemon endpoint through a **routing table**
(`~/.agent-bridge/active.json`) instead of a static port, so a redeploy can
stand up a new daemon on a fresh port, flip the table atomically, and retire the
old daemon -- with no client ever dialing a dead port (`routing.py`).

- Records an `active` and (during an overlap) a `previous` endpoint, each with a
  monotonic `generation` counter. Writes are atomic (tmp + `os.replace`), so a
  concurrent reader never sees a torn file.
- **Backward compatible / self-healing.** When the table is absent the caller
  falls back to the static `config.yaml` port, so the table is inert until a
  daemon publishes itself. A reader that finds the `active` endpoint dead heals
  to `previous`, then to the config fallback (bounded by a 0.25s listener
  probe).
- A normal `start` self-publishes the table once it is listening; a
  `start --passive` instance stays **silent** (no self-route, no credential
  relay) until the cutover orchestrator promotes it.
- **Why a table, not a front proxy:** a proxy holding a stable port ships in the
  same plugin payload, so updating *it* reintroduces the very downtime it was
  meant to remove (and would need socket hand-off between proxy generations --
  the hardest-on-Windows part of a supervisor split). The table has no
  long-lived process to update: it is a file, re-read naturally by every
  short-lived CLI invocation.

### 2. Drain (the busy-oracle wait)

`agent-bridge drain [--timeout SECONDS] [--force]` (HTTP `POST /api/v1/drain`)
opens the **drain gate** -- the daemon immediately refuses *new* sessions and
*new* turns (`DaemonDrainingError`) -- then blocks until no session is **busy**,
bounded by `--timeout`. Busy is the dev57 **busy oracle**: a session that is
actively streaming a turn (RUNNING) **or** hosting active background sub-agents
(`has_active_background_tasks`). `--force` proceeds past the timeout, accepting
that the laggards are interrupted. `agent-bridge undrain` (`POST /api/v1/undrain`)
releases the gate (used by cutover rollback).

**Teardown is never gated by the drain flag.** `stop`/`end` on a session stay
permitted while draining -- teardown is exactly the operation the drain waits
for, so gating it would self-deadlock a redeploy (the operator could not clear
the very sessions blocking the drain). The gate blocks only *new* work
(create/turn).

**Drain observability + bounded lifetime.** Opening and releasing the gate are
logged with a `source`/`reason`, and `/health` exposes a `drain` block (`since`,
`held_s`, `reason`, `source`, `auto_release_at`) whenever `draining` is true, so
a stuck drain is visible to monitoring without grepping logs. A drain has a
**bounded lifetime**: a watchdog WARNs on an interval while the gate is open and
**auto-releases** it after `SessionManager.DRAIN_AUTO_RELEASE_S` (default 900s)
if no cutover ever retires the daemon -- so an aborted cutover (or a diagnosis
session that is itself 503'd by the gate it is investigating) self-heals instead
of returning 503 forever.

### 3. Active/passive cutover (internal seam -- `agent-bridge deploy`, not an operator command)

> **Deploy via the normal plugin update flow, not this seam.** To ship an
> agent-bridge build, refresh the plugin payload (`copilot plugin update
> agent-bridge`) and let the plugin's own installer reconcile cut the daemon over
> (`scripts/install.sh update`, run by the host's plugin-update integration or the
> plugin's sessionStart hook). `agent-bridge deploy` is an **internal** cutover
> seam the installer drives; running it by hand is **not** a recommended operator
> mechanism. It stays exposed only for installer internals, `--recover`, and
> `--reconcile-writer` (`--dry-run` / `-n` supported for read-only preview).
>
> Note the normal flow must reliably (a) restart the running daemon into the new
> version -- `copilot plugin update` refreshes the payload but does not itself
> restart the daemon -- and (b) key the plugin version off `plugin.json` (a
> `pyproject.toml`-only bump does not advance the marketplace catalog). Keep the
> two version fields in lockstep.

`agent-bridge deploy [--drain-timeout SECONDS] [--force]` is an internal seam
the installer invokes during `update`/activation when a live daemon exists. It
runs a reversible cutover (`zdd.cutover.CutoverOrchestrator`):

Ordinary deployment first takes native cutover authority, reconciles a dead
active row to its live serving fallback, and only then captures the exact
predecessor. That authority is borrowed by the orchestrator through publication
and retirement; a dead advertised endpoint cannot hide the actual serving peer.
A previous row without an active native owner never falls back to legacy drain
or shutdown. Its original endpoint is reported as unconfirmed cleanup, and
post-cutover Host reattachment is withheld without native predecessor-exit proof.

1. pick a free port and spawn the new daemon `--passive` (no self-route, no
   relay);
2. wait until it is healthy;
3. **flip the routing table** -> new `active`, old demoted to `previous`;
4. verify the incoming daemon again, independently of predecessor drain;
5. **-- commit point --** attempt bounded central-only retirement: observe
   self-retirement for five seconds, then terminate only the
   identity-pinned predecessor if it is still the exact demoted central owner.
   The route lease serializes the final check and force signal with publication.
   Successor health is checked again after the wait, under that lease before
   the signal. Incoming readiness loss remains a failure rather than a successful
   cleanup result.
   No Session Host, session child, transport descendant or process group is
   targeted. The separate required-graceful path's `POST /api/v1/shutdown` releases this generation's
   session-host claims and `clear_if_owner`s only its own route entry -- see
   [Session-host generation handoff](#4-session-host-generation-handoff-claimreleaserecover)
   below);
6. Ask the new daemon to adopt the shared credential relay, and
   request its session-host claim scan (`POST /api/v1/session-hosts/reattach`)
   now that the old generation is confirmed gone. On the new daemon this
   triggers or joins the same ownership-gated session load its heartbeat runs
   (see [Ownership-gated session load](#5-ownership-gated-session-load-passive-instance)),
   so the load happens even when this request fails. The optional scan request has
   a five-second client timeout and no automatic retry; an unknown later server
   completion does not block or replay the central cutover.

No unfenced HTTP shutdown is sent to the predecessor: such a request could stop
a reselected active daemon or complete after its client times out. The only
forced signal is identity-pinned and serialized with routing publication.
Unconfirmed predecessor cleanup is reported separately from successful incoming
readiness; it does not restore the incumbent or trigger a legacy process-tree
reap. Missing native identity, changed routing or unsupported native pinning
leaves cleanup unconfirmed rather than falling back to numeric-PID signaling.

The read-only `deploy --reconcile-serving --probe-serving --probe-native-owner`
check distinguishes a current serving worker from one owned by the selected
Linux user service. It requires the enrolled unit definition, the worker's exact
MainPID and cgroup, a stable native invocation and authenticated access to the
same literal loopback endpoint. It checks that the worker holds the unique TCP
listener and that the listener does not change during the proof. A detached
worker can be healthy and current while this check refuses. It does not start
the selected service, move connections, drain
the incumbent or verify consumer continuity. JSON reports consumer continuity
as `unverified` even when native ownership is verified.
Explicit required-graceful/serving reconciliation and conditional repair keep
their existing graceful-only contracts; they do not opt into this fallback.
Ordinary no-drain deployment explicitly disables writer-owned reconciliation
without weakening exact-predecessor fencing. Its recovery witness records that
no predecessor drain was requested, so an interrupted deploy can use normal
`--recover`/retry without an unavailable writer-recovery handler or an unfenced
undrain request. The legacy `old` control target is null and exact observation
is retained separately, so a prior recovery reader also cannot undrain the
untouched peer. Stateful and conditional recovery defaults remain unchanged.

The selected installed-generation startup uses the same exact-central fallback
after a one-second self-retirement observation instead of waiting indefinitely.
Once exit is confirmed, it adopts the singleton credential relay before joining
even the initial Host recovery task, so a slow remote Host does not defer the
relay bind. If the single bounded control attempt is unconfirmed, the existing
post-publication task retains native exit observation without another control
attempt or an incoming readiness gate. A later exit reaches the same
ownership-checked relay-adoption path; route reselection cancels that continuation.
Neither path restarts or reloads the surviving sessions.

Relay activation snapshots the frontend's exact active route before credential
source preparation. After that awaited work, the native routing lease revalidates
the same owner and spans listener activation plus relay-port publication.
Reselection or shutdown discards the prepared activation; failed publication
closes the newly started listener before releasing the lease. Source discovery
does not hold the routing lease.

Activation uses strict relay-port publication. If the write fails, Bridge stops
the new listener without changing the in-process port or retrying the write.
Legacy publication callers retain best-effort mode.

Bridge starts this listener with port reclamation disabled. An occupied fixed
port remains unavailable; relay startup cannot evict an unconfirmed predecessor
or its descendants as a side effect of binding. Bridge retries address-in-use
errors without holding the routing lock between attempts. If the port remains
occupied, one background task on the active frontend retries with a delay of up
to five seconds between attempts. Each attempt checks the same routing
generation; a replacement frontend does not inherit the task. Before
promotion, passive readiness still registers provider-backed HTTP credential
sources and defers only the TCP listener. A passive frontend can recover the
relay after promotion and predecessor exit even if no adoption request arrives.

While an expected relay is unavailable, `/health` reports
`credential_relay_expected` and `credential_relay_error`, and status reports
degraded adoption even if the serving version matches. Deploy and installed
source startup briefly wait for recovery. If the relay is still unavailable,
they exit nonzero without rolling back an already-serving frontend. Disabled
relays and relays with no credential sources do not report degradation.

Any failure **before** the commit point rolls back: re-publish the old endpoint
as active, undrain the old daemon, and terminate the freshly spawned passive. If
the route was already flipped and the old daemon is gone, the orchestrator
**commits forward** to the healthy new daemon rather than strand clients. The
[single-instance guard](#single-instance-guard) is **port-keyed** so an active
and a passive daemon can coexist on one config dir during the overlap (two starts
on the *same* port still collide). A process-wide `zdd.cutover_lock.CutoverLock`
additionally serializes the whole sequence against a second concurrent
invocation (two operators, or a `restart` racing an installer-driven `deploy`);
contention waits (bounded) rather than refusing outright, so a legitimate
back-to-back trigger still succeeds once the first cutover completes.

**Durable breadcrumb + stale-cutover recovery.** The orchestrator runs in the
short-lived `agent-bridge deploy` process, separate from the daemons it drives.
It writes a durable **breadcrumb** (`<config_dir>/cutover.json`) *before* it
touches the old daemon's drain gate and advances its state at each phase
(`started` -> `flipped` -> `draining` -> `committed`/`rolled_back`), clearing it
on a clean cutover. If the deploy process dies mid-cutover, the breadcrumb is
left in a non-terminal state -- an attributable trace tying a drained survivor
to the cutover that drained it. `agent-bridge deploy` heals such a stale
breadcrumb on its next run (undraining the stranded survivor); `agent-bridge
deploy --recover` runs *only* that heal and exits. Combined with the drain
watchdog (#1757), a stranded survivor self-heals even if no deploy is re-run.

### 4. Session-host generation handoff (claim/release/recover)

The routing table's `active.json` cutover above swaps the *daemon*; each
session's own **Session Host** child (`HostIndex`, `<config_dir>/hosts/
index.json`) survives that swap independently and needs its own handoff so
the new daemon adopts it rather than respawning it or racing the old daemon
over it:

- Each process computes a **generation id** once at startup
  (`zdd.claims.generation_id(version, pid)`), never persisted or reused
  across a restart. A newly-spawned host is registered with this
  generation's ownership already stamped -- it never looks "unclaimed" to
  another generation while this one is actively driving it.
- **A passive cutover instance never reattaches while it is passive.**
  Reattaching means ATTACHing to the Session Host's socket, and the host's own
  connection handler unconditionally displaces whatever front already holds
  it -- so a still-passive daemon reattaching would disconnect the truly
  active old generation before any cutover gate ever ran. The startup
  reattach scan (`reattach_session_hosts()`) therefore runs at startup only
  for a normally-starting (non-passive) daemon; a passive instance runs the
  same claim/reattach scan as part of its
  [ownership-gated session load](#5-ownership-gated-session-load-passive-instance),
  once the routing table names it active and the old generation has exited.
- **Claim** -- `reattach_session_hosts()` calls `HostIndex.claim(session_id,
  generation=...)` for every live record before adopting it: a record still
  claimed by a *live* other generation is left alone (not stolen); one whose
  owning generation is provably dead is claimed silently (no live handshake
  needed).
- **Release** -- `POST /api/v1/shutdown` releases every claim the exiting
  generation holds (`HostIndex.release_all`), only once a server handle to
  actually shut down exists, before triggering the clean exit -- the
  outgoing generation's own initiative, never blocking on the new
  generation. It first cancels and waits for any in-flight passive session
  load, so a load's reattach cannot claim a Host after the release.
- **Trigger** -- whichever comes first runs the newly-active daemon's
  claim+reattach scan, through one shared single-flight load: its heartbeat
  observing ownership, or `agent-bridge deploy` calling
  `POST /api/v1/session-hosts/reattach` once the old generation is
  *confirmed* exited. The endpoint waits for that load and returns the
  number of sessions reattached.
- `HostIndex`'s own mutating methods (`register`/`claim`/`release_all`/...)
  hold a short-lived cross-process file lock and **reload the latest
  on-disk state before applying a change** -- the old and new generations
  each hold their own long-lived in-process `HostIndex` snapshot over the
  same file during the overlap, so a write from a stale in-memory snapshot
  must never silently clobber a concurrent write from the other generation.
  `register()` specifically preserves whatever ownership the durable index
  already has recorded -- it is a location/metadata update, never an
  ownership change; only `claim`/`release`/`release_all` mutate ownership.


**Windows listener recovery.** A Proactor accept-socket failure can leave the
uvicorn process alive while its loopback listener no longer serves. The
independent health watchdog treats a sustained Windows failure as terminal
after a short bounded grace, schedules a detached replacement from the same
versioned runtime with the original `start` flags, and then hard-exits the
wedged frontend to release the singleton lock. Session Hosts remain independent
and the replacement frontend reattaches them from the durable ledger; when the
replacement is scheduled, recovery does not wait for a later CLI command to
notice the dead endpoint. If scheduling fails, the frontend keeps serving and
the watchdog retries after a doubling wait (capped at 300s), resetting the wait
and decline count after any healthy probe. After four consecutive declines with
no healthy probe it hard-exits without a replacement, and recovery then waits
for a later ensure.
The watchdog's probe requests `/health?probe=liveness`. It still crosses the
listener, accept loop, middleware and event loop, so listener loss and loop
stalls fail it exactly as before, but it skips the full response's slot,
carrier and worktree-writer observations and does not wait on the default
thread pool. The 5-second Windows cadence therefore costs one loopback request
per tick instead of a full filesystem observation (720 per hour). On Windows,
hard socket/listener failures (for example `ConnectionRefusedError` or non-200
responses) keep the 15-second serving grace so Proactor listener loss recovers
promptly, while pure `TimeoutError` streaks on a live listener use the 60-second
serving grace so transient host load does not falsely reap active ACP workers.
The delayed Windows helper runs the module in its already-admitted process,
preserving its native PID and instance custody; Windows CRT `exec` would create
a different PID carrying stale admission metadata. POSIX retains `exec`.

### 5. Ownership-gated session load (passive instance)

A passive cutover instance loads no session state at startup. The ordinary
cold-start load marks sessions left running as stopped, interrupts their open
turns and appends restart events, so it must never run against sessions the
still-serving predecessor owns. The passive instance therefore starts
**unloaded** and loads exactly once, after it owns session maintenance
(`deferred_cold_start.py`):

- **Ownership** -- the routing table's `active` endpoint is this process (pid,
  port and process start time all match), and there is either no `previous`
  entry or the previous endpoint's original process has exited
  (`zdd.process_exit.observe_original_exit`). Any routing read failure counts
  as not owned. The bridge never loads while the predecessor is alive and
  never force-loads.
- **Triggers** -- the heartbeat loop checks ownership every second while the
  instance is unloaded, and the deploy's `POST /api/v1/session-hosts/reattach`
  call (step 6 above) runs the same check. Both share one single-flight load.
- **Load** -- the cold start a non-passive start runs: rehydrate and startup GC
  in a worker thread (so `/health` and the refusals below keep answering),
  publish the session table on the event loop, then the ordinary Session Host
  claim + reattach and cold recovery. A failed attempt leaves the instance
  unloaded and retries after a back-off (2 s, doubling to 30 s). A retry
  restores each session from the status it had before the first attempt, so
  the result matches a single successful load. Shutdown (`POST
  /api/v1/shutdown` and lifespan teardown) cancels an in-flight load and waits
  for its worker before releasing Host claims; a reattach request during
  shutdown gets a 503.
- **Refusals while unloaded** -- session-scoped HTTP and SSE requests get HTTP
  503 with the drain error detail, `"code": "sessions_loading"` and
  `Retry-After: 1`. A WebSocket handshake gets the same 503 as a denial
  response, or close code 1013 with a `sessions_loading:` reason when the
  server cannot send denial responses. Authentication runs first: a missing or
  invalid token still gets the ordinary terminal 401/403 (WebSocket: close
  1008), never the retryable refusal. Health, docs/UI, agents, machines,
  execution context, status, drain/undrain, shutdown, relay adoption, Session
  Host reattach and `GET /api/v1/worktrees` stay available; the worktree
  listing marks bridge sessions unavailable (`sessions_not_loaded`) and the
  response `incomplete`.
- **Health** -- readiness does not depend on sessions, so the cutover health
  gate and routing flip proceed while unloaded. A passive-started instance
  adds `sessions_loaded` to `/health` and, while unloaded,
  `sessions_load_reason` (for example `predecessor still running`).
  Non-passive health is unchanged. If ownership is not reached within 300 s,
  the reason says so and the bridge logs one warning; it keeps waiting.
- **Clients** -- `BridgeClient` retries a `sessions_loading` 503 for up to
  300 s, honouring `Retry-After` and following the active routing endpoint; an
  ordinary drain 503 keeps the 30 s restart grace. SSE follow/feed reconnects
  through the gap. `acp-connect` retries the WebSocket attach on a
  `sessions_loading` refusal within the same window (back-off 0.5 s to 2 s);
  each connect plus handshake is bounded at 30 s, and a 503 counts as loading
  only when its body completes within 64 KiB and 5 s. Any other refusal stays
  terminal.

Non-passive and `independent_source` starts load and reattach at startup as
before.

### Installer wiring (both platforms)

The installer `update` path on **both** Linux/WSL (`install.sh`) and Windows
(`install.ps1`) now uses graceful cutover by default whenever a live daemon is
running and the new versioned slot differs from the active slot:

- Build and verify the new slot while the old daemon keeps serving.
- Atomically activate the new slot (`current-version` / stable `venv` link).
- Invoke the internal `agent-bridge deploy` seam to start the new daemon
  passive, flip the routing table, drain the old daemon, and retire it.
- A selected ordinary cutover retains the lifecycle owner's recovery and
  bounded-retirement behavior; a healthy predecessor is not a new prerequisite.
  The shell adds neither implicit force nor the opt-in strict predecessor gate.
  Its following read-only probe must confirm current local serving readiness
  and expected HTTP protocol version (older predecessors remain cutover-eligible
  across protocol skew). Failure returns
  nonzero without fallback stop/start, garbage collection or a completed-update
  summary; installed runtime selection may already have changed. The drain grace
  is controlled by `AGENT_BRIDGE_DRAIN_TIMEOUT` (300s default for the POSIX deploy
  seam). Non-cutover classic and cold-start update paths likewise propagate
  startup failures and confirm current local serving activation when they start
  a local daemon.

`AGENT_BRIDGE_ZERO_DOWNTIME` is still accepted by installers for compatibility
but no longer enables a separate mode.

**Redeploying the daemon that hosts your own driving session — prefer a detached
installer.** A Session Host lets the Copilot child survive a frontend restart,
but the installer is still changing the service that carries its own control
path. For manual updates from a
bridge-hosted agent, run the installer detached and read progress from a logfile:

```bash
setsid bash -c 'bash plugins/agent-bridge/scripts/install.sh update \
  > ~/.agent-bridge/deploy.log 2>&1; echo "EXIT=$?" >> ~/.agent-bridge/deploy.log' \
  < /dev/null > /dev/null 2>&1 &
# then poll ~/.agent-bridge/deploy.log; the hosted session survives the cutover
# (Session-Host keeps the child alive) and the manifest shows the new version.
```

Sessions themselves survive the restart (the Session Host keeps the `copilot`
child alive across the daemon swap — see
[Restart Behavior](#restart-behavior-and-what-survives)); the detach only
protects the *installer* from being coupled to the very service it is updating.

**Verifying a redeploy: the manifest version is not proof the daemon runs it.**
The deploy manifest (`~/.agent-bridge/deploy-manifest.json`) and the versioned
runtime slot (`versions/<v>/`, published by the `current-version` marker) are written when
the *files* land — which can happen without the running **process** being
restarted (e.g. a marketplace auto-sync that swaps files but defers the
restart, or a `stop`/`start` where the old process had already exited). A daemon
launched *before* the file swap keeps executing the old binary while the manifest
already advertises the new version. To confirm a redeploy actually took effect,
check that the **process start time is later than the manifest `deployed_at`** —
not just that the manifest names the new version. If the running process predates
the deploy, restart it (`install.sh stop`/`start`, or the platform service verb)
so it re-execs the current venv slot.

### Session Host migration boundary

The old "pipe-owned-by-daemon" model has been replaced by Session Host: the
host owns the child and a reattachable frame stream, while the daemon frontend
can restart and reattach. That gives mid-turn survival for compatible host
protocol versions. The remaining boundary is **wire compatibility**: if a future
frontend cannot speak a surviving host's protocol, version-mux leaves that host
running until its child stops (or until an opt-in stale-host reap bound fires)
rather than killing the child mid-turn.

### Hosted transport custody

`hosted_transport_launch.py` retires a locally hosted command transport (an
unelevated local `spawn_command` provider) under one model.

Placement rule: a Session Host runs on the machine of the agent it hosts, with
that agent's privilege, and never runs `ssh`. Mesh SSH and CodeSpace targets
reach their agent through a Host on the target machine, and an elevated agent
runs under an elevated Session Host that the bridge connects to directly. A
Host never starts an SSH client, and an elevated agent never runs as the child
of an unelevated Host.

Current state: CodeSpace and trusted-container targets already start through a
far-side Host, and unelevated local provider commands start under a local
Session Host; relaunching one on resume or resync still uses a bridge-owned
process. A provider command that runs an SSH client is refused rather than
hosted. Mesh SSH sessions and elevated sessions still run as
bridge-owned processes, so they do not yet survive a bridge restart. Their
far-side and elevated Host launches are pending slices in the
[Tier 1 local hosting plan](../../../efforts/active/installation-independent-sessions/tier-1-local-hosting.md).

The registration-based remote Driver route uses SSH Manager's private Unix
socket LocalForward on POSIX; Windows keeps its existing TCP loopback forward.
Each generation gets a fresh short address under a verified owner-only
directory. Probe and dial verify the held process and the same socket, but
neither replaces the v2 Host challenge-response for attach, inspection or stop.
Refresh and cancellation retire only the held generation; unknown exit or a
changed path leaves cleanup pending and does not select a TCP fallback.
Legacy index-based transport and reverse credential relays are unchanged.

On POSIX, a registration-based mesh launch admits only an attributable
direct profile exported by Agent SSH. The private session record retains the
exact profile bytes, source revision, peer, digest, and verified remote home
and machine ID. Each transport instance uses a private validated copy as its
actual SSH `-F` input for commands and forwards. Recovery never substitutes
the current profile for missing or mismatched proof. Host-key verification
is required. Each new forward first authenticates the recorded v2 Host
through that forward; the cached command-side identity is not that proof.
Agent forwarding, backgrounding, includes, and proxy or
conditional profile directives are not admitted. Legacy and Windows paths
are unchanged.

- **One identity source.** The launcher pins the Host's and the direct child's
  start tokens at the process-creation boundary and carries them through
  `PinnedSpawnedHost`, the index record and the cleanup ledger. A later `/proc` read
  never becomes authoritative. A token that could not be pinned is `None`, and
  that process is never signalled.
- **The owner stops its tree.** The frontend sends one `SIGTERM` to the pinned
  Host only, through a pidfd or verified Windows handle (or, when a pidfd is
  unavailable, a token recheck and a single-PID signal). It never signals the
  child, descendants or a numeric process group, and never escalates to
  `SIGKILL`. The Host's own `SIGTERM` handler stops its process group and
  child within a bounded wait; on Windows the kill-on-close job ends the tree.
- **Tri-state outcomes.** Each member is confirmed gone, awaiting confirmation
  after a signal, or pending (refused, failed, denied or unreadable). Only
  confirmed-gone releases anything.
- **Write-ahead obligation.** A per-launch cleanup-pending entry, keyed by
  session and launch nonce, is written under an inter-process lease before any
  signal. Relaunch is refused while an entry is unsettled; an unreadable or
  busy ledger counts as unsettled. A failed launch's reap also marks an index
  record that still names the launch `retiring` through the launch fence
  before signalling. If that marker cannot be committed (unreadable index, busy
  lock or superseded record), nothing is signalled and the launch stays held
  for a retry. A failed hosted start (ACP initialization error or timeout)
  rolls back through this same reap, never through the legacy Host
  `terminate`, so the Host is stopped only after its intent is durable. A
  start that fails before its index record exists has only the cleanup hold as
  durable intent: if the hold cannot be written (write failure or busy
  ledger), its Host is not signalled and the launch stays pending. The
  bridge keeps that launch's custody for the session in memory. Before a new
  admission, if the retained local hosted launch has no usable exact index
  row, the bridge refuses while any recorded member lacks positive exit
  evidence. It records the original members in the cleanup ledger as an
  `incomplete-index` receipt; no stop or replacement is attempted to resolve
  that uncertainty. A known original group remains held even without a birth
  pin; direct-process exits cannot substitute for confirmed group absence.
  Admission observes but never reaps a retained holder. After asynchronous
  evidence reads or writes, it releases only the exact observed holder
  with positive exit proof. The retirement owner publishes a typed result
  on the owning event loop to the exact captured `LocalRetirement`, before
  its waiters resume. The result names the original launch, owner generation
  and pinned Host, child and (on POSIX) group. Confirmed physical exit
  without durable index and ledger settlement keeps the holder pending.
  A changed holder, a replacement index record and empty rows without an
  exact completion cannot authorize admission.
  The empty-slot requirement survives a refusal and its retries; a successful
  exact empty-slot Host registration or committed session end consumes it.
  With a strictly absent index, explicit end can verify the retained
  original pins and settle its ledger without attempting another stop.
  A stopped index writer is incomplete evidence, not an admission failure
  that authorizes another launch or cleanup.
  A fresh frontend checks the receipt before launch, and
  a failed write still refuses admission without discarding custody. A bridge
  exit before the receipt can be persisted drops the in-memory custody.
  For a new hosted startup the pipe below still bounds the Host's pre-handoff
  lifetime. Older launches without the pipe retain the existing limitation:
  no sweep finds a Host with no index record.
- **Startup handoff.** The original launcher owns a private, one-way pipe to
  the new local Host. The index writer requires both creation pins, durably
  publishes a retirement-only record, writes the commitment byte, then
  publishes the adoptable record under the same lock. Losing the launcher
  before the byte closes the writer and invokes the Host's bounded
  owner-stop path, including its own POSIX process group when it leads one.
  On Linux, the dedicated Host uses its subreaper drain for this
  pre-commitment ACP path, even if descendants ignore SIGTERM.
  It refuses to execute the child if it cannot enumerate children,
  open a pidfd, or verify pidfd signaling. On Windows, the private startup
  requires a kill-on-close Job Object that disallows breakaway. On macOS
  and other platforms without either owner, private startup is refused
  before executing the child. These checks do not change non-pipe launches.
  If the child exits before commitment, the Host still drains its surviving
  tree without waiting for the writer to close. This works even when neither
  the index record nor cleanup hold could be written. The final atomic
  replacement makes the byte-committed record adoptable. An error after
  replacement can leave that record visible even
  if the final flush did not confirm; a crash can also leave the earlier
  retirement-only row. After the byte is sent, an interrupted or unconfirmed
  registration detaches without competing with recovery: the index holds
  either an adoptable launch or a retirement obligation. The child never
  inherits the pipe. Startup recovery and the periodic sweep use the same
  retirement owner for a failed first handoff without an ACP ID. It claims the
  exact observed record on the index writer under the lifecycle lock, then
  retires only that launch. It neither adopts the failed session nor claims a replacement. A published
  handoff with usable session metadata keeps ordinary `acp` survival. This
  is not a process census, a frontend stop signal, or proof that teardown
  has finished; existing retirement and native identity rules still apply.
- **Conditional retirement.** Only a confirmed-gone launch retires its index
  record, off the event loop, and only when the record still holds the same
  launch nonce, Host PID and pinned token. An unreadable index retires nothing.
- **Cancellation.** A cancelled spawn keeps awaiting the launch until its result
  is retained, so a retained Host can always be reaped. A cancelled reap joins
  its worker (marker, hold, signal and settlement) before re-raising, so the
  caller's launch lock is never released while that worker can still write a
  hold or signal the Host; its outcome is retained for the retry.
- **Connection close.** After a reap records its intent, it closes the
  connector's ACP streams and Host socket (never with `TERMINATE`) and the
  Host's forwards, even when retirement is deferred, so a cancelled or failed
  start never keeps the connection open. Closing the connection does not stop
  the Host (the `acp` lifetime policy has no disconnect reap); the retained
  custody, the cleanup hold or the `retiring` record drives the stop.
- **Index reaps use the same stop.** Every teardown that reaps an indexed
  hosted launch through the launch fence (end, idle reap, recovery, monitoring,
  reattach and the liveness settle) uses this owner stop, never the pinned
  `SIGKILL` used for other local launches. The `retiring` marker keeps the
  record until every member is confirmed gone. The stop admits the cleanup
  ledger (thread lock, inter-process lease and a disk flush) and waits for
  exit, so it never runs on the event loop: there it is refused before any
  marker, hold or signal. A launch-bound reap waits the exit grace in its
  worker thread. A background pass (startup reattach, the stranded-Host sweep,
  finishing interrupted retirements) schedules the reap as a task that takes
  the session's launch lock, re-checks that the record still names the same
  launch and reaps through that worker thread; the session counts as busy to
  other passes until it finishes, and a relaunch waits for it. A retry that
  re-sends the one `SIGTERM` (which a stopping Host ignores) observes once
  without the grace; the next pass confirms a slower stop.
- **A dead Host is not a gone launch.** Its child (or a sudo-wrapped tree)
  can survive a Host crash, and the record is then its only custody. No path
  drops a hosted record on its Host's death or on a failed attach alone: the
  dead-Host prune schedules the custody reap, a failed reattach reaps under
  its launch lock, and a far-side absent verdict never retires a local hosted
  record. The reap holds every pinned member and keeps the `retiring` record,
  refusing relaunch, until each is confirmed gone.
- **A failed attach is not a dead launch either.** A reattach that fails
  (connection error or ACP initialization timeout) or a far-side absent
  verdict reaps a hosted launch only when its Host's exit is independently
  confirmed (PID and pinned start token) or the record is already `retiring`.
  Otherwise nothing is signalled and the record is kept for a later reattach
  or sweep, so a transient reconnect failure never stops live work.
- **An unreadable process is unknown, not dead.** `pid_alive` reads a denied
  or failed process query as dead on Windows, so a liveness verdict alone
  never authorizes a hosted reap. The dead-Host prune, the stopped-child
  verdict of both startup recovery and the stranded sweep, settling a dead
  child and a resume's liveness check first require `hosted_reap_authorized`
  (checked in a worker thread): a committed `retiring` record or positive
  pinned exit evidence for the Host or child. Otherwise the record is neither
  marked `retiring` nor signalled, and a resume raises recovery-pending
  instead of spawning a duplicate. `_reap_unless_busy` requires that evidence
  by default, so a new caller fails closed. Only policy stops opt out: the
  age-based force reap and an orphan with no adoptable session.
- **Launch.** `hosted_transport_prepare.py` resolves a command target's argv,
  environment and working directory (plain, sudo-wrapped or the elevated
  relay) without spawning it. The child starts in the bridge's working
  directory, as a directly owned child did, so relative script and config
  paths resolve unchanged; the Host's state directory is separate. It refuses shapes it cannot host: remote ACP
  endpoints, far-side venues, SSH targets until their hosted auth-hook plan
  exists, and unknown target types. The child runs under this custody, with
  `AGENT_BRIDGE_SESSION_ID` in its environment. Its stderr goes to the Host's
  bounded log; on child exit the client is notified at once and the log tail
  is read in a worker thread afterwards, so slow storage never stalls the
  relay. Start and resume do not route
  through it yet.

Residual limits: a descendant that leaves the Host's process group, or breaks
away from the Windows job, is invisible to the owner stop; a Host built before
the owner stop dies by the default `SIGTERM` action and its child follows
through parent-death signalling or stdin EOF; an orphaned descendant that
ignores the group `SIGTERM` can outlive the Host's stop, because the frontend
confirms only the pinned Host and child; on macOS the token recheck and signal
are not atomic.

### Session Host launch fence

A Session Host launch owns more than its `HostIndex` record: target and
lattice locks, the launch-pending marker, the forward and relay supervisors and
the recovery holds are all keyed by session id. A decision taken about an old
launch must therefore never land on a replacement. Rather than re-checking after
every await, `session_host_launch_fence.py` makes that interleaving impossible
with five rules:

1. **Per-session serialization.** Every launch-bound operation -- stop and end
   (including CodeSpace claim release), cold drain and its settlement, forward
   ensure/refresh, reattach, liveness reap, recovery outcomes and relaunch --
   holds the session's `SessionLaunchLock` (`session_launch_lock.py`,
   `session._lifecycle_lock`) for its whole duration, awaits included. Every
   path that indexes a launch for the session holds it too, so in one bridge no
   replacement can be indexed during another operation's await. Nested calls
   reuse the caller's hold (`launch_lock_scope`). Lock order: turn start,
   session launch lock, CodeSpace ownership, then the index mutation lock. The
   index lock is synchronous and is never held across an await. Background
   passes that reap (the stranded-Host sweep, the startup reattach pass) run on
   the event loop and skip a session whose lock is busy, so the operation
   holding it decides; each busy check and its synchronous reap have no await
   between them, so no operation of this bridge can start in between. A
   locally hosted transport's reap is the exception: it is scheduled off-loop
   under the launch lock and re-checks its record there (see Hosted transport
   custody). A
   recovery outcome re-checks, under the lock, that its session is still
   current and not ended, and that no other operation has held the lock since
   its inspection began (the lock's `generation` epoch), before it registers or
   releases anything; a stale outcome is dropped whole.
2. **One commit-time compare-and-set.** Another bridge replaces a launch only by
   adopting its claim from a proven-dead owner generation. Each operation
   commits its durable mutation once, through `_fence_launch`
   (`HostIndex.fenced_launch`): under the index's cross-process lock it re-reads
   the file (never the cached `HostIndex.get()`) and compares launch identity
   (session id, nonce, PIDs, creation time, boundary) and owner generation with
   the record the operation captured before its first await.
3. **Fail closed on absence.** A missing index file in an existing host root,
   an unexpected envelope or an undecodable row for the session is unknown,
   never "no launch". A row whose embedded session id differs from its key is
   undecodable for both sessions: it is never re-keyed or trusted by either.
   So is a row with a field of the wrong type (a boolean is not an integer), a
   negative or out-of-range pid or port, a non-finite creation time (or one
   too large for a float) or a mistyped process-identity, signalling or
   `retiring` entry in `extra`; absent fields keep their legacy defaults and a
   zero port stays valid. Row decoding is total, and an index JSON cannot parse
   (an oversized integer literal, too-deep nesting) is unreadable, not a crash.
   Only provisioning a first launch may create the index.
   An absent root is the one proof of "no launch", because every writer
   creates the root and its index together: a strict read reports it empty
   without creating anything, and a fence expecting no launch seeds it as its
   creator (`HostIndex.provision_root`) before taking the lock. A flush writes
   undecodable rows back unchanged. Every resume, on every path, first reads
   its session's row strictly from the file (`HostIndex.admit`), before it may
   reattach or respawn, so an unreadable row reports pending instead of
   reading as "no launch".
4. **Side effects bound to captured identity.** A reap never removes the
   lattice bridge lock: it is keyed by session id alone and its file can be
   replaced between any check and an unlink, so removal could delete a
   replacement's lock. A retained stale lock is harmless, because every reader
   proves liveness (pid alive and still carrying the recorded start-time
   token). A local process
   is signalled only while its pid still carries the recorded start-time token,
   and counts as exited only when that is proven: the pid is gone, reaped as a
   zombie, or now carries a different token. A record without a token (a
   legacy launch) is signalled by pid and must then be proven gone by pid
   liveness; it never drops out of the exit check. A process whose identity
   cannot be observed (no start-time source, a refused signal) is alive, never
   exited. The signal and exit wait (up to 0.5 s) of a launch-bound operation
   (end, idle stop, resume, a dead child's settle) run in a worker thread while
   the operation keeps the session lock, so they block only that session; a
   cancelled operation keeps the lock until the worker finishes. The worker is
   a bare executor future, not a Task, so a shutdown that cancels every Task
   (`asyncio.run`) cannot make it look finished while its thread still runs.
   A background pass's reap waits on the event loop instead (at most 0.5 s,
   typically one 20 ms poll), so its busy check stays atomic with the reap.
   A hosted transport is stopped only through its Host (see "Hosted transport
   custody") and writes no bridge lock. A launch-bound operation waits up to
   the Host's exit grace in its worker thread; a background pass, or a retry
   of a `retiring` record, observes the Host stop once without waiting and
   leaves a slower stop to the next pass; on the event loop a busy cleanup
   ledger defers the stop instead of waiting for it.
   A launch's target locks and launch-pending marker are released only inside
   its own admitted retirement, never before the compare-and-set and never by
   session id alone. A background far-side reap keeps the record, marked
   `retiring`, until its stop is confirmed, then retires exactly that record
   under the session lock and a fresh fence. The retained record blocks any
   replacement launch meanwhile, so the targets it releases are its own; a
   retirement another operation finished first is not released again. Before
   each stop, whether the heartbeat or a resume finishes it (including one
   another writer marked), the forward and relays this daemon still holds for
   the launch are detached by object identity and killed, outside the index
   lock and before its targets are released. Only handles installed while a
   strict read shows that launch's own `retiring` row are taken, so a
   replacement's handles are never touched.
5. **Durable intent before irreversible effects.** A local reap first commits a
   `retiring` marker on the record, then signals, and retires the record only
   once exit is confirmed. A record already marked `retiring` (a retry) is
   re-admitted against fresh durable state before any signal. A remote reap
   commits the same marker and retires the record only once the far-side stop
   is confirmed. Once committed, the marker is final: the index's commit-time
   fence refuses any replacement that clears it and any removal (a recovery
   finding no authority, a prune, a sweep or an explicit end) unless the
   committer passes `confirmed_stop` after verifying that launch's exit, on a
   commit fenced to that launch's identity (never a removal by session id). A
   refused removal keeps the record and its target reservation and is logged
   once per launch. The stranded-Host sweep and startup recovery finish an
   interrupted retirement before anything else; resume (with or without an ACP
   session id, recreation included) never reattaches to or respawns beside a
   `retiring` record, and stays pending while its exit (for a remote record,
   its far-side stop) is unproven or another launch was indexed during that
   stop. The admitted retirement of a local
   launch also clears its session's recovery holds, which no remote recovery
   could ever clear, and a retired local launch is never held afresh. A
   failure before signalling changes nothing; a failure after it, or an exit
   that cannot be proven, is reported as signalled, and the marked record
   keeps the cleanup obligation for the next recovery pass.

A lock timeout, an unreadable index, a failed flush or a different launch raises
`LaunchFencePendingError` (a `RemoteHostRecoveryPendingError`). The session, its
record, its handles and its target ownership are left as they are, and the
launch indexed now is never adopted. A refusal is never an ordinary failed
attach: reattach re-raises it, so resume fails instead of starting another
child beside the retained record, startup recovery holds the record, and the
liveness pass leaves it pending without counting it toward dormancy. Under the
fence, handles are only detached
(a pure in-memory swap); process and relay teardown, including relay cleanup's
`/proc` scans, runs after the index lock is released.

### CodeSpace launch gate

Before a Session Host spawns on a CodeSpace (a fresh start, or a respawn on
resume), the daemon asks the host's registered launch policy through
`venue_launch_policy.py`: it runs `launch-check <codespace> --json` via the
active `codespace` provider's absolute command from `providers.d` (the service
`PATH` normally lacks sibling binstubs; that command also runs in the
provider's own installation context), falling back to a `PATH` lookup. It
passes `--deadline` (its own 60 s timeout less a 5 s margin), so the policy's
timeout shrinks to fit a slow start-up and the check's own tree-kill cleanup
always runs before the daemon would kill the check. Only an
exit 0 carrying `{"refuse": null}` allows the spawn; a refusal, a timeout, or
malformed output refuses it. A refused start or resume is recorded as
`launch_refused` (a refused resume is terminal); a refused resync stops the
session and is logged. When no check is possible (no provider, or one that predates
`launch-check`), the spawn is allowed only if no registration file exists. The
gate is a spawner subclass built in `codespace_transport.build_codespace_spawner`,
and `transport.spawn` asks the same policy before any raw-transport CodeSpace
spawn (a resync, or a resume without a Session Host),
advertised as HTTP generation 26 (`codespace_launch_policy`).

Codespace admission and teardown run finite claim/release provider commands
off the serving loop, using the existing contained process runner with a
30-second claim deadline and a 90-second release deadline (accommodating
multi-step durable return coordination on Windows; both the legacy
`DELETE /api/v1/sessions/{id}` client budget and the daemon shutdown watchdog
grace are at least 180 seconds so cold host shutdown or rollback plus claim
release settle within one request). Relay
launch-environment resolution uses the same boundary with its unchanged 30-second
deadline, both on fresh start and cold recovery. These calls
prefer the active registered provider command, preserving its installation
context; `PATH` is the legacy fallback.

Cancellation waits for the original provider call to settle, including repeated
cancellation during rollback. The owning loop persists the exact claim receipt
before unwinding, and clears it before releasing the local TargetLock only after
confirmed provider release. Unconfirmed release retains the session, receipt and
lock for reconciliation instead of deleting the session. No create or prompt is
replayed by this boundary. A per-session ownership guard serializes fresh
admission, cold recovery, teardown and failed-start finalization, and prevents
metadata refresh from replacing an in-use target. Stop waits for admission in
resume-compatible lock order. Remote reaping and authority recovery preserve
the TargetLock while either the guard or a durable claim remains. After restart,
claim-bearing teardown/finalization reacquires target-level custody before
releasing the claim, excluding a new same-owner admission through another alias.
Concurrent end requests cannot issue delayed duplicate releases. A successful
release makes teardown terminal before deferred cancellation propagates;
cancelled starts persist FAILED and cancelled resumes persist STOPPED while
retaining unresolved ownership and the same conversation.
If the original provider fails after cancellation, cancellation remains
non-retryable and chains that failure for diagnosis. Failed-start parity
finalization uses ordinary terminal teardown rather than a second release path.
Release removes the admission-only disable flag from its copied child environment.
Relay-provider absence, timeout, failure or malformed
output stops authenticated preparation explicitly; successful existing
`{"prelude": "", "port": null}` output still represents relay opt-out. The
provider CLI syntax, JSON fields and watchdog grace are unchanged.

### Far-side Session Host stop without bridge signals

The bridge never signals a CodeSpace or container process. To stop a far-side
Session Host (a failed launch, cold recovery of a stopped or asymmetric
record, or a reaping stop), it runs the one-shot `remote_stop.py` command over
the existing transport. That command attaches to the launch's own Host with
the launch nonce and asks it to `TERMINATE`; the Host force-kills its child
and that child's descendants itself. The command carries only the nonce's
SHA-256, never the nonce.

For a named CodeSpace, the stop uses the account recorded in its endpoint or
verifies access to that exact CodeSpace before dialing. Unresolved access or
a malformed recorded name leaves the stop unconfirmed without starting SSH.
Older endpoints with neither a CodeSpace name nor a bound account still use
their stored SSH configuration. The descriptor never stores credentials.

The far side then verifies read-only. It checks the authority file's session
and nonce, the boot id, and the Host and child start ticks. It then needs two
consecutive complete scans of `/proc` that find no live member of the Host's
launch session and the same exited members, within a bounded number of quick
scans. A process that vanishes between a scan's listing and its read makes
that scan partial, because it may have forked a member the listing missed.
So does a pid read back as a process that started no earlier than the
listing: its start time (clock ticks since boot) is not below the
`CLOCK_BOOTTIME` tick taken just before the listing, so the listed process may
have exited and its pid been reused. A missing boot clock is unreadable
evidence.
A zombie counts as exited only when its `/proc/<pid>/task` lists no other
thread: a thread-group leader that called `pthread_exit()` is a zombie while
its other threads still run. An unreadable task list is unreadable evidence.
Every `gone` -- an empty census, a reused Host pid or a changed boot id --
counts only when `/proc` is the observer's own, complete process view. A
`/proc` mount with `hidepid` (other than `0`/`off`) omits other users'
processes, so a member that changed its uid would be missed. Any such mount
at `/proc` keeps the stop pending, whoever observes it: the kernel's
exemptions depend on capabilities and on user-namespace id mappings that the
far side cannot verify, and `/proc/self/mountinfo` lists mounts in creation
order rather than stacking order. Any mount over a `/proc/<pid>` path, a
mount at `/proc` or over the boot id's path that is not `proc` exposing that
same path (its mountinfo root is the covered path, `/` for `/proc`), or a
`/proc` from another pid namespace (`NSpid` is not just the observer's own
pid) is unreadable evidence. A live Host is still asked to stop whatever the
view.
Only a confirmed-empty launch reports `gone`, which lets the bridge drop that
exact record or abort the launch. Every other outcome is unconfirmed: a
refused attach, a Host that does not exit, a survivor, a census that does not
settle, a `/proc` view that may hide processes, a different or unreadable
authority, an unreadable `/proc`, or malformed output. Launch abort, cold recovery and an explicit or idle stop
await the verdict; unless it is `gone` they keep the record and the target's
ownership and refuse a relaunch as pending.

A background reaping stop also keeps the record (`session_host_retirement.py`).
That is every far-side reap that does not await the verdict, for example a
stranded-host sweep, a recovery, reattach or liveness reap, or startup's reap
of a record with no adoptable session. Under the launch fence the reap marks the
record `retiring`, then runs the stop in the background. It retires the record only on
`gone`, by the same compare-and-set, and releases the session's container and
CodeSpace locks only when no other launch is indexed. Before each stop, from
the heartbeat, a resume finishing the retirement, an idle reap
(`stop_session(..., reap_host=True)`), or an explicit `end_session`, it reads
the record strictly from the durable index, not this daemon's cache: a
re-adoption of the same far-side Host by any writer cancels the stop, with no
teardown or retirement (a resume then stays pending and the next one
reattaches), and an unreadable index leaves the attempt pending. A recovered
record keeps its launch's nonce, PIDs and creation time, so both the stop and
the index's commit-time fence treat the same launch without the `retiring`
marker as re-adopted, and the fence refuses any replacement that clears a
committed marker. The fence also refuses to delete a `retiring` record without
a verified stop. A recovery
that finds no authority file has not proved exit, so if another writer marks
the launch during that inspection, the record and its target locks stay for
the retirement. A pending, failed or
unschedulable stop leaves the record as an outstanding retirement. The
heartbeat retries it under the session's launch lock with bounded backoff: six
attempts per launch and daemon, 30 s apart at first and doubling. This includes
orphan records and a record a restarted daemon finds already `retiring`. Each
attempt can wake a stopped CodeSpace, so an exhausted launch is marked: a later
sweep cannot reset its count. The record stays as the cleanup obligation for an
explicit end or the next daemon. Recovery never adopts or rebuilds a `retiring`
launch, but it keeps the launch's venue reserved: the container or CodeSpace
target lock is held whenever a durable row is `retiring` and its stop is
unconfirmed. The launch fence takes it before committing the marker (so a
startup reap of an unmarked orphan reserves the venue before its stop is
scheduled), and again when a commit is refused by a row that is `retiring`, so
a recovery that raced another writer's marker keeps the lock it reclaimed. A
restarted daemon re-acquires the lock of each `retiring` record before
admission opens. Reattach, remote recovery, the interrupted-retirement pass
(run at startup and by the stranded-host sweep), each retry attempt and a
resume finishing the retirement re-acquire it too, all without adopting the
launch. The predecessor's lock names a dead PID, so without this
another session or a local CLI could take the venue while the old Host's stop
is unconfirmed. Only the confirmed stop, or a refusal proving that a different
launch replaced the record, releases it. A lock a live competitor already holds
is not taken over; the refusal is logged once per launch and the stop still
runs. Mesh SSH targets take no target lock.

A failed launch also retires its authority file. The file is renamed
atomically to a private name and removed only if it still names this session
and nonce; a raced replacement is linked back. Records that lack a nonce or an
absolute state path get an absence-only check, which never stops a live Host;
recovery declares such a Host dead only when that check reports `gone`.
A process that leaves the launch session (`setsid` or daemonizing) is outside
this custody.

### Recorded mesh SSH Session Host endpoints

A machine-mesh SSH Session Host is recorded in the host index with an endpoint
of kind `ssh`, built from the effect-free blocks in
`session_host/ssh_transport.py`, `ssh_destination.py` and `ssh_probe.py`.
Session start does not launch one yet. This section covers how a restarted
bridge treats such a record.

- **Either marker makes it mesh.** A mesh launch records `ssh` as both the
  record's boundary and its endpoint kind. Attach, stop, relay rebuild and
  reattach logging all use one classifier, `is_mesh_ssh`: a record is mesh
  when either marker is `ssh`. Classification comes before any shortcut, so a
  `local` boundary or an empty endpoint never skips the mesh checks. A record
  whose markers disagree is not one the bridge writes:
  - The host index and inventory readers keep such a stored row as
    undecodable storage. Admission for its session reports `read`, so resume
    refuses rather than spawning, and no local path dials its port or signals
    its pids.
  - `checked_mesh_endpoint` refuses an in-memory record like it as
    inconclusive, like a malformed endpoint.
- **Checked before reuse.** The index stores endpoints unvalidated. Before
  the bridge builds or refreshes a Host's `-L` forward or its credential
  relays, or asks the Host to stop, from a mesh record, `validate_mesh_endpoint`
  (`session_host/ssh_endpoint.py`) checks every field:
  - ports are integers in range, and a `bool` is not an integer;
  - the remote directory is an absolute, normalized POSIX path;
  - the host alias is an SSH profile name: ASCII letters, digits, `.`, `_`
    and `-`, starting with a letter or digit, so it has no `@`, `:`, `%`,
    `/`, whitespace or leading `-`;
  - each recorded relay spec has the `<port>:127.0.0.1:<port>` form.
- **Profile names only.** Every ssh command the bridge runs for a far-side
  Session Host targets only the profile alias, as in `ssh borealis`. That
  covers its control master and multiplexed commands, the `-L`/`-R`
  forwards, the relay supervisors and the remote stop. Each runs
  `ssh ... <alias>`, never `user@alias` and never with `-l`, `-p` or `-F`. The
  profile's own SSH config decides the user, port and host. The Session Host
  itself runs no ssh.
  `MeshSshTransport` takes only the alias, and its profile source must return
  nothing beyond it (plus the `ssh -G` view). The checked copy of a record
  carries no login user, port or config file. A record written before the
  login user was pinned may carry `ssh.user` and `ssh.port`; each must equal
  the recorded destination and is then ignored. A recorded config file is
  refused.
- **One source for the machine.** The recorded `ssh_destination` (host name,
  port, login user and machine id) decides which machine is reached.
  - The endpoint may not carry a host name, identity file or proxy command.
  - `ssh.extra_options` must be exactly the pins derived from the destination
    (`HostName`, `Port`, `User`, and `HostKeyAlias` when recorded), with no
    second spelling of any keyword. A record written before the `User` pin
    existed may omit it. OpenSSH matches keywords case-insensitively and
    keeps the first value, so a second spelling could steer the forward
    elsewhere. The `-o` pins precede the profile, so they win over it.
  - Pinned values may not contain `%` or `$`, which OpenSSH could expand into
    another value.
  - The forward and relays are built from the checked copy, so they carry the
    derived pins rather than a stored copy.
- **Inconclusive, never dead.** A malformed endpoint, or one whose markers
  disagree, raises `SshEndpointError`, which is both a `ValueError` and a `ConnectionError`. Its
  message names the field, never the value. The attach fails, or the stop is
  unconfirmed, before any `ssh` runs, and the record and its target ownership
  stay. Startup recovery keeps a
  remote record with version-2 authority after a failed attach; it prunes a
  failed attach only for local or pre-version-2 records.
- **Value-free diagnostics.** An ssh error can carry the destination and raw
  stderr. Forwards, relays and relay serving probes rebuilt from an `ssh`
  endpoint opt in to ssh-manager's `redact_diagnostics` policy (see
  `libs/ssh-manager/README.md`). So do the ssh-manager `ConnectionManager`
  calls behind a mesh record: the launch transport's `ensure_connected` and
  `exec_command`, and the stop path's private manager, which is built with
  the policy whenever either marker classifies the record as mesh. The
  manager's own connect, retry, command and teardown records then show
  `<redacted>` and skip the dial log. A mesh serving probe logs a cleanup
  failure by its type only, and a strict probe fails with a value-free
  `RedactedSSHConnectionError` that has no chained cause. The bridge's own
  forward, relay-start, reattach and stop-retirement warnings for a mesh
  record name the stage and exception type, without a traceback. The forward
  warning names the boundary from a closed vocabulary (`local`, `codespace`,
  `container`, `ssh` or `unrecognized`), never the recorded value. CodeSpace
  and container endpoints keep their tracebacks.

## Ordinary native startup admission receipts

HTTP protocol 45 adds an opt-in keyed native prompt endpoint and a receipt-only
read operation. `send --native-invocation-file PATH` reads one UTF-8 JSON request
(`-` means standard input); metadata is never passed as quoted JSON argv.
`--expected-native-session-id` must agree with that immutable request.
`--receipt-only` reads historical admission without admitting on a miss.
Both operations return a JSON admission receipt, not streamed task completion.
Mixing another prompt source, live-delivery identity, queue or force option is
refused. The existing unkeyed send path still admits intentional new turns.

The request binds a stable invocation to its exact native/session/workspace
identity, original allocation lineage, admission generation, expected initial
turn position and fully rendered prompt. The existing unique
`turns.acquisition_delivery_id` index fences admission; immutable facts and
receipt are stored atomically in a nullable `native_admission_json` turn column.
An identical RUNNING or settled replay returns the original index without new
events or SDK submission. Changed payload/binding and unprovable history refuse.
The expected original turn position prevents missing accepted history from
being treated as permission for a fresh turn. Created-workspace proof remains
in its existing journal; a newly assigned, resumed native uses canonical owner
record/head proof, not fabricated creation history.

The receipt means admission, not SDK execution. A crash between persistence and
SDK scheduling cannot authorize automatic resubmission. The producer requires
the named capability before existing keyed creation and on each request attempt;
a distinct keyed-send endpoint prevents old handlers from ignoring the contract.
There is no new CREATE route or hard zero-allocation cutover guarantee. One known
unprompted allocation may be retained while unsupported send is refused.
Older clients using unkeyed send do not gain keyed-replay guarantees merely
because the receiver was updated. Source publication and rollout remain separate.

## Persistence

The ASGI admission lifecycle retains its instance through event-writer and
database-close settlement, including startup failure and shutdown cancellation.
A bounded writer-stop timeout keeps admission live until the actual writer
thread retires and close is retried; cancellation of an asyncio facade is not
native completion evidence. An already-retired writer's historical write error
is logged once without creating a permanent admission hold.

Hosted roster shutdown also retains the original discovery operation behind
its cancellable joiners, plus provider-native reads and sample futures. The
cache's own bounded stop API is unchanged. Readiness replacement transfers
retiring cache holders to the app; final hosting shutdown waits for every
retained operation before releasing admission, including cancellation or a
startup failure. Late discovery results still pass the original generation
fence. Separately admitted Session Hosts are not absorbed into this custody.
Cancelling the bounded stop attempt itself permits a new stop attempt, not a
busy retry of its cancelled facade. Cancelling an already-dispatched discovery
owner destroys its completion proof; hosting retains an unknown admission hold.
Whole-loop cancel-all is therefore not graceful settlement of those holders:
it remains responsive but requires an external process-exit boundary rather
than claiming that daemon threads or cancelled Tasks have retired.
Late hosting attachment protects the original live discovery Task before
bounded stop cancels its joiner; it does not replay discovery. A never-started
coroutine can be cancelled without native work. Already-lost discovery receipts
or discarded attempt history instead retain an explicit unknown hold through
the external process-exit boundary, never a false compatibility/finished claim.

- **Sessions:** SQLite database at `~/.agent-bridge/sessions.db` (WAL mode)
- **Execution:** the Session Host index links Bridge session IDs to Host state
  files and process identities. A represented CLI instead registers in
  `live_sessions`; it need not have an owned `sessions` row. See the
  [storage map](../../../docs/agent-lifecycle/bridge.md#where-bridge-stores-each-fact).
- **Config:** YAML at `~/.agent-bridge/config.yaml`
- **Auth:** Bearer token at `~/.agent-bridge/auth.yaml`
- **Routing table:** `~/.agent-bridge/active.json` -- the client-facing
  active/previous endpoint table (see [Zero-Downtime Redeploy](#zero-downtime-redeploy));
  absent until a daemon publishes itself, atomically rewritten on each cutover.
- **Logs:** Structured logging to stderr (captured by service manager)

## Implemented Surfaces

- Persistent FastAPI daemon with SQLite-backed sessions/events and SSE delivery
  cursors.
- Session Host frontend/child split for restart-survivable ACP sessions.
- Local, SSH, elevated, and provider-backed namespace dispatch.
- Live interactive session registry, messaging, representation, and progress
  beats.
- Installer-managed versioned runtime, self-provisioning binstub, drain, and
  graceful cutover.

## Namespace Resolvers

Agent-bridge supports **namespace resolvers** for prefixed agent names
(e.g. `codespace:my-cs`, `admin:local-agent`). When a colon appears in
an agent name, the prefix is looked up in the namespace registry and
resolution is delegated to the matching resolver.

The core bridge does not require or vendor provider packages. External provider
plugins self-register by writing JSON manifests under the active install root's
`providers.d/` directory (`~/.agent-bridge/providers.d/` in legacy mode, or the
selected cell root in namespaced mode); the daemon scans that directory at
startup and again on demand (throttled) and drives each provider's CLI over a
process boundary (`namespace-list`, `namespace-resolve`,
`namespace-ensure-ready`, `namespace-target-repo`). Missing or malformed
provider manifests are skipped with a warning, and a foreign standard
`providers.d` root is rejected as an install mismatch, so a bad sibling or
cross-cell mix-up never breaks daemon startup. The built-in `admin:` resolver
is registered in-process.

When a CLI namespace provider has no in-process fallback, session start reports failures to run the provider, unexpected exit statuses, and malformed or non-object resolution JSON as HTTP 409, with a reason that omits provider output and command arguments.

`namespace-resolve` may return a versioned, provider-owned `venue` object.
Agent-bridge preserves that object unchanged in the `SpawnTarget` and durable
session record so stable target/instance identity, trust posture, readiness, and
capabilities remain owned by the provider rather than reconstructed from a
spawn command. The legacy top-level `workspace_folder` / `security_profile`
fields are folded in only when the provider omits those compatibility keys.
Conflicting workspace identities are rejected; a trust-posture conflict can
only resolve toward `restricted` and marks the target unready. A provider that
successfully returns malformed venue metadata fails closed rather than falling
back to a different in-process target. CLI namespace providers are command
transports: a successful resolution must declare `type: command` and a non-empty
string argv, so provider data cannot redirect a restricted target into a local
or machine-SSH launch path. Defined venue fields are type-checked at the
boundary (including boolean readiness/posture flags and boolean capability
flags), while unknown additive metadata is preserved. Command argv rejects
embedded NUL bytes before persistence.

### Architecture

```
agent name: "codespace:my-cs"
              |          |
              v          v
         prefix       bare name
              |
              v
    NamespaceResolver (ABC)
    +-- CliNamespaceResolver (provider manifest: codespace/container/...)
    +-- AdminResolver        (built-in)
```

### Registered Resolvers

| Prefix | Resolver | Source | Description |
|--------|----------|--------|-------------|
| `codespace:` | `CliNamespaceResolver` | Provider manifest from `agent-codespaces` | Delegates list/resolve/ready checks to the `agent-codespaces` CLI. |
| `container:` | `CliNamespaceResolver` | Provider manifest from `agent-containers` | Delegates list/resolve/ready checks to the `agent-containers` CLI. |
| `admin:` | `AdminResolver` | Built-in (`admin_resolver.py`) | Wraps local agents in elevation (gsudo / sudo -A) |

### NamespaceResolver Interface

```python
class NamespaceResolver(ABC):
    @property
    def prefix(self) -> str: ...
    async def resolve(
        self, name: str, *,
        extra_plugins: list[PluginRef] = (),
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget: ...
    async def list(self) -> list[NamespaceAgentInfo]: ...
    @property
    def bare_addressable(self) -> bool: ...
    async def ensure_ready(self, name: str) -> None: ...  # optional
    async def target_repo(self, name: str) -> str | None: ...  # optional
```

### Registration

Resolvers are auto-discovered and registered by `_register_namespace_resolvers()`
and `AgentResolver.refresh_provider_resolvers()` in `agent_registry.py`. Provider
manifests are additive and idempotent; a provider dropped after daemon start is
picked up on the next scan without a restart. The installer deliberately leaves
sibling plugin packages and binstubs to their own installers.

### Listing reliability: per-resolver timeout

`AgentResolver.list_agents_async()` (the `agents` CLI/API listing) queries every
registered namespace resolver concurrently via `asyncio.gather`, since each
`list()` can be a slow, network-bound subprocess call (`agent-codespaces`
enumerating CodeSpaces across accounts is documented at 4-10s). Without an
individual bound, one straggling resolver made the whole listing wait for the
slowest provider -- observed pushing `agent_dispatch`'s `registered_agents()`
(a 20s caller-side timeout) past its limit, which surfaced as "could not read
the local agent registry" and dead-lettered unrelated spawn reservations.

Each resolver's `list()` call is now bounded by
`AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT` (default **8 seconds**; set to
`0`/`off`/`false` to disable and restore the prior unbounded-wait behavior). A
resolver that exceeds the bound is dropped from that call's result with a
warning, exactly like an already-erroring resolver -- not raised, and its own
short-TTL cache (`AGENT_BRIDGE_NAMESPACE_LIST_TTL`) is left untouched, so the
next call retries fresh. For `CliNamespaceResolver`, the bound is threaded
into the underlying `subprocess.run(..., timeout=...)` call so a wedged
provider's **child process is actually killed** on expiry -- an outer
`asyncio.wait_for` alone only cancels the awaiting task and cannot stop a
blocking `subprocess.run` already running in a worker thread, which would
otherwise keep the process (and thread) alive for its own much longer
default subprocess timeout.

### Fast single-agent lookup: skipping enumeration entirely

The per-resolver timeout above bounds the worst case, but most callers never
needed the full listing (and its namespace enumeration) in the first place:
`agent_dispatch`'s spawn preflight and headless-lane resolution only ever
check whether *one specific, known* agent name is registered. `agent-show
<name>` (client: `BridgeClient.get_agent`, route: `GET /api/v1/agents/{name}`)
answers that from static/topology config alone (`AgentResolver.
get_agent_config`) and **never touches a namespace resolver at all** -- no
CodeSpaces/container enumeration, no per-resolver timeout to wait out. By
default it surfaces only **addressable first-class targets**; worktree-bound
charter profiles stay hidden from ordinary `agents` / `agent-show` listings even
though they remain in the registry for `bound_agent` resolution. The internal
`include_unaddressable`/`--include-unaddressable` escape hatch exists for
callers such as `agent_dispatch` that must validate a hidden charter profile
without making it look like a direct target. It still cannot resolve a
namespace-prefixed name (`codespace:foo`, `container:bar`); `agent_dispatch`'s
callers most commonly name a plain local/SSH-topology agent (the common case
this fast path covers), but `--headless-agent` is user-configurable and can
legitimately be namespace-prefixed. `agent_dispatch`'s
`bridge._resolve_agent_record()` handles this transparently: it detects a
namespace-prefixed name (or an older agent-bridge CLI that predates
`agent-show`, or the newer hidden-profile flag, version-skew concerns since
these are independently-updated plugins) and falls back to the full `agents`
listing for that one name, rather than misreporting it as unregistered.
`agent_is_registered()` / `registered_agent_project()` build on this wrapper,
with a much shorter default timeout (8s, was 20s) for the common plain-name
case since there is no namespace enumeration latency to size for there. The
full `agents` listing
(and its per-resolver timeout) remains the right tool when the actual set of *all*
registered agents is needed (the interactive `agents` command, `--all-projects`
fleet catalogs, etc.).
