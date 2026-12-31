# Known-session semantic observations

The running Bridge advertises `bridge-session-observations-v1` and
`bridge-session-observation-history-v1`, each version 1, in its existing
`/health` capabilities. These are separate from raw event streaming and delivery
cursors. A client must negotiate the specific operation before using its
dedicated route. Missing or older capability support is unsupported, not a
reason to try a history query on a raw SSE endpoint.

The owning payload CLI exposes:

```text
agent-bridge --project example observe-session SESSION \
  --worktree-id FULL_WORKTREE_ID --contract-version 1 --json [--follow] [--after POSITION] [--current-requests] [--tool-statistics]
agent-bridge --project example session-observation-history SESSION \
  --worktree-id FULL_WORKTREE_ID --contract-version 1 --json [--before POSITION] [--limit 64]
```

Invoke the selected Bridge command from its attributable command catalog; these
examples do not introduce another global command. Both commands are passive:
they use existing credentials and an already-running daemon, without service
startup, SDK connection, session resurrection or delivery acknowledgement.
JSON output is one compact semantic body per line. Source gaps/errors exit 3.

The attributed POSIX and PowerShell payload gates classify these reads before
first-use publication or installation. They use the existing no-self-provision
refusal boundary and read-only runtime-resolution mode without changing the
caller's no-self-provision environment binding. A missing runtime
fails without consulting publication or invoking an installer; an existing
runtime receives the original arguments unchanged.
Classification consumes leading `--json`, `--project VALUE`, `--project=VALUE`,
`-p VALUE` and attached `-pVALUE` forms without treating a project value as a
verb. It also retains the owning root parser's accepted long-option
abbreviations: `--p` through `--project` (with separate or `=VALUE` values),
and `--j` through `--json`. Regression cases first parse those arguments through
the production parser, then invoke the attributed gate with inert missing-runtime
spies. No parser-wide abbreviation policy is changed.
A redundant leading `agent-bridge` is conservatively fenced against
provisioning but is not stripped or made a new Python CLI alias. The observation
verbs are root commands; there is no Worktrees-style namespace alias.
Other commands retain their existing first-use policy.

## Admission and identities

Both routes use existing Bridge HTTP authentication. A caller label, position
or session handle is not authentication. Reads additionally require an exact
already-known session ID and its stored full worktree ID. ACP aliases, worktree
suffixes, agent names and latest-session resolution are not accepted.

For owned sessions, the optional project selector must exactly match the stored
target project, including absence. A represented source can qualify missing
project/worktree scope through the existing passive local owner cache when its
exact native session ID joins one unambiguous owner. Conflicting stored scope,
paths or native identities refuse; a project is not inferred from a repository
name or caller assertion. This read does not refresh the cache, repair registration
or qualify the canonical head. Existing unqualified represented selections retain
their stored binding, including a `null` project.
A missing registration/log is unavailable. Represented history remains
read-only, memory-only and partial; registration expiry/absence does not prove
session retirement or relationship release.

Canonical Worktrees head is explicitly unknown. A supplied
`--head-session-id` refuses with `head-unavailable`: neither a Bridge hosting
record nor a represented registration establishes that authority. Consumers
must retain their independently admitted worktree/head selection fence.

Source identity combines the actual hosting generation, exact session,
project/worktree binding, registry, transport and existing EventLog continuity.
The durable session identity is reported only when known. Empty logs have no
journal incarnation or usable position. First-event continuity comes from the
existing producer, not a random observer ID. Resync/rebuild or hosting replacement
invalidates old positions rather than reusing numbered events as new evidence.
Represented log merges/replacement require a fresh snapshot; this interface
does not silently retarget positions.

Remote ACP, SSH and provider sessions this Bridge holds, including those whose
agent runs under a Session Host on another machine, can expose the log this
Bridge already holds. Their transport is retained in source identity. This
does not establish remote execution/custody or full remote history. An arbitrary federated handle is
unavailable locally: this slice does not acquire a remote carrier, discover
owner membership or start an absent remote host.

## Read protocol

The authenticated GET routes are:

```text
/api/v1/session-observations/SESSION
/api/v1/session-observation-history/SESSION
```

Queries require `contract_version=1` and `worktree_id`; optional `project`,
`head_session_id` and `limit` apply to both. The observation route alone accepts
`follow=true|false` and `after`; history alone accepts `before`. Duplicate,
foreign and malformed parameters are rejected. Limits are 1–64 entries,
32 KiB encoded JSON per body and 35 KiB per SSE frame.

Both routes use semantic SSE framing. History is **exactly one finite
`history-page`, `gap` or `error` frame**, never an indefinite stream.
Without follow, observation likewise returns one frame. The CLI validates the
frame/body bounds before decoding and emits the body as JSONL.

The HTTP reader requests only the remaining frame budget plus one detection
byte from `readline`; it never consumes the raw response/SSE iterator.
The existing 15-second I/O silence timeout remains in force. Frame overflow,
transport timeout or caller interruption closes only that captured HTTP
response. Server-side cancellation releases that observer's waiter and
idle-watch registration, not another observer or the session actor.
EOF before a finite response, within a frame, or during follow without an explicit
`going-away` is a structured `source-unavailable` failure, not empty success.
Already-delivered follow observations remain usable; the final failure reports
lost continuity without replaying or controlling the underlying session.

- `snapshot` contains a bounded latest tail, atomic retained floor/head and
  source incarnation, and a replay position.
- `delta` contains the required base position and a contiguous bounded prefix
  after it. `has_more` permits draining additional live pages.
- `history-page` contains ascending identified entries older than `before`,
  with `next_before` when older retained entries remain.
- `gap` explicitly invalidates a replaced/out-of-range position or a native
  event gap. Reconcile with a new snapshot; paging never advances delivery state.
- `heartbeat` proves only this connection. `going-away` names hosting shutdown.
  `error` preserves an unavailable source instead of presenting empty history.

Positions are opaque and source-qualified. Entries preserve native event IDs,
exact native kinds, content hashes and a bounded semantic detail projection.
Duplicate identities with conflicting projected content are invalid.
`payload_omitted` is explicit: raw transcripts/tool input are not replicated.
The payload reference identifies the source record; existing raw interfaces
retain their own authentication, access and retention contracts.

Coverage is partial retained-event evidence, never lifetime or canonical mutation
coverage. Visibility can precede the EventLog's queued SQLite write; neither
snapshot nor live notification claims a durable barrier. Hosting generation
changes require reconciliation even when durable history is reloaded.

Request/resolution event occurrences retain exact correlation fields where
supplied. `current_requests` and `answerability` remain unknown: historical input
or permission evidence never grants an answering action or proves it is still
pending. Unknown native kinds remain `source-event`, without prose inference.
Reported lifecycle/tool/subagent events do not allocate, settle or release
canonical resources.

### Contribution and activity coverage

| Source | Available evidence | Current execution/concurrency |
| --- | --- | --- |
| Local owned ACP callbacks | Reported lifecycle and attributed tool occurrences when the actual raw-event/update producer supplies their fields | Unknown; callback attribution is not a complete current actor census |
| Bridge-held remote ACP/SSH/provider log | The same bounded semantic records, with its actual transport identity | Unknown; a Bridge-held log does not establish remote execution |
| Represented interactive session | Partial memory-only retained reports at its known registration/log | Unknown; missing records or registration loss do not prove no active work |
| Retained Worktrees session file | The separate [metadata provider](../../agent-worktrees/docs/session-observations.md) reports retained-file counts and lifecycle | Unknown; file order and a last start/completion do not establish runtime continuity |
| Arbitrary federated handle or absent producer | Unavailable through this local known-session boundary | Unknown, not zero |

The raw ACP lifecycle route requests optional native reports and may be absent,
rejected or suppressed during load replay. Its remembered attribution map is
not a running-agent registry. The EventLog's in-flight tool helper tracks
reported starts and terminal updates; it is not exposed as a complete
current-concurrency census by this contract. Neither a fresh reader nor a
source-range occurrence counter repairs missing producer attribution or
establishes continuous execution. Canonical resource claims remain separate
owner evidence.

The extensible bounded `details` object optionally retains reported `agent_name`
and `agent_display_name`, alongside existing tool titles. Unsupported types or
names longer than 512 characters are explicitly omitted. Task descriptions,
raw tool input and transcript content are not added. These optional labels do
not qualify current execution, hierarchy, concurrency or lifetime tool totals.
Older readers may ignore them; newer readers must retain a generic occurrence
label when a supported older provider or rollback lacks them. The original v1
frame, parser, capability and identity/continuity contracts are unchanged.

### Optional owner-qualified tool-start statistics

EventLog also maintains a fixed-size, content-free projection while appending,
hydrating, rebuilding or restoring its existing native records. Its internal
`snapshot_observation_with_statistics` reads the projection, native range and
bounded page under the same lock. `start_occurrences` counts reported
`tool_call_start` records, including distinct replay and nested occurrences;
it does not count unique calls, completions, current concurrency or lifetime
activity. Loading a page or subscribing does not recount those records.

The projection retains its actual floor/head, observed-record count and whether
that range is contiguous. A captured tail or gapped range is not full coverage.
Empty or unqualified logs and ancillary counter failure/exhaustion report
unavailable statistics, not zero; a qualified range without starts may report
zero only for that range. Rebuild resets the projection. Statistics can become
visible before SQLite persistence, like the underlying events, without blocking
source delivery on a projection failure.

The executing CLI declares `bridge-session-tool-statistics-v1`, version 1,
in its existing `version --contracts-json` response. The actual running daemon
advertises the same capability through `/health`. The opt-in
`observe-session --tool-statistics` verifies daemon support before sending
`tool_statistics=true`. Missing, malformed or unsupported support refuses that
optional invocation before opening the event route. Callers may independently
omit statistics while retaining supported `--current-requests` and ordinary
observations. The old forms remain supported with no scheduled retirement;
neither package versions nor staged payloads establish live support.

Absent or `tool_statistics=false` preserves the old response exactly. History
rejects the parameter, including false. Opted-in snapshots and deltas carry a
bounded `tool_statistics` object before the event-tail byte budget is allocated:
`version`, `availability`, fixed `reason`, `basis`, `coverage`, `durability`,
`start_occurrences`, `observed_records`, `floor`, `head` and `contiguous`.
`basis` is always `native-tool-start-record-occurrences`; `coverage` remains
`partial` and `durability` remains `unknown`. Observed counters and range IDs
are exact integers from 0 to 2^53-1, not booleans or rounded numbers.
Unknown statistics have null counters, range and contiguity with an explicit
empty/unqualified, source-mismatch or unavailable reason.

The enclosing source binds journal continuity and hosting/session identity.
Observed statistics match that frame's atomic retained floor/head, not its
delivered event position: a paged delta can report a native head newer than its
last entry. Captured tails and earlier gaps retain their actual range and
contiguity. Repeated reads do not count again. The same held reader delivers
qualification changes without appending events or advancing its cursor;
heartbeats contain no statistics. No history scan, additional actor, permanent
worker or persistence owner is added.

Manager's existing-reader consumption and bounded joined presentation validation
are source-qualified in #10718; the
[statistics implementation contract](../../../efforts/active/mux-companion-manual-cutover-diagnostics/sidecar-tool-statistics.md)
retains the separate installed/native and whole-parent gates.

## Optional current input and permissions

The executing CLI declares `bridge-session-current-requests-v1`, version 1,
through the existing passive `version --contracts-json` command. The running
daemon independently advertises it through `/health`. The opt-in
`observe-session --current-requests` negotiates the actual provider before
sending `current_requests=true` on the existing observation route. Missing,
malformed or unsupported capability support refuses the optional read; it never
guesses an empty set. Provider rollback retains the original no-flag read.
Neither package versions nor a newer payload prove selected CLI/daemon support.

Absent or `current_requests=false` preserves the original response exactly.
History rejects the option, including false. Its immutable records, hashes and
positions remain unchanged. The optional block is `current_request_state`:
version, producer `client_incarnation` and `revision`, `availability`,
`completeness`, fixed `reason`, `observed_at`, and bounded `requests` containing
only view-only `occurrence_id` and input/permission `kind`.

Only the exact current initialized local-stdio ACP callback producer, connection,
owned process and admitted session can qualify waiters. Stopped/stopping/failed,
missing/mismatched, host-mode, represented and remote sources remain unknown.
Unknown has no positive requests; an unavailable client may have null incarnation
and revision. A qualified complete empty set establishes no supported local
waiter at that observation, not actor progress or permission to answer it.
Partial coverage proves only the listed occurrences; overwritten/reset permission
slots remain partial until their omitted actual Futures complete.

The block is at most 8 KiB, with at most 32 occurrences from at most 64 candidate
slots. It is added before selecting the event tail, preserving 32 KiB bodies and
35 KiB frames. No question, schema, offered option, response or answering selector
crosses this projection. Automatically resolved/forwarded permissions are not
local manual waiters. View-only occurrence IDs are never answering selectors.

Current-state changes use the same held reader and EventLog wake channel, without
appending history or advancing event positions. Empty logs may carry a qualified
current snapshot without inventing journal continuity. Clock-only changes and
heartbeats do not create state updates. Connection/session qualification loss
invalidates the projection; exact producer subscriptions and log waiters are
released on cancellation/replacement. The existing bounded lifecycle backstop
remains, without another permanent worker or per-panel poller.

Manager's conditional consumer and rendered attention validation remain separate
work in the [implementation contract](../../../efforts/active/mux-companion-manual-cutover-diagnostics/sidecar-current-requests.md).

## Compaction diagnostics

Actual translated compaction starts carry `bridge-compaction-evidence-v1`
records, including optional direct total usage, attempt, model, execution,
trigger and target-window fields. Active pre-window capacity remains unknown.
Target capacity, adjacent usage and absent switch metadata do not qualify it.
No viewer threshold, answer action, head mutation or runtime policy is applied.

## Lifetime and validation

A held owned-session observer participates in existing subscriber accounting,
so it can postpone idle reaping while connected. Exit/cancellation releases
only that subscriber and its EventLog waiter; it does not stop the actor.
Represented observers do not acquire an owned-session idle-watch registration.
Shutdown and registration/log replacement are checked with bounded source waits;
there is no fleet poller or additional host.

Focused source selectors are `tests/test_session_observations.py` and
`tests/test_session_observation_transport.py`. They cover retained SQLite reload,
actual SDK translation, identity/page/gap boundaries, strict parser/authentication,
old peers, bounded frames and observer cancellation. Source support is not
installed/native qualification. Owner membership, federated semantic forwarding,
canonical head qualification and definitive pre-compaction measurement remain
separate work.
