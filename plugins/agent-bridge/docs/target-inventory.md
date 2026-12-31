# Target inventory and metadata hydration

Back to [local session acquisition](session-acquisition.md).

The optional `target_inventory: 1` health capability adds
`GET /api/v1/targets` and `BridgeClient.list_targets(refresh=False)`.
The version-1 response contains `targets` and independent `sources` observations.
It projects the union of active managed sessions, registered Session Hosts,
extension registrations and every Worktrees-listed workspace. The legacy
`/api/v1/sessions` managed-session response remains unchanged.

Each target has its actual `kind`, `handle` and source names. Managed targets
carry `session`; Host and extension targets carry `registration`; workspace
targets carry `owner`, `project` and the existing `worktree` view. A workspace
handle is not a fabricated managed session ID. A workspace without a native
head or managed row remains visible. Different owner/project/machine/path
observations are retained, not collapsed by a friendly name or native ID.
Consistent Host and managed observations of the same control record share one
entry without converting a live extension transport into an ACP controller.
Workspace linkage requires the managed controller's owner, project, exact path
and local/SSH transport to match; a bare shared handle never supplies that proof.

Listing starts no native process, sends no prompt and hydrates no metadata.
Workspace discovery uses the existing app-owned cache and cold-crawl behavior;
`refresh=true` joins its bounded refresh. Stale or incomplete workspace evidence
is retained verbatim. Missing or invalid Host inventory is explicitly unavailable,
not an empty source. Local Host liveness is observed; remote liveness remains
unverified until its owning transport qualifies it.

Standalone Host filesystem observations run off the HTTP event loop. Each
application keeps at most one read in flight; cancelling or timing out an
observer does not start another read. A caller waits at most five seconds
for this source. If the read is still pending, `standalone_session_host`
reports `availability: unavailable` and `reason: host_observation_pending`.
Other sources remain visible. A pending read is not an empty Host roster,
freshness credit or permission to replace a conversation. Completed reads
are not reused as a fresh cache for a later request.

On first startup, the process that creates the Host directory writes an empty
index under the Host index lock unless another writer has already created it.
This lets the first `create <project>` proceed when the other sources are also
complete and no target matches. If the directory already exists, startup does
not replace a missing or invalid index. Listing targets never repairs it.

## Potential placements

The optional `potential_targets: 1` health capability adds
`GET /api/v1/potential-targets`, `BridgeClient.list_potential_targets(...)`
and `agent-bridge potential-targets`. This separate version-1 response contains
`targets`, `sources`, `complete` and `admission_checked: false`. The existing
mixed `/targets` response and its creation consumers remain unchanged.

```text
agent-bridge --project example potential-targets --json
agent-bridge potential-targets --all-projects --namespace container --json
```

The read uses the caller's project or explicit `--all-projects`; `--machine`
and `--namespace` filter those cached observations. It includes configured
agent profiles and worktree-capable roots, cached workspaces and provider
venues, and configured or contributed remote ACP declarations. Global
declarations remain visible in a project-scoped read. A loaded same-owner
project binding narrows a contributed declaration only when that project is
within its declared scope, or the declaration is global. An out-of-scope
binding does not move the declaration to another project. This reads no
credentials or binding files. Unknown machine identity
does not match an explicit machine filter. Remote workspaces appear only when
their existing discovery owner has cached them; this command does not query
other Bridge hosts.

This is a strictly passive read. It does not initialize or warm a cache, run
provider discovery, inspect credentials or project binding files, scan
transcripts, hydrate metadata, ensure a daemon or start/resume a conversation.
Missing, replaced, uninitialized or stale cache owners retain explicit
incomplete evidence. Retained namespace rows keep their original freshness.
Live caches and restored frozen caches retain their supported passive owner
interfaces and observation ages. The read never calls the frozen roster's
general agent-list facade. An unsupported cache shape is explicitly incomplete,
not an HTTP success with complete empty evidence. Unavailable repository
inventory also makes the configured and worktree sources incomplete, even
when observations from surviving repositories are fresh.
Configured-source evidence stays incomplete until topology is ready and
reports retained load errors by count, without exposing their content.
Snapshot capture and restoration preserve source and provider bindings;
changed bindings, including the resolved SSH environment, endpoint or login, cannot
relabel predecessor observations. Workspace freshness
uses the cache owner's window while retaining explicit source deadlines.
Remote declarations have unknown discovery freshness and unverified admission,
even when the endpoint is configured. A declaration is not a connection test.

Each placement shows cached `assignment` separately from `allocation`.
Positive workspace history and stopped or failed managed records retain
assignment. Missing history, including a zero default from an older workspace
record, means `unknown`, never free. Conflicting observed native assignments
require inspection. Assignment is scoped to the workspace or configured target;
it is not a claim that an entire multi-workspace venue is full.
Retained managed records join only when owner, project, exact directory and
transport agree with the placement. Workspace IDs or friendly agent names
alone cannot establish assignment. Current profile configuration does not
reconstruct a retained session's original transport or machine identity.
The internal comparison also retains the SSH login; an unknown or conflicting
retained login is not filled from current configuration. Login values are not
included in the projected placement response.
Configured local and SSH profiles can retain assignments without a project
declaration, and an unavailable route does not erase retained assignment.
This passive profile projection does not change the existing workspace
resolver's separate eligibility or route-readiness rules.

An assigned workspace reports `explicit-resume`; a conflict reports
`inspect-conflict`. Other allocation behavior remains `owner-defined`, with
the declared worktree capability when known. All rows require current
`admission` from the existing creation or resume owner before effects.
This read does not implement new allocation semantics or release an assignment.
Use `list`/`show` to inspect conversations; a potential-placement handle is
not a fabricated conversation ID. The existing `targets` command retains its
mixed inventory and cold-discovery behavior.

The client negotiates `potential_targets: 1` from the executing daemon before
the read. An older daemon refuses without a fallback to `/targets`, provider
activation or refresh. Existing conversation and creation commands remain
available during rollback. Independently updated skills can check the selected
CLI's existing `version --contracts-json` descriptor for
`agent-bridge.potential-targets` version 1 and `passive-placement-inventory`
before using the new command. Missing CLI support means the passive read is
unavailable, not permission to substitute active discovery.

## Conversation inventory

The optional `bridge_inventory: 1` health capability adds
`GET /api/v1/bridges` and `BridgeClient.list_bridges(...)`.
The new `list` command selects this version-1 response with `bridges`, `sources`
and `complete`. It requires the caller's project, explicit `--project REPO`, or
explicit `--all-projects`. `--machine`, `--namespace`, `--status` and `--live`
filter the same projection. It does not ensure the Bridge service.

Start with the unfiltered `list --json` to find a CLI or ACP conversation.
Use `show ID --json` to inspect an exact identity from that projection. When
you know the registered project name, use it for both commands:

```text
agent-bridge --project example list --json
agent-bridge --project example show SESSION_ID --json
```

For active conversations across declared sources, use:

```text
agent-bridge list --active --fleet --json
```

`--active` requires the executing daemon's `bridge_activity: 1` capability.
Rows add `active: true|false|null` and `activity_reason`; existing `status` and
`live` meanings remain compatible. A current workspace owner's native process
IDs or a matching native execution owner can establish activity. When owner
process evidence is unavailable, the serving host can corroborate an exact,
recent native delivery observation against the original local Copilot process
incarnation. Local process probes run off the event loop: new receiver
incarnations pin once successfully verified, and inventory rechecks only
recent pinned observations, once per receiver in a bounded batch. If the
250 ms batch budget is exhausted, unverified candidates retain their unknown
activity. No process or SSH command is launched by this check.
A registration, warm mux or cached process hint alone cannot
establish activity. Unknown native activity is `null`, not inactive. The active
filter omits unknown rows but sets `activity_complete: false` and
`complete: false`. Known live or mux candidates with unconfirmed activity are
identified separately in `unlisted_live` (`diagnostic: "unlisted-live"`); their
presence does not count as an active observation. `hosting` distinguishes a
Session Host wrapper from a managed or mux conversation. A running Host without
published native identity is `native_identity_unconfirmed`; its `worktree_id`
is `null` unless ownership was independently established.
The response declares `activity_version: 1`.

`list --fleet --json`, `show --json`, and the live session reads expose turn
state separately from process liveness. `turn_state_source: "registry"`
preserves the registration's `running`/`idle` and Unix-second timestamp.
`managed` uses the connected controller's exact foreground state (`busy`
or `idle`). `mux` reads only a verified local conversation's bounded transcript
suffix and can also report `input_required`, `autopilot_stopped`, or `error`.
Managed and mux timestamps are UTC ISO-8601. When observations describe the
same native identity, ordering uses parsed instants rather than text order.
A registry idle stamped when a turn-end was ingested does not settle a pending
input request observed by the exact mux reader. On the board, mux input
requests appear under “Needs you” rather than using the working grace period.
An idle/reattachment placeholder, warm pane, or incomplete owner read does not
establish a turn. `liveness`, `registered_at`, and `updated_at` remain registry
metadata, not merge clocks or turn proof.

`undelivered_inbox_depth` counts unresolved ordinary inputs not yet delivered
in the existing inbox. An observed empty inbox is `0`; an unavailable read or
registration is `null`. `live-sessions` list and exact registration reads
keep legacy terminal history without qualifying it as a current observation.
`waiting` is independent of the turn: `true` means an exact armed background
obligation or status subscription, `false` requires a complete managed
observer and no remaining waiters, and `null` means coverage is unknown. An
idle mux, elapsed timer, or launch-like prose from another tool is never
proof of a waiter or its absence.

The serving host shares one bounded mux batch across list, fleet, show and
live reads. An exact show prioritizes that conversation before the batch cap;
coverage-only federation samples do not start turn reads. The batch uses the
selected Worktrees owner without provisioning, reads
metadata from exact live pane/process bindings, and checks those bindings
again after the transcript read. A small freshness window and failure backoff
limit repeat work; an unavailable or older owner leaves the mux evidence
unknown. POSIX tmux probes use the enclosing caller's native process scope
and deadline. An incomplete probe supplies no turn evidence, and if that
scope has not settled, the observer retains the original cleanup owner and
starts no replacement probe. No pane is woken, attached, or fed input.

`--fleet` requires `bridge_fleet: 1`. It selects configured machine/environment
routes and retains provider-venue coverage without starting discovery or
guessing an SSH alias. Missing, not-ready and unsupported provider routes are
explicit unavailable sources. Profile-load failures remain unavailable topology
evidence even when surviving routes are healthy. An admitted provider-managed
SSH profile remains the route owner; listing does not open an alternative interactive provider
connection. Without an explicit `--project`, fleet listing spans projects.
An explicit project still filters the common inventory.

Multi-environment machines contribute separate declared environment aliases,
including the coordinator's own machine. Only the matching machine and current
platform use the local read; sibling environments use their configured SSH
routes or remain explicitly unavailable. An environment alias excludes its
route independently; a machine key excludes all of that machine's routes.

Use repeatable `--exclude-host NAME` with `--fleet` to preserve an operational
exclusion. The excluded source stays visible and is not contacted. An unknown
or empty exclusion refuses before host contact. A declared SSH alias excludes its
selected route, including a single-environment route addressed by its machine key.
A provider venue exclusion also suppresses its mapped machine routes; those
routes remain explicitly excluded instead of being contacted for other venues.
`--fleet` cannot combine with explicit
`--host` or `local_only`. Declared fleet reads retain the bounded host fan-out
and 15-second per-host limits, with a 60-second aggregate observation deadline;
unfinished reads remain explicit failures. They do not recursively crawl peers.
Caller cancellation cancels and settles owned fleet reads, including queued
hosts that have not yet been contacted.

### Freshness and reachable coverage

The current CLI requests reachable coverage for `list --fleet` and `list
--host HOST` with `coverage=true`. A response containing `fleet_summary.version:
1` uses the reachable-host contract. Preexisting clients omit the optional
query parameter and receive the legacy fleet fold. A current client can read an
older daemon's response without the summary, but must interpret its `complete`
as the legacy result, not a reachable-coverage guarantee.
At the receiving host, an ordinary `local_only` reply also retains strict
`complete` for older coordinators; compatible coordinators use its additive
`complete_authoritative` and versioned freshness evidence.

With reachable coverage, `complete` requires at least one reachable host and
current, complete authoritative evidence for every reachable host. Native
identity reconciliation must succeed; `--active` also requires native activity
coverage. A host that answers but cannot provide compatible evidence is
reachable and incomplete. `sources.hosts` contains only reachable hosts.
`unreachable_hosts` contains each failed route's `reason` and `last_seen` (the
coordinator's last observed response for that route, or `null`); `excluded_hosts`
lists intentional omissions separately. `fleet_summary` reports reachable,
complete, unreachable and excluded counts plus `discovery_complete`, the
independent topology/provider discovery result. For the compatibility release,
`complete_strict` retains the prior all-routes completeness requirement.
An exact selector must still fail closed if an unobserved route could contain
the requested session; reachable coverage alone never proves fleet-wide
absence.

The source owner reports `last_attempt_at` and `last_success_at` as UTC
timestamps (or `null` when the snapshot has no such observation), `in_flight`,
`budget_s`, `state` and `health`. Age is measured with a monotonic clock;
timestamps are diagnostic and need not agree across hosts. A source may be
structurally complete, yet `exceeded` or `refreshing_exceeded`. A healthy source
can exceed its budget; a failed refresh can degrade health without erasing
the last good observation. A Worktrees roster uses its owner's window or
Bridge's 30-second fallback. Native extension observations use a 15-second
budget and the other immediate local session reads use 30 seconds. The
coordinator allows for time spent reading and collecting the fleet, so an
early host's evidence may expire before the aggregate is returned.
The host's monotonic `freshness_sample_offset_s` discounts time before its
source ages were sampled, without comparing wall clocks between hosts.

In the worktree source map, only configured, expected local authority counts
toward that host's completeness; cached foreign contributions or redundant
aliases and registered inventory-only sources are marked `authoritative: false`.
Inventory-only sources can still contribute cached local rows; a failed or
missing inventory-only read does not block authoritative coverage. These
observations remain visible even if their cached rosters are empty; the
`legacy_counted` marker identifies sources that participated in the old
coverage fold, which exact absence checks still require. Local `diagnostic` distinguishes
`local_cache_stale` from `local_cache_incomplete` (the old combined meaning
appears in deprecated `legacy_diagnostic`). Worktrees `wait_limit_seconds`
is the local inventory caller's wait cap (normally five seconds);
`last_refresh.explicit_refresh_wait_limit_seconds` is the separate explicit
refresh cap, with deprecated `goal_seconds` as its alias. Neither is a
freshness budget. When a refresh is in flight, a later targeted read can
observe the result. Inspect the reason and owner before attempting recovery;
repeated fleet reads do not make a missing or incompatible source current.

### Inventory identity and evidence

The projection includes session-backed dormant worktrees, managed conversations,
extension registrations and standalone Hosts observed by the existing inventory.
Empty worktrees remain potential targets, not conversations. Dormant anchors
stay out of this default view. Assignment, liveness and control remain separate:
a running workspace can have `control: unavailable`, and an unavailable source
does not become a complete empty result. Conflicting native identities make
control unavailable rather than selecting a head by arrival order.
Fleet observations with the same machine, registered project, namespace and
normalized directory can share native identity even when one source omits the
worktree ID. That native identity must map to a unique worktree in that scope.
Conflicting worktree assignments remain separate and native selection is ambiguous.
The selected control route does not replace matching managed hosting and transport
metadata; current managed evidence takes precedence over a stopped or ended
observation's retained managed record. A source with a known worktree ID supplies
its location classification, including genuine anchors, when the control
registration omits that ID. The worktrees source takes precedence over
classification inferred by a managed-only observation.
Title, disposition and creator/controller fields use cached owner metadata.
Listing never reads each conversation's transcript or imports native history.
An observed workspace supplies its owning project, even when the native
registration names a member repository. Explicitly conflicting owners remain
separate. Missing liveness, hosting and transport evidence remains unknown.
An event-stream registration does not replace the matching managed native's
hosting metadata. A current matching managed observation takes precedence over
retained history. Mux existence, bare-process liveness and cached bound-process
hints do not establish that the selected native changed hosting mode.

On a cold cache, passive workspace reads can retain compatible row identities
from a stale or incomplete source. This includes exposed project sources and
inventory-only sources, with or without classification. They do not replace
a previously good snapshot, renew its observation window or make discovery
complete. Until a good snapshot exists, later nonempty degraded reads can
update the retained identities. Explicit current-refresh requests still reject
degraded responses. An exact cached `last_session_id` can join a native registration with missing project
or machine metadata; conflicting scope remains separate. Live registration
proves its receiver lease, not that Copilot still serves its native session.
Stale workspace hints do not prove current liveness,
control or permission to resume.

The represented `/live-sessions/resolve` consumer also composes missing scope
through this passive owner projection. An exact native ID can supply its
host-qualified automatic reply address without changing its stored registration.
The resolved peer's `repo` is the canonical owning project; a stored member
repository remains unchanged in the raw registration.
Worktree and qualified live handles require a fresh live registration for the
same unambiguous native owner; cached identity does not renew a heartbeat or
make a wedged, expired or missing registration sendable. Conflicting owners
refuse rather than selecting another conversation. Exact registration-ID and
alias lookup retain their existing compatibility behavior. No registration,
receiver, workspace or session lifecycle effect is performed by resolution.
When a cached owner is known, a qualified address that conflicts with that
owner cannot fall back to a fully scoped raw registration. Without a cached
owner, the existing registration-only resolution remains available.
Older providers can still return missing scope or refuse the same handle;
callers must not treat a newer payload as installed support.

Repeated represented-scope checks project only the selected owner's connected
workspace/native-identity component, retaining every competing cached assignment.
Registration reads use those workspace and native IDs; unrelated managed sessions
do not require database serialization. Each check reads current owner inputs
instead of caching a projection by refresh generation. Case-equivalent local
machine names join before projection without changing stored owner records.

### Archived conversation lookup

Dormant anchor history and managed history whose worktree the current owner no
longer reports stay out of the default roster. Request them explicitly:

```text
agent-bridge --project example --json list --archived
```

`--archived` requires the executing daemon's `bridge_archive: 1` and
`bridge_inventory: 3` capabilities; older peers refuse with 426 rather than
returning the default roster. The response declares `archive_version: 1`, and
every row adds `archived: true|false`. Current conversations remain in the same
response with `archived: false`; a live anchor is never archived. The coordinator
reads the passive worktree roster and indexed native session IDs from the
existing worktree owner's exact records for finalized or archived worktrees.
It does not scan transcripts or
start the Worktrees service. Owner reads share a bounded deadline and concurrency
limit; stale, unindexed or timed-out evidence leaves the source incomplete.
The owner's observation window is not renewed by record reads or projection.
Versioned machine metadata selects its execution machine, not its physical host;
malformed explicit metadata retains history with an unknown machine and liveness.
Joined history preserves the retained managed record's identity, hosting mode,
transport, title and terminal state.
`archived: true` requires confirmed
negative liveness; unknown liveness remains `live: null` and `archived: false`.
Failed owner reads make the source incomplete, not an empty result. Archived rows
keep their retained identities. Listing them does not resume, restore or clean
up any conversation. Archive lookup is a local coordinator read: it cannot
combine with `--host` or `--fleet`. The default response shape is unchanged.

Select remote Bridge hosts explicitly with repeatable `--host`:

```text
agent-bridge --project example --json list --host host-a --host host-b
agent-bridge list --all-projects --active --host host-a --host host-b --json
```

The latter selects only qualified active conversations across all projects,
including managed ACP conversations and standalone Hosts. `live-sessions`
listing is deprecated in favor of the common list. During the compatibility
window its registration-only JSON array remains unchanged, with the warning
on stderr rather than in JSON. The existing `--all-sources`/host-qualified
listing adapter still delegates to the common projection.
`--all` and `--supervisor` retain their registration-only meaning and cannot
be combined with the new source-union selection.

Host selection is bounded to 16 entries, with at most four concurrent reads and
a 15-second deadline per host. The remote `bridge.inventory` carrier operation
requests only that host's local contribution; it never recursively enumerates
the fleet. Every result has a host-qualified `route`; repeated observations of
the same scoped conversation retain alternate `routes`. The response preserves
each selected host's source evidence. An old carrier, an old daemon, a timeout
or unavailable metadata sets `complete: false` without dropping other hosts'
positive observations. No host names are inferred from personal conventions.

This is an additive discovery contract, not selector or lifecycle migration.
Existing `sessions`, `targets` and registration APIs retain their shapes and
effects. Listing clients require the executing daemon's `bridge_inventory: 1`
capability. Unsupported new reads refuse explicitly; rollback leaves existing
commands available. A supported carrier that lacks `bridge.inventory` reports
an unsupported operation for that host. There is no fallback to process
launch, receiver enrollment, service recovery or message submission.

### Exact conversation inspection

`show ID` and `BridgeClient.resolve_bridge(ID, ...)` select a single projected
conversation through the existing `bridge_inventory: 2` read. They accept an
exact workspace handle, native session ID, registration ID or current/retained
managed ID exposed on that row. They do not use substring, profile or
potential-placement matching. Project/CWD scope and explicit `--all-projects`,
`--machine`, `--namespace` and repeatable `--host` selectors have the same meaning
as `list`.

Fleet reconciliation retains `identity_aliases` for managed and registration
IDs whose observed native session matches the selected head. Routes retained
from an older head are not identity aliases. When the head itself is
ambiguous, aliases are retained only as matching evidence for a 409 refusal;
they never select either conflicting conversation.

The version-1 JSON response contains `bridge`, `sources` and `complete`.
Multiple matching conversations or conflicting observed native identities
refuse with `ambiguous_bridge_selector` (409). A missing match is
`bridge_not_found` (404) only for complete evidence; otherwise it is
`bridge_inventory_incomplete` (503). A positively observed single conversation
retains incomplete source evidence, unknown liveness or unavailable control.
This is inspection, not authority to execute its cached route. Effectful callers
must still use the owning operation's current identity and admission checks.

Exact inspection requires `bridge_inventory: 2` in the executing provider's
existing handshake. Version 1 remains sufficient for `list`, but cannot
certify alias-preserving inspection. The JSON inventory envelope remains
version 1 and adds `identity_version: 2`. A selected remote host without that
identity contract retains its positive rows, but makes discovery incomplete,
with `identity_complete: false` in its source evidence. A missing alias then
returns 503, not a false 404.

No new RPC is introduced. An older executing provider refuses `show` before
the inventory read; legacy commands remain available on rollback.
`stop` and `end` keep their existing selectors. Plain `resume` also retains its
existing selector; the opt-in workspace caller below uses common selection. Ordinary `send`,
`read` and `wait` use the exact default described below. No existing endpoint
is deprecated or removed.

### Identity-pinned workspace resume provider

The optional `worktree_exact_resume: 1` health capability adds
`POST /api/v1/worktrees/{worktree_id}/resume/{acp|cli}/exact` with a strict JSON
body, `{"native_session_id": "<selected native ID>"}`. The explicit
`BridgeClient.resume_worktree_exact(worktree_id, native_session_id, mode=...)`
method negotiates that capability from the executing daemon before one POST.
This is a provider-first expansion within HTTP generation 52. The CLI's
opt-in workspace caller is described below; plain lifecycle selectors remain
unchanged.

The workspace's existing native-resume owner still controls admission, history,
hosting and launch. The selected ID must match its authoritative head before
metadata import or launch. Pending handoff, changed head, a live foreign holder,
unconfirmed launch and missing owner capability retain their existing refusals.
ACP and CLI modes retain the selected native identity; they do not create a
replacement conversation. The existing singleton owner can load its known
conversation, but this exact operation never initializes an empty anchor.
Keyed metadata loss still uses the original retained recovery owner and journal;
it cannot substitute a different selected native identity.

The client pins the health-check endpoint and validates the returned workspace,
mode and native identity. It makes no automatic retry or fallback. A lost or
invalid reply reports `native_resume_unconfirmed` with the original identity;
inspect the original operation before deciding whether another resume is safe.
An HTTP failure is not proof that no effects occurred. Older receivers refuse
before POST when they lack the capability. A downgrade after negotiation reaches
an unsupported exact route, not a legacy route that could ignore the identity.
Existing qualified and unqualified resume routes, their callers and their
supported behavior remain unchanged. No old form is deprecated by this change.

### Exact workspace resume

Ordinary `resume ID` selects one workspace-backed conversation through
`bridge_inventory: 2`, then passes both its workspace and native identity to
the released `worktree_exact_resume: 1` operation. Exact worktree, native and
managed aliases share `show`'s project/CWD/repository-entry-point scope.
`--worktree-id ID` additionally requires that exact workspace ID.
`--all-projects`, `--machine` and `--namespace` refine common selection and
use that same selection. `--bridge` remains an explicit alias, while
`--legacy-selector` selects the original session/agent/profile contract.
Selection uses the local serving daemon's inventory;
it does not federate to another Bridge host. Standalone conversations without
a workspace owner refuse rather than use managed-only lifecycle endpoints.

The existing hosting choice remains explicit: ACP by default, or `--cli` for
the native CLI/mux owner. Cached hosting labels never authorize taking over
a live holder. Both modes retain the selected native identity; pending handoff,
changed head and unavailable owner remain native-owner refusals. A known
singleton conversation can resume, but an empty singleton cannot be initialized.

The executing CLI advertises `exact-bridge-workspace-resume` and
`bridge-workspace-resume-default` in `agent-bridge.resume/v1` through
`version --contracts-json`. A prior CLI without the default capability retains
its original plain-resume meaning; use the explicit `--bridge` form only when
that CLI declares its exact capability. An older daemon lacking either required
capability refuses before the corresponding operation. There is no automatic
legacy retry after refusal, rollback or an uncertain result.

This caller never ensures a daemon, selects an agent profile or creates a fresh
conversation. It makes one exact resume attempt and preserves the complete
confirmed server response plus `verb: "loaded"` in JSON. Error JSON retains
the requested target and, once selected, the original workspace/native identity.
Lost or invalid replies remain unconfirmed, not successful resumes or permission
to replay. `--force`/`--reclaim`, `--worktree-writer-file` and
`--retained-recovery-file` retain their existing specialized contracts by
default. Combining them with explicit `--bridge` is rejected before input files,
stdin or discovery.

Existing `--strict` and `--require-agent-hosting` resume forms retain their
original selectors by default. This also supports older or still-running
Dispatch producers that do not supply the child compatibility environment.
Explicit `--bridge` selects the common exact owner with either compatible
option; it does not weaken strictness or the hosting fence.

Programmatic retained-resume producers can set
`AGENT_BRIDGE_LEGACY_RESUME=1` in the child invocation's environment when no
selector flag is supplied. Explicit `--bridge` overrides that compatibility
choice. No Dispatch update is required: the retained argument forms above
already preserve its original selectors. A child-scoped setting does not
change its parent environment or add syntax that an older CLI would reject.
This compatibility choice affects
selection only, not ownership checks, hosting fences or native recovery.

### Reader-first identity-pinned local managed stop

The current expansion advertises `managed_exact_stop_reader: 1`, not
`managed_exact_stop: 1`. Production exact-stop writes are disabled in source.
The exact HTTP route and database writer refuse with
`native_stop_reader_first_required` before writing intent or changing the
client. This is not a user configuration switch. Existing stop operations keep
their prior behavior for absent or legacy opaque intent.

The reader contract recognizes `managed-exact-stop:1:<opaque token>` in the
existing stop-token column. Ordinary sends cannot consume that intent, even
after a database reopen. A matching explicit resume can consume it through the
existing recovery owner; an unknown token-family revision refuses recovery with
`native_stop_stored_contract_unsupported` before attach. Legacy opaque stop
tokens retain their original meaning. Keyed sends still return an existing
historical receipt without resuming, while a new operation receives the same
pre-admission refusal as an ordinary send.
Legacy stop renews an already stored supported exact token without downgrading
its meaning. An unsupported revision refuses before teardown or token mutation.
This preserves existing intent; it does not enable new exact-stop production.

Public ordinary and exact workspace resume enter that same task-bound
admission before their hosting preflight. Background recovery remains dormant
in memory and storage while exact intent is present. The admission retains the
requested recovery policy and applies it only after successful token
consumption. Failed or superseded recovery does not arm automatic attachment,
including after restart, or revoke another task's completed recovery.
If a cold reconnect is confirmed while public resume awaits its final owner
check, admission completion reconciles that same reconnect's recorded provider
response. It does not leave recovery disabled after consuming the token, or
enable recovery before token consumption.
If attachment succeeds but the final owner check fails, a matching explicit
retry completes the same admission without loading the conversation again.
It rechecks the attached client, persisted native identity and final owner head
before consuming intent. A changed identity or unknown cold reconnect remains
fenced; retry does not resubmit a reconnect prompt.
If the reconnect response arrives after the failed owner check, a later
explicit managed resume also restores its deferred policy through the validated
live-reuse path. An unrelated historical response does not grant that policy.

This reader release precedes a separately reviewed writer and rollback-support
transition. A source release is not installed reader adoption. Do not enable the
writer while supported rollback readers can ignore the stored meaning. Qualify
the future writer's serialized records against the released reader contract
before enabling writes; a schema number or endpoint handshake alone is not
that proof. No retirement of pre-expansion readers is claimed here.

The following provider behavior is staged and is not currently enabled.
The future optional `managed_exact_stop: 1` health capability adds
`POST /api/v1/sessions/{managed_session_id}/stop/exact`. Its strict JSON body is
`{"native_session_id": "<selected native ID>"}`. `BridgeClient.stop_managed_exact`
and opt-in `agent-bridge stop --bridge <target>` negotiate `managed_exact_stop: 1`
before posting, resolve one exact local managed bridge (supporting `--all-projects`,
`--machine`, and `--namespace` with `--bridge`), refuse `--force`/`--grace`/`--reap-host`
and non-managed CLI/mux targets, and never fall back to the legacy stop route.
Plain `agent-bridge stop` (or `--legacy-selector`) retains its existing behavior
while production exact-stop writes remain disabled (`WRITE_VERSION = 0`).

The provider accepts the exact managed record ID, not a name, prefix, workspace
handle or native alias. Its existing local ACP owner checks the same in-memory
object, persisted native identity and live client's native identity under the
turn and lifecycle locks before writing stop intent or shutting down its client.
It rechecks after awaited teardown steps before acting on the client again.
Unsupported remote owners and
changed identities refuse. Background work still blocks stop. This operation
does not send a cooperative notice, drain or clear pending prompts, resume,
create, force-stop, reclaim a Host or finalize even an unused worktree.

A confirmed response binds `session_id` and `native_session_id` and reports
`status: "stopped", host_reclaimed: false`. The managed conversation, its target,
history and pending prompts remain retained for resume. Releasing the existing
active-control lease is not ending the conversation or releasing its durable
placement. Atomic placement admission remains a separate lifecycle gate.
A missing managed record is a refusal, never an already-stopped confirmation.
Transport loss, interrupted teardown or an unconfirmed response requires
inspection of the original operation, not automatic retry or a legacy fallback.
Failed cancel or shutdown retains an unknown outcome rather than returning a
stopped confirmation.
For a running locally owned native prompt, exact cancellation stays attached
and waits for the original RPC to settle before frontend teardown.
Failed connection closure, Host-stream closure or unconfirmed classic-process
exit retains the unresolved client handles. These strict outcomes are opt-in;
the existing best-effort client shutdown remains available to legacy callers.
One ten-second budget bounds asynchronous exact-stop admission and teardown,
including cancellation submission. Lock contention before admission returns
`native_stop_lifecycle_busy` without writing stop intent. Native settlement
requires an attached, active local RPC or a successful RPC observed on the
same current client. Cached `idle` or `stopped` status, completion flags alone,
and a missing client do not establish native quiescence. These cases return
`native_stop_settlement_unavailable` before effects, including a repeated stop
after its client was closed. A later native `running` event invalidates the
observed completion; a heuristic `idle` event cannot restore it.
The current Session Host owner offers only best-effort detach, which suppresses
failed writes. Host-backed exact stop therefore returns
`native_stop_detach_unavailable` before stop intent, cancellation or cleanup.
It must not claim a non-reclaiming detach until that owner supplies a confirmed
contract. The staged classic local ACP contract is separate; legacy Host stop is
unchanged and is not an automatic fallback.
Once exact stop is admitted, its durable intent fences ordinary prompt
admission, implicit resume, handoff and queued-turn drain. An unconfirmed stop
cannot consume retained pending rows. An explicit manual resume can cross only
the stop token captured by its existing task-bound admission and clears that
token through the existing compare-and-clear owner. The token is an admission
fence, never proof that native work stopped. An admitted timeout remains
unconfirmed and retains the original operation's state.
The matching manual-recovery task can pass the hosting fence despite the old
transient wind-down flag. A newer stop token or notice still refuses recovery.
That transient flag clears only after successful recovery and confirmed token
consumption; repository-policy refusal does not release the original fence.
Prompt admission blocked by this intent returns `exact_stop_requires_resume`,
not `session_stopped`. An unconfirmed exact stop can leave an active session;
cooperative stop must not interpret that refusal as an already-stopped success.
Ordinary send retains the distinct pre-admission refusal instead of reporting
unknown prompt admission.
Logical stop does not prove that every independent Host resource was reclaimed.

### Identity-pinned local managed end

The optional `managed_exact_end: 1` health capability adds
`POST /api/v1/sessions/{managed_session_id}/end/exact` with strict JSON body
`{"native_session_id": "<selected native ID>", "if_idle": false}`.
`BridgeClient.end_managed_exact` and opt-in `agent-bridge end --bridge <target>`
negotiate `managed_exact_end: 1` before posting, resolve one exact local managed
bridge under a single shared command deadline (supporting `--all-projects`,
`--machine`, `--namespace` and `--if-idle` with `--bridge`), refuse `--force`
(exit 2) and `--dry-run` for managed ACP targets, and never fall back to legacy
`DELETE /api/v1/sessions/{id}`. Plain `agent-bridge end` (or
`--legacy-selector`) retains its existing selector and options for compatibility.

The provider accepts only the exact managed record ID, never a name, prefix,
workspace handle or native alias. Under the shared turn-start, teardown-fence
and lifecycle locks (bounded across lock acquisition and teardown by one
ten-second deadline), its existing local owner verifies that the in-memory
object, persisted row and attached client still hold `native_session_id`,
rejects non-local or relationship-owned targets (`native_end_owner_unsupported`),
retained runtime/recovery custody (`native_end_custody_held`), active
background sub-agents (`native_end_busy`), and (when `if_idle` is set) running
turns, unresolved unattached or adopted Host turns (`native_end_not_idle`), or
queued prompts (`native_end_pending_prompts`) before teardown. Confirmed
teardown preserves the workspace (skipping zero-turn worktree cleanup) and
returns `status: "ended"`, `assignment_released: true`,
`history_preserved: true`: Bridge removes the managed record and releases its
worktree ownership without deleting Copilot native conversation history or
unrelated owners/messages. Unconfirmed teardown, stalled cleanup timeouts,
unstructured post-attempt server failures and transport drops retain
unfinished ownership and report `native_end_unconfirmed` (502) without
automatic retry.

### Identity-pinned local CLI/mux end and stop

The optional `live_exact_end: 1` and `live_exact_stop: 1` health capabilities add
`POST /api/v1/live-sessions/{native_session_id}/end/exact` and
`POST /api/v1/live-sessions/{native_session_id}/stop/exact` with strict JSON
bodies binding `worktree_id`, `if_idle` (`end`), `force`, and `dry_run`.
`BridgeClient.end_live_exact`, `BridgeClient.stop_live_exact`, and opt-in
`agent-bridge end --bridge` / `stop --bridge` negotiate these capabilities for
local represented CLI/mux sessions (`managed_session_id: null`,
`control: registered`, including `hosting: session_host`, `mux`, or `cli`) without
falling back to legacy routes or unguarded `restart`.

Selection requires a current exact identifier (never a retired alias in
`identity_aliases`). Both routes fence concurrent registration, CLI-mode
reservations, inbox enqueue, and inbox delivery while verifying exact locality,
retained custody, active managed ownership, standalone Session Host exit, fresh
turn quiescence, sub-agents, in-flight tools/input, and `agent-worktrees
end-session` pane topology, attachment, and lock-to-pane identity. `--dry-run`
performs the same read-only eligibility check without writing stop intent or
signaling the mux. `--force` selects hard pinned-pane kill only after every
identity, custody, attachment, topology, and busyness check passes; it never
bypasses identity, custody, or live-use protection. Confirmed `end` retires the
exact live registration and releases its CLI placement assignment and self-claimed
reservation while preserving workspace and native history; `stop` retires the
exact live registration while preserving CLI placement assignment.

### Guarded placement admission and anchor break-glass

The `guarded_placement_admission: 1` health capability enforces atomic
active and last-assigned placement admission through `SessionManager` and
SQLite `BEGIN IMMEDIATE` transactions:

- Creating a new worktree starts a new session, while resuming an existing
  worktree selects its prior native session and refuses when a legacy
  handoff is pending.
- A local worktree with any non-ended managed session (active, `stopped`,
  `failed`, unknown launch, or rehydrated after daemon restart), active
  `worktree_ownership`, or fresh live CLI session refuses another `create`
  with HTTP 409 `placement_assigned` until explicit `end` releases the
  assignment (without deleting Copilot native history or unrelated owners).
  The ground-layer head guard cross-checks bridge IDs, native ACP IDs, and
  fresh live CLI sessions so live/stopped heads are never treated as stale.
- Anchor-root creation on a worktree-capable repository defaults to managed
  worktree allocation. Direct anchor creation refuses with HTTP 409
  `anchor_direct_requires_break_glass` unless explicit `--anchor`
  (`anchor_direct: true`) and scoped `--break-glass direct-anchor` are
  supplied; creating a second bridge on an already-assigned anchor requires
  `--anchor --break-glass additional-anchor` (else HTTP 409
  `anchor_additional_requires_break_glass`). Both break-glass modes verify
  local repository eligibility, reject pending handoffs
  (`worktree_head_pending`), and refuse retained runtime/recovery custody
  (`anchor_custody_held`) before effects. Older daemons lacking
  `guarded_placement_admission: 1` refuse `--anchor`/`--break-glass`
  requests with HTTP 426 before POST.

### Ordinary selector defaults and legacy support

The CLI contract `bridge-cli/ordinary-selectors/v2` makes plain `send ID PROMPT`,
`read ID` and `wait ID` select the same exact, project-scoped conversation as
`show`. `--bridge` remains a supported explicit alias. These commands do not
ensure a service, resume a dormant conversation, select an agent profile or
follow a successor. `--host HOST` selects one configured host without also
requiring `--bridge`. Capability and identity checks remain at the executing
owners; unsupported providers refuse before the affected operation, without
trying the legacy selector.

This is an intentional CLI-default transition. Use `--legacy-selector` on the
new CLI to retain the previous selector, output and effects, including implicit
resume for a legacy ordinary send and delivery-cursor reads. The two selector
flags are mutually exclusive. Exact project/host filters cannot be combined
with legacy selection. No legacy retirement date is declared: removal needs
separate review and evidence for the supported consumer-upgrade and
provider-rollback window.

Explicit specialized options continue to select their existing operations
unless `--bridge` explicitly requests exact selection. Send modes include
force/queue, full-history replay, alternate kind/delivery, delivery/reply waits,
prepared startup, native fences, receipts and settlement. Observation modes
include event ranges/cursors, `--tail`, message receipts, `--no-follow`,
attention/position and expansion. Their existing validation, output and effects
are unchanged. Explicit `--bridge` still applies the exact mode's option
validation; it does not silently ignore incompatible controls.

Dispatch continuation uses the existing startup-bound send form on local and
fleet hosts. Its communication/process timeout options explicitly retain that
continuation operation, including stopped-session resume, rather than ordinary
exact send. The producer emits no new selector flag to prior CLIs and adds no
capability probe or second SSH command.

Qualified `live:<machine>:<project>:<worktree>` reply addresses also retain the
existing peer operation, including exact registered-ID lookup precedence and
host-qualified delivery. An explicit `--bridge` with that address refuses the
mixed mode rather than changing owners. Worktree startup requests the existing
JSON resume response and sends to its returned session ID, not the worktree
handle. Missing or invalid identity refuses before send. The JSON startup
result retains that same ID without a second, possibly newer head lookup.

Worktrees' generated related-repository dispatch and exploration examples use
`--legacy-selector` for venue and machine profiles. Those examples deliberately
permit startup instead of exact conversation lookup. They target this CLI;
after rolling the CLI back, use its previous syntax without the new option.

For existing automated observation callers, invocation-scoped
`AGENT_BRIDGE_LEGACY_OBSERVATION=1` retains the prior read/wait owner when no
selector flag is supplied. Explicit `--bridge` still wins. Dispatch sets this
only in each observation child's environment; it does not change the parent
environment, wait arguments, delivery cursor, output or subprocess deadline.
Older CLIs ignore that configuration and already use the same prior operation.
This preserves mixed-version observation without sending an unsupported flag,
adding a help probe or inferring the worker's project from its controller.

Older CLIs keep their previous syntax against the expanded providers. A new
CLI with an older daemon gives the declared capability refusal; a caller may
deliberately choose `--legacy-selector` when its weaker semantics are suitable.
After rolling the CLI itself back, use that CLI's previous syntax, not the new
compatibility flag. No automated caller in this change emits a new flag to an
unqualified older executable. The API/HTTP/carrier contracts and stored data
are unchanged.

### Exact local conversation observation

Ordinary `read ID` and `wait ID` use the same exact selector as `show`,
with the same project/CWD scope, `--all-projects`, `--machine` and `--namespace`.
Without `--host`, they require `bridge_inventory: 2` and
`result_native_identity: 1` from the executing daemon and read its local
inventory only. They do not consume cached fleet routes.
A Bridge-managed ACP conversation whose worker is remote can still be observed
through its local owning daemon.

Add one `--host HOST` to select another configured Bridge host explicitly.
Selection reads only that host's inventory and pins its host-qualified route,
result-owner ID and native ID. The local daemon must advertise
`remote_native_result: 1`; the remote owner must support exact native results.
Each snapshot negotiates support again through the existing authenticated HTTP
and carrier adapters below. Missing support refuses explicitly, with no local
fallback or following a different host's merged row. Represented waits recheck
the exact registration on the selected host after each snapshot, not the
observer's local registry.
An empty explicit host refuses before client selection. If a remote `read`
exhausts its finite result deadline, it reports `bridge_observation_timeout`
(504), not a partial result or local fallback.

`--bridge` explicitly selects this same mode. Existing event-cursor,
historical-session, workspace-following and attention operations remain
available through their explicit options or `--legacy-selector`. Archive lookup
and represented attention still need their own common consumer contracts.
Unsupported providers refuse the exact mode before reading inventory; there
is no automatic fallback to the legacy selector.

The selected row must expose a current managed ID, registered ID or matching
retained managed ID. Current managed observation takes precedence when both
owners represent the same native conversation. A metadata-only conversation
refuses with `bridge_observation_unavailable` (409), rather than hydrate a
control record, load native history or resume the conversation. Selection errors
retain the 404/409/503 distinctions above.

`read --bridge` returns one bounded result snapshot for either hosting mode.
JSON retains the result-snapshot schema and reports the available fidelity.
`--tail` sets the item bound; `--max-items` and `--max-text-chars` keep the existing
snapshot limits. The read is always cursor-neutral and finite, including with
`--no-follow`. ACP event ranges and message receipts are not snapshot positions:
`--range`, `--event`, `--since` and `--message-id` refuse in this mode.

`wait --bridge` polls bounded snapshots of that exact conversation until idle,
terminal state, identity change or command timeout. It never follows a successor.
JSON contains `settled`, `reason` and the final `snapshot`; `settled: true`
means the observation stopped on a reported state, not that a prompt was
delivered or consumed. A timeout reports `settled: false`. Represented waits
also inspect the exact registration after each snapshot, within the same
deadline, so expiry or takeover during the result read is not reported as idle.
An explicitly running current turn also takes precedence over an earlier idle snapshot.
Attention/position options refuse in this
mode rather than silently weaken the existing owned attention contract.
The command deadline starts before client initialization and selection, including
the initial health check. It bounds capability checks,
HTTP reads and retry delays. An expired deadline starts no new poll. A timeout
keeps only the last snapshot observed within the budget, or `null` if none.
Finite repository/provider lookups share that budget and retain their existing
owned-process cleanup. Cleanup can finish after the observation deadline.
HTTP response reads reduce the socket timeout before each raw read, including
headers and error bodies; a slowly streaming response does not renew the budget.
A timeout selected by the command deadline remains observation expiry even if
the socket backend returns just before the monotonic cutoff. An independently
shorter socket timeout retains its own error. HTTP error-body fallback does not
replace a deadline exception with the HTTP status.
Recoverable `wedged` state does not settle a wait; observation continues until
recovery, a terminal state, identity change or timeout.

Both operations connect without ensuring a daemon, use the existing result
owners, and change no delivery cursor, workspace, registration, assignment or
conversation. Result identity adds the optional `native_session_id` field;
legacy callers can ignore it. The new mode pins both the selected result-owner
ID and native ID. A result for a different snapshot or native ID refuses with
`bridge_observation_identity_changed` (409). Errors do not cause profile
fallback, metadata hydration, replacement or replay.
The same refusal applies if native recreation changes identity during snapshot
construction. An older provider without `result_native_identity: 1` refuses the
new mode before reading results; legacy result reads remain available.

Owned exact reads select the additive `native_only=true` option on the existing
result API. Completed text is available only when its original retained turn
record identifies the selected native conversation. Missing or different origin
returns `unsupported_for_target`, not an answer relabelled from an earlier native
conversation. Ordinary managed turns, including drained queued turns, record
completed-result origin separately from native transport enrollment. The producer
retains the admitted ACP client and native identity, checks them before and after
the prompt, and commits the origin with the successful response. The version-one
origin binds the managed turn, native ID, response, stop reason and completion
time. It survives database reopen; changed result content invalidates it.
Failed or cancelled prompts and changed clients or identities do not gain origin.
Older rows remain unconfirmed. Compatible older writers ignore the additive
column; content they rewrite cannot retain a valid proof. Legacy readers keep
their existing result contract. This does not populate native admission,
acceptance or consumption receipts from ordinary queue observations.
Managed event history, active-work, pending-input and attention
projections have no native content-origin contract, so exact owned observations
omit them and report reduced fidelity. This does not enroll a producer or require
installation custody to read state. A legacy result read without `native_only`
keeps its existing history and fidelity; no stored turn or event is changed.
Represented exact reads also request `native_only=true`. A represented alias can
combine event histories from different native IDs. Such a read refuses with 409
because the combined history has no per-event native content-origin contract,
even when the alias existed before selection. Legacy represented reads keep
their combined history. Exact reads recheck registration and aliases after
projection so an alias created during projection also refuses with 409.
This adds only indexed registration/alias reads to exact represented snapshots;
legacy snapshots do not perform the extra recheck.

The [contained source runner](../../../TESTING.md) can select
`tests/test_bridge_inventory.py`, `tests/test_bridge_listing_cli.py` and
`tests/test_bridge_fleet_inventory.py` with `--allow-explicit-tiers`.
`tests/test_bridge_active_fleet.py` exercises the requested CLI through the
real client and HTTP API, capability refusal before inventory contact,
declared-route exclusions and unchanged deprecated JSON. It uses synthetic
owners, not live fleet or deployment evidence.
`tests/test_bridge_observation_cli.py` qualifies explicit local and single-host
read/wait selection, bounded output, registration rechecks, refusal and
unchanged legacy-option boundaries.
`tests/test_native_result_snapshot.py` qualifies matching, different and
unconfirmed original content origins without changing legacy reads. Its real
managed prompt producer controls include direct and queued delivery, database
reopen, pre-origin schema adoption, client/identity replacement, failed and
cancelled prompts, and content rewritten by a compatible writer.
The packet uses synthetic five-host observations and private registry fixtures.
It exercises the actual CLI/client/API serialization and unsupported-capability
refusal without native execution. It does not certify installed fleet adoption.

### Remote native-result provider foundation

The existing authenticated SSH carrier accepts the additive read-only
`bridge.result_snapshot` operation at operation version 1. This expands the
provider before migrating any CLI or HTTP consumer. Existing operations,
versions and defaults are unchanged; no old form is deprecated.

The request supplies the exact `session_id`, its expected `native_session_id`
and a Boolean `represented` owner choice. Optional `position` is the existing
opaque result position, not an event-delivery cursor. Bounds use the native
result limits: 1-100 items (default 20) and 256-20000 text characters (default
6000), with positions limited to 2048 characters. Invalid requests refuse
before acquiring a local client.

The receiver calls only that owner's existing native-only result method. The
serving HTTP generation must advertise `result_native_identity: 1`; package
version is not evidence of support. Both receiving and requesting adapters
validate the result schema, exact snapshot/native identity and requested
bounds. Identity changes refuse with 409; an invalid peer result refuses with
502. A result can report a successor, but the operation never follows it.

Each observation has a 15-second deadline, including carrier acquisition at
the requesting service and HTTP negotiation/read at the receiver. It starts
no Bridge daemon or conversation, enrolls no receiver, writes no delivery
cursor and does not send, resume or expand retained result details. The
existing carrier connection owner still controls connection acquisition and
reconnection.

An older carrier refuses this operation with 501 `unsupported_operation`;
an older serving HTTP generation returns its existing 426 capability refusal.
Neither outcome triggers a history fallback, effectful retry or automatic
upgrade. Ordinary read/wait callers continue using their prior contracts on
provider rollback. `tests/test_remote_result_snapshot.py` qualifies this
foundation; installed remote observation and CLI adoption are not claimed.

### Exact remote HTTP result reads

The carrier provider above is available from Bridge `0.9.540-dev1`.
The additive `remote_native_result: 1` HTTP capability exposes
`GET /api/v1/remote/{host}/sessions/{session_id}/result` and
`BridgeClient.get_remote_result_snapshot(...)`. The caller supplies the
exact host, result-owner ID, expected `native_session_id` and explicit
`represented` Boolean. Position and item/text bounds retain the carrier's
meaning. This is a result read, not inventory selection or permission to
execute a cached route.

The client checks the running HTTP generation's capability on every attempt
before requesting the new endpoint. Health negotiation and result reads share
one 15-second deadline, reduced by any enclosing observation deadline.
The existing service owns the carrier read; both carrier adapters and the
HTTP client validate the result's schema, exact identity and content bounds.
Older HTTP peers refuse with 426 before receiving the new request. An older
carrier's 501 and identity/bounds failures retain their original meaning,
without history fallback, service recovery or message effects.

This expands the HTTP provider and offers an explicitly selected client
method used by ordinary exact read/wait callers. No old endpoint, parameter
or response is deprecated or removed.
The real HTTP/carrier/native-result tests in `test_remote_result_snapshot.py`
check both owning modes and unchanged database state. They do not prove
installed remote adoption or model-facing message consumption.

### Exact remote native prompt carrier foundation

The existing authenticated carrier accepts the additive `session.native_prompt`
operation at carrier operation version 2. Its explicit service method is
`submit_native_prompt(host, session_id=..., native_session_id=...,
invocation_key=..., prompt=..., caller_id=...)`. This carrier foundation
does not change ordinary CLI host selection or defaults. The separately
negotiated HTTP expansion is described below.

The request requires an exact managed result-owner ID, expected native ID and
original nonblank invocation key. Prompt and caller bounds are validated before
client acquisition; queue, resume and creation controls are not accepted.
After carrier acquisition, the caller uses its public `encode_request` contract
to validate the complete escaped JSON envelope against that carrier's negotiated
outbound limit. Preflight and actual submission use the same correlation ID and
payload. Oversized ASCII, Unicode or escaped content refuses with 413 before
queueing, retaining the original native binding. Character counts alone do not
define the frame budget. A local carrier without this encoding contract refuses
with 426; it does not guess the peer's limit. The actual request owner rechecks
encoding before queueing if transport state changes.
The receiver reuses the existing keyed native admission owner with `no_resume`
and exact-owner checks. A native alias for another managed record refuses before
the native POST. Existing local callers retain their supported alias behavior.

Admission returns the existing version-1 native send receipt only when the
managed owner, native ID, original key, accepted admission, nonqueued state and
integer turn index match. This proves admission, not prompt completion or
model-facing consumption. An explicit same-key recovery returns the original
turn; a changed prompt conflicts rather than creates another turn.

The service makes one carrier request, without the generic remote request
owner's reconnect/replay loop. Its finite deadline includes lease acquisition
and request observation; the receiver separately bounds its native HTTP
negotiation/admission observation to 20 seconds. Lease cleanup can finish after
the caller deadline. A lost response, disconnect, timeout, unclassified failure
or mismatched receipt reports `native_prompt_admission_unknown`, retaining the
original identity and key. It neither cancels native work nor permits a fresh-key
resend. Known native refusals retain their typed reason under
`native_prompt_refused`; they are not durable non-admission settlements.
Malformed reply envelopes and lease-cleanup failures after submission also
retain unknown admission rather than trigger replay.
Typed native error replies retain their meaning only when managed owner,
native ID and original key all match. Missing or different bindings become
unknown admission with the caller's original binding. Prior-carrier protocol
refusals remain explicit pre-effect outcomes.

Prior carriers refuse the unknown operation with 501 before native client
acquisition; version 1 refuses this mutation with 426. Prior native providers
without keyed no-resume admission refuse before the native POST. No old
operation, syntax or response is retired. Consumers must wait for this carrier
expansion's qualification and release, then negotiate their own serving-runtime
support. The HTTP expansion below follows the released carrier provider.

`tests/test_remote_native_prompt.py` exercises the service/carrier/native
client/API seam, one-turn same-key recovery and conflict, post-commit response
loss, exact-owner refusal, prior peers, deadlines and one-attempt cleanup.
The existing native admission controls remain selected in the same path-gated
Linux/Windows jobs with their original budgets. Synthetic fixture validation
does not authorize installed rollout, receiver repair or retained-message replay.

### Exact remote registered-inbox carrier foundation

The additive `live_session.exact_prompt` operation uses carrier operation
version 2. Its explicit service method is
`submit_exact_live_prompt(host, session_id=..., invocation_key=..., sender=...,
prompt=...)`. This is a carrier provider expansion, not ordinary CLI
adoption. The HTTP adapter below is separate. Existing `live_session.send`, qualified-peer commands and defaults
remain unchanged. No old form is deprecated or removed.

The request requires one raw registered native session ID, original key, sender
and nonblank prompt. IDs use the carrier's safe ASCII identifier form; session
and key are bounded to 256 characters, sender to 128, and prompt to 1,048,576.
Unknown fields, reply waits and alternate delivery, creation or resume controls
refuse before acquiring the local inbox client. Version 1 refuses with 426;
prior carriers reject the unknown operation with 501 before effects.

The receiver negotiates `live_exact_send: 1` from its selected HTTP endpoint
and posts once to the existing inbox API with `exact_session=true`, the same
expected raw session and original key, `kind=prompt` and `delivery=steer`.
Atomic current-registration, alias, takeover, freshness, enrollment and key
conflict checks remain with the existing inbox owner. No target lookup can
redirect this request to a workspace's successor. A duplicate synthetic
same-key request returns the original message ID; changed content cannot
allocate another message.

The version-1 response binds `session_id`, `invocation_key`, `sender`, positive
integer `message_id` and `admission=accepted`. This proves inbox admission,
not SDK acceptance, model consumption or a completed response. No turn index
or streaming guarantee is inferred from this inbox receipt.

The sender makes one encoded carrier attempt with the same correlation ID
for frame preflight and submission. Its default 20-second deadline includes
lease acquisition; the receiver separately bounds HTTP negotiation and response
observation to 20 seconds, reduced by an enclosing deadline. Cleanup can finish
after a deadline. An oversized encoded frame refuses before mutation. Missing
local frame support and a prior HTTP provider refuse explicitly.

Lost replies, mismatched receipts, cleanup failures and errors after the inbox
POST report `exact_live_prompt_admission_unknown`, preserving the original
session, sender and key. Even a 426 after that POST is not proof of refusal.
Other local errors are also conservatively unknown unless capability refusal
is established before the POST. There is no reconnect, fallback, cancellation
or automatic same-key or fresh-key replay. Observe the original message through
its existing owner; this operation adds no recovery or settlement authority.

`tests/test_remote_live_prompt.py` exercises the carrier and real inbox API,
including exact admission, response loss, synthetic duplicate/conflict controls,
alias/takeover/freshness refusal, prior peers and frame limits. The existing
path-gated Linux and Windows jobs retain their budgets and earlier controls.
The HTTP adapter and opt-in CLI consumer use this provider after its normal
source release. Source fixtures do not authorize deployment,
receiver enrollment or replay of retained operator messages.

### Exact remote HTTP registered-inbox admission

The additive `remote_exact_live_prompt: 1` HTTP capability exposes
`POST /api/v1/remote/{host}/live-sessions/{session_id}/exact-prompt` and
`BridgeClient.submit_remote_exact_live_prompt(...)`. The caller supplies the
exact host, raw registered session ID, original `invocation_key`, `sender` and
nonblank `prompt`. The strict body accepts no other fields. It reuses the
released carrier provider above, not managed native-turn admission or the
legacy alias-following live-send operation.

The client negotiates this capability from the serving HTTP generation.
Negotiation and admission observation share a 20-second deadline, reduced by
an enclosing deadline. The endpoint stays fixed across health and the single
POST. A prior or rolled-back HTTP provider without this capability refuses
with 426 before that POST; a prior carrier returns 501 before inbox effects.
Older callers retain their existing HTTP operations and defaults. No old form
is deprecated or removed. Ordinary CLI selection changes only with the
explicit `--bridge --host HOST` adoption described below.

The version-1 response adds the requested `host` to the carrier receipt.
Host, raw session, sender and original key must match. A positive integer
message ID proves inbox admission only, not receiver acceptance, model
consumption or a completed response. Bound typed refusals retain their
meaning. Lost replies, post-admission interruption, generic HTTP errors and
mismatched receipts return `exact_live_prompt_admission_unknown`, preserve
the original binding and prohibit automatic replay. There is no reconnect,
fallback, resume, creation, enrollment or cancellation path.

`tests/test_remote_live_prompt_http.py` exercises the HTTP, carrier and actual
inbox API with synthetic messages, prior-provider refusal and lost responses.
Actor-free unit controls cover endpoint pinning, identity mismatch,
interruption, deadlines and bound versus unbound errors. These tests do not
authorize installed rollout or retained-message replay. Ordinary registered
CLI adoption follows this adapter's qualification and normal source release.

### Exact remote HTTP native prompt admission

The additive `remote_native_prompt: 1` HTTP capability exposes
`POST /api/v1/remote/{host}/sessions/{session_id}/native-prompt` and
`BridgeClient.submit_remote_native_prompt(...)`. The caller supplies the
exact host, managed owner ID, expected `native_session_id`, original
`invocation_key`, `prompt` and optional `caller_id`. The body accepts no
queue, resume or creation controls. The service reuses the released carrier
provider above; remote session creation is not a fallback.

The client negotiates the serving HTTP generation's capability before the
POST. Prior HTTP providers refuse with 426 without receiving that POST.
Negotiation and admission observation share a 20-second deadline, reduced by
any enclosing deadline. The selected endpoint stays fixed across the check
and POST. The client makes one POST, with both HTTP and outer protocol
retries disabled. A drain response does not trigger endpoint replacement or
resubmission. Preflight can retry an unavailable health read within the same
deadline; it cannot replay an admission attempt.

HTTP replies add the requested `host` to the carrier's original receipt or
typed error binding. Success requires matching host, managed owner, native
ID and original key, plus the carrier receipt's accepted, nonqueued state
and turn index. A bound prior-carrier refusal or native refusal retains its
typed meaning. Missing or changed reply bindings, unclassified HTTP errors,
response loss, post-attempt interruption and post-attempt deadline expiry become
`native_prompt_admission_unknown` with the original host, identity and key.
They do not authorize a fresh-key resend, recovery, cancellation or creation.
A protocol preflight refusal remains distinct from an unbound 426 returned
after an attempted POST.

Interrupting the caller after entering the POST attempt boundary reports
unknown admission with the original binding and key; the CLI exits 70. It
does not cancel the remote turn or authorize another send. Interruption
before the POST retains ordinary local interruption behavior and sends
nothing. Interruption during a later result wait remains a separate
incomplete observation of already-confirmed admission.

This is an additive provider and explicit client method. The exact CLI
consumer below negotiates it separately. Supported old operations
retain their syntax, response and effects. Provider rollback gives the
declared capability refusal; it does not select an effectful legacy fallback.
The synthetic HTTP/carrier/native-API seam in
`tests/test_remote_native_prompt_http.py` proves one native turn and no
automatic replay after response loss. It does not prove live rollout or
model-facing consumption.

### Exact local ordinary prompt submission

Ordinary `send ID "prompt"` uses the same project-scoped exact selector as
`show`, using only the local daemon's inventory when `--host` is absent.
It accepts `--all-projects`, `--machine` and `--namespace`. Explicit-host
managed sends are described below. Selection requires
`bridge_inventory: 2`; unavailable or ambiguous evidence never falls back to
agent/profile matching. `--bridge` remains an explicit alias. The legacy
`send` operation remains available through `--legacy-selector` and specialized
options, with no retirement in this release.
An HTTP or connection failure during selection returns `refused_unavailable`
with reason `bridge_selection_unavailable` and exit code 69, before any admission.
This includes the real client's initial health and compatibility preflight.

The selected row must identify an existing conversation and a durable input
owner. A retained managed owner may accept input while its carrier is stopped,
busy or unavailable; a running inventory observation is not required.
A live exact registration remains an input source independently of retained
managed history or the hosting label. Retained metadata alone does not grant
effect control, and its presence does not hide a compatible current inbox.
This operation never ensures a daemon, hydrates metadata, resumes a dormant
conversation or creates a replacement. Metadata-only rows without an input
owner are not fabricated into managed conversations.

Default listings still omit non-live anchor conversations. Local exact selection
checks the supported `bridge_inventory: 3` retained-managed projection before
accepting a version-2 match, so identically named live and stopped anchors
across projects remain ambiguous. A pre-request version-3 capability refusal
preserves a prior provider's positive version-2 selection; other expansion
failures do not silently select the earlier row. Missing targets still require
the supported expansion. Explicit-host behavior is unchanged. The coordinator
keeps its authoritative SSH/machine normalization and the same project, machine,
namespace and ambiguity checks. A writable idle owner remains eligible even
when its carrier is unavailable or its summary says `at_rest`; that summary is
not a read-only-history marker. Read-only and ended history cannot become input
owners. A prior provider refuses unsupported expansion before mutation. This
does not broaden default listings, hydrate native history, resolve profile names
or follow a successor.

For a managed conversation, `durable_managed_messages: 1` selects the existing
`pending_prompts` queue through `BridgeClient.submit_managed_message`. The CLI
retains the selected managed/native IDs and an original supplied or generated
operation key. It performs one durable acceptance attempt, not immediate
native-bound turn submission. Queue acceptance never resumes a stopped target;
the existing ACP consumer checks native identity when it can deliver. An older
provider without the capability refuses before mutation, without fallback to
turn admission. The [managed input contract](managed-message-acceptance.md)
defines original receipt recovery and terminal outcomes. For a
registered conversation, the existing inbox API receives `exact_session: true`
and the identical raw `expected_session_id`; its transactional enqueue retains
the exact destination independently of receiver freshness. Aliases and
supersession remain independently checked. An accepted exact message remains with its
original native session during later rollover, rather than move to a successor.
Inbox admission does not prove SDK delivery or model-facing consumption.
An enrolled inbox's known pre-admission refusal returns the typed
`refused_unavailable` outcome with reason `retained_inbox_refused`, not a
missing JSON result or an unknown-admission claim. Other HTTP admission errors
that have no recognized refusal contract report unknown admission in
`--bridge` mode and retain the original binding; legacy error handling is unchanged.
This also applies to managed HTTP 404/409 errors: the client recognizes only
the durable owner's exact missing-target and key-conflict outcomes, not a
blanket status-only refusal.
For registered sends, only the inbox owner's `live session not found` message
proves the corresponding HTTP 404 refusal; other 404 responses remain unknown.
Unkeyed native-bound admission makes one POST without automatic retry, including
for the legacy explicit-native selector. A lost response must not start another
turn. In `--bridge` mode, a missing or mismatched native admission receipt is
unknown, not proof that admission was refused.

The new `live_exact_send: 1` capability advertises this exact-input option on the
existing inbox endpoint. The client checks the executing daemon before the POST,
pins that endpoint and does not retry the POST automatically. An older or rolled
back provider without this capability refuses before sending; it is not asked
to ignore an unknown safety field. Old callers retain the same inbox semantics
on the expanded provider. No new RPC, database or receiving-enrollment protocol
is introduced.

This exact send consumer accepts ordinary prompts, prompt files/stdin, JSON,
`--no-wait` and an optional original idempotency key. It refuses creation, resume,
force/queue, alternate delivery/kind, explicit delivery/reply waits, startup,
receipt and settlement modes before connecting. Explicit sender/reply-to fields
apply only to a registered inbox; managed targets refuse them. Existing commands
retain those specialized contracts. Managed sends return their queue ID, original key, native binding and current
delivery state immediately, including without `--no-wait`; acceptance is not a
completed turn or SDK delivery. Registered sends retain their existing message
receipt. Explicit legacy/specialized managed send modes keep their turn/stream
behavior rather than silently changing those independent contracts.

A lost or invalid admission response reports `outcome: unknown`, not permission
to retry. JSON retains the selected native/owner binding in `bridge` and the
original `idempotency_key` when supplied. Observe the original operation through
its existing receipt owner; do not resend to a new key or successor.
If selection succeeds but the client's submission preflight fails before any
acceptance POST, local no-write evidence instead produces `refused_unavailable`
with reason `managed_message_not_attempted`. This does not turn a post-attempt
failure into a retry permit; unconfirmed writes retain the original unknown
outcome and receipt identity.
`tests/test_bridge_send_cli.py` exercises the real parser, client and private
API owners, including refusal races, exact input retention, rollback and lost
responses. These contained checks do not certify installed adoption.

<a id="exact-explicit-host-managed-prompt-submission"></a>

### Exact explicit-host prompt submission

`send ID "prompt" --bridge --host HOST` selects only the named configured
host's inventory. It pins that row's host and native conversation, using its
current managed admission owner or exact registered inbox. A registered inbox
must name the same raw session ID as the selected conversation; retained-only
or mismatched owners refuse before admission. No selector falls back to a local row, legacy
profile, remote creation, resume or another host's merged owner ID.

`--require-agent-hosting` with `--host` also refuses before contacting either
peer. The remote prompt contract does not propagate that requirement to the
receiving client; an intermediary's hosting capability cannot substitute for
end-to-end enforcement. Existing local enforcement remains available.

Registered-inbox sends negotiate `remote_exact_live_prompt: 1` through the
released HTTP client. They preserve the raw session, sender and original key
through one POST and the existing exact carrier operation. `--sender` retains
the ordinary sender-label rule; no reply address is inferred. `--reply-to`
refuses because this provider does not carry a reply address.

Both JSON and text return after inbox admission, including default text mode.
JSON reports `outcome: accepted`, `accepted: true`, `delivered: null` and
`duplicate: null`, with the original host, session, sender, invocation key and
message ID. This receipt does not prove a first admission versus a duplicate,
receiver acceptance, consumption or completed work. Text states that
consumption and completion are unconfirmed. There is no result preflight,
reply wait, message replay, receiver enrollment or fallback. Prior HTTP or
carrier providers refuse before the inbox mutation; an uncertain attempted
admission returns exit 70 and retains the original host/session/sender/key in
JSON and text. Inspect the original message through its hosting owner, not a
fresh-key send. The existing specialized commands retain their own contracts.

Managed sends negotiate `remote_native_prompt: 1` for the one exact keyed
admission described above. When the caller omits `--idempotency-key`, this
invocation generates one key before admission and retains it in the receipt,
text output and unknown-admission result. It never replaces that key after
an error. A matching native refusal retains the existing typed outcome and
exit code, including busy (75), conflict (65), unavailable capability (69)
and invalid options (2). Unknown admission returns exit 70 and the original
host, owner, native ID and key. Neither outcome authorizes a fresh-key resend.

Text unknown-admission output also prints that complete original binding and
the invocation key, including a key generated by this CLI invocation.

JSON returns the native admission receipt with `bridge` and `outcome`;
`outcome: delivered` has the existing managed-send meaning of turn admission,
not completed work or model-facing consumption. Text with `--no-wait` prints
the bound admission and key, then returns. These modes need no result reader.

Managed default text mode attempts to read the admitted turn's bounded
completed result. It does not require the result reader to be available
before admission. After admission, each cursor-neutral snapshot pins the same
host, owner and native ID. Only a completed result with the receipt's exact
`turn_index` is printed. An older idle/result observation cannot complete
the wait, and a later turn or successor is never printed as this result.
The existing command timeout bounds the wait, while each snapshot retains
its own shorter deadline. Partial and truncated results are marked explicitly.
This mode requests a 6000-character shared snapshot budget. The current
allocator reserves half for the latest result, so the effective completed-text
ceiling is 3000 characters, below the producer's independent 4000-character
field ceiling. This mode is not full transcript delivery or token streaming.

Managed event history has no native content-origin contract. This new
explicit-host mode therefore does not open an unqualified event stream,
advance a delivery cursor, or honor feed expansion: `--expand` refuses
before connecting. Local managed sends retain their existing stream.
After a confirmed admission, result timeout, interruption, source failure
or identity change reports that admission remains accepted and observation
is incomplete. It does not become an admission refusal or trigger another
prompt. A settled legacy producer without the original native content-origin
record reports that result observation is unavailable, rather than waiting
for an origin that cannot be reconstructed. Inspect the original operation
instead of resending.

`tests/test_bridge_remote_send_cli.py` qualifies the actual parser and these
owner/wait boundaries. The CLI controls in
`tests/test_remote_native_prompt_http.py` reach the actual HTTP, carrier and
native admission API and preserve one turn after a lost response. Prior
providers retain explicit capability refusal without an effectful fallback.
The ordinary selector transition above does not retire existing operations or
imply installed rollout.

## Metadata only

The separately negotiated `worktree_metadata_hydration: 1` capability adds
`POST /api/v1/worktrees/{id}/metadata` and
`BridgeClient.hydrate_worktree(id, request_timeout=None)`.
It reads the exact workspace's authoritative native head and incarnation,
then imports dormant metadata through the existing native owner. An original
keyed journal instead uses its
[retained metadata-adoption owner](retained-acquisition-writer.md#metadata-loss-without-native-conversation-loss).
The original native conversation, keyed exclusions and explicit history gap
remain intact.
New imports require the exact record's `execution_leg_live` to be explicitly
false. Active, unknown or omitted custody evidence refuses. The exact record's
validated `bound_agent`, not its cached discovery value, supplies the launch
profile. A member repository's name may differ from the owning project label;
the existing exact-record owner and path qualification retain that boundary.

The response contains the real SessionInfo plus
`metadata_hydration: {version: 1, native_execution: false}`. A new control record
is stopped, with automatic recovery disabled. The operation never loads native
execution, drains a queue, sends a prompt or accepts a task. Repeated calls and
lost replies discover the committed control. Another frontend with stale
in-memory ownership refuses rather than duplicating that persisted record.

Changed or ambiguous heads/workspaces, pending handoffs, live transport custody,
incomplete Host inventory and launch holds retain explicit refusals. A listed
workspace without a usable head is not permission to create another conversation.
A `target_inventory_incomplete` refusal, from this route or CLI target
resolution, stays fail-closed but names what kept discovery incomplete:
`incomplete_sources` lists up to 32 sources, sorted by name, with their bounded
`completeness`, `availability`, `freshness` and `diagnostic` codes, and
`incomplete_sources_omitted` counts the rest. When no owner explains the
refusal, the entry names the `worktrees` inventory itself. The daemon log
records each failed source's diagnostic code, such as `source-stale`, and its
exception type, never the exception text.
Both Python operations qualify the actual receiver on each transport attempt.
Metadata POSTs are not automatically replayed after an unconfirmed response;
unsupported older receivers refuse before mutation. CLI target discovery,
normal read/send selection and Dispatch caller migration remain separate.
