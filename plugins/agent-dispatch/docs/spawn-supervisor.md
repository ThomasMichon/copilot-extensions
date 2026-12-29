# agent-dispatch — Embody Spawn Supervisor (design)

Commands in this design that launch the persistent supervisor, scheduler, or
remote worker are explicit management boundaries and intentionally use the
global compatibility wrappers. Interactive task operations should instead use
the exact `argv[0]` from the agent-dispatch session command catalog.

Status: **in progress** — the spawn-reservation primitive, the supervisor loop
(spawn-at-most-once), the liveness-gated lease heartbeat, **confirmed-gone
auto-recovery** (local CLI worktree bodies, local headless bodies, and headless
fleet bodies), **nudge-before-recover**, push-accelerated fixed-interval
reconciliation, and **fleet dispatch (a health-gated remote embody pool, Model
C)** are built. Label-scoped
**disposable local-worker conclusion** is also built (the configuration field
retains its legacy `disposable_cli_labels` name): a registration may opt
selected CLI or local headless ACP worker classes into safe terminal session
conclusion and managed-worktree GC priming without deleting the worktree
directly. The
backlog-catch-up policy, authenticated container transport, per-host fleet
concurrency caps, and load-aware pool selection land in follow-up slices.
Public trackers: [#44](https://github.com/ThomasMichon/copilot-extensions/issues/44)
(supervisor) · [#49](https://github.com/ThomasMichon/copilot-extensions/issues/49)
(fleet dispatch).

This note is the design of record for turning a **queued execution task** into **exactly
one host-side embody autopilot session**, durably and idempotently. It realizes
the [agent-fabric](../../../visions/agent-fabric/README.md) vision's
**delegation layer** — specifically `delegate-and-hand-off` (work is delegated to
a spun-off agent with a shared record) and `recover-not-lose` (an interrupted
spawn is reconciled, never silently double-run or lost).

## Ownership records versus execution requests

Task creation accepts `execution_mode`, independent of category, labels and
lifecycle status:

| Mode | Allocation behavior |
|------|---------------------|
| `coordination` | Ownership bookkeeping; manual claim/start/progress/closeout remain available, but no worker, workspace, session, placement, reservation or slot can be allocated |
| `delegated` | Explicit execution request; existing producer, routing, pool, review and capacity gates still apply |
| `legacy` (omitted default) | Preserve established callers and stored records; not a claim that historical intent was audited |

Use `create "Work lane" --execution-mode coordination --claim --dedup-key
"topic:example"` when an existing agent is taking responsibility, rather than
requesting another worker. A coordination task remains non-allocating through
yield, release, requeue, owner loss and store reopen. Another existing agent can
manually claim it; neither a pool label nor becoming queued promotes it to
execution. Existing-owner continuation is not generic worker allocation.

The mode is immutable. Explicit-mode creates cannot deduplicate onto a record
with different intent; unchanged legacy callers can still receive an existing
record, whose actual mode remains authoritative. No existing records are
blanket-classified from their labels, categories or status. Authorize a separate
execution request when that is genuinely wanted.

`GET /health` advertises `task_execution_intent: 1`. The client checks that
running-provider capability before sending a non-legacy mode; unsupported peers
refuse before creation, never retry without the guarantee. Omitted/default mode
retains the old wire shape. An old CLI rejects the new flag instead of silently
ignoring it. On database rollback, retained row-scoped SQLite triggers prevent
older reservation and handoff-fallback writers from allocating coordination
records or rewriting their intent. Older supervisors may report a refusal until
upgraded; do not remove the fences or reinterpret that refusal as an execution
request. Satellite intake also excludes coordination records before selecting
work or charging active capacity. Upgrade an enabled satellite intake before
using this mode for its machine-targeted work; a pre-contract satellite that
launches directly without either store admission path is outside the supported
mixed-version/rollback boundary.

An upgraded intake also refuses direct launch when an older coordinator omits
`execution_mode` from a task projection, reporting
`execution_intent_unavailable`. Missing intent is not evidence that a retained
coordination record is legacy execution. Explicit `legacy` projections from a
capable coordinator remain eligible, preserving old stored tasks after upgrade.

## Coordinator, supervisor daemon and worker lanes

Managed local startup checks the selected **execution harness**, not the task's
repository lane. A known actual local checkout is checked directly through the
fresh shared library, without requiring a Worktrees runtime. Read-only Worktrees
resolution is needed only for Worktrees-owned worktree/project metadata; remote
Worktrees receivers use `agent-policy check --path <checkout> --operation
dispatch --json`. Admission precedes creation, resume or seed effects.
Source-only `create_worktree` allocation remains independent.
The shared [repository-policy library](../../../libs/repository-policy/README.md)
owns policy precedence and denial semantics.
Direct library admission uses the marketplace identity from Dispatch's existing
validated installation receipt. An explicit invalid context refuses before any
workspace lookup; it is never treated as an absent marketplace. Same-cell peer
checks and guest checks retain the receiving Worktrees installation's validated
marketplace rather than taking identity from task metadata.

Restricted provider startup additionally requires `dispatch-check-hosting
<name> --expected-container-id <id>` before task claiming, binding preparation
and credential projection. Unsupported admission receivers refuse visibly;
there is no permissive fallback. Remote/provider receivers remain responsible
for a fresh check on their actual guest checkout immediately before launch.
Existing live-session custody and receipt reconciliation are not launch grants.

These are roles within `agent-dispatch`, not three independent task authorities:

| Role | Current responsibility |
|------|------------------------|
| Coordinator (`serve`) | Queue database, API, atomic claims, reservations, durable events and verification |
| Supervisor daemon (`supervise serve`) | Reconcile registrations and own emitter, schedule and supervised-lane child processes |
| Worker-lane supervisor (`supervise`) | Reserve eligible tasks, prepare their workspaces and invoke the selected worker backend |

Evaluator registrations are consulted by the coordinator on verification
triggers; they do not launch an evaluator child in the supervisor daemon.
Bridge owns session hosting and native resume, while Worktrees owns workspace
allocation. The lane orchestrates those capabilities rather than replacing them.

The explicit control-owned `POST /pool-placements` operation now commits
priority-ordered complete configured-pool selection, instance capacity,
reservation binding and `QUEUED -> CLAIMED` together. The selected assignment
is inspectable through `TaskQueue.task_pool_assignment`; no workspace or native
identity is fabricated at claim time. `STARTED` requires an affirmative current
worker request matching the retained workspace, execution machine, native
identity and task generation. Recording a spawn or delivering a prompt leaves
the task `CLAIMED`. See [pool placement](pool-placement.md) for the supported
API and compatibility boundary. A configured worker lane can select this path
when pool allocation is enabled. That opt-in is not automatic migration of
legacy lanes or a guarantee about a particular installation.

The installer manages the coordinator and supervisor daemon as separate local
services. Coordinator cutover deliberately leaves the supervisor running;
clients reconnect through endpoint discovery/routing to the retained task store.
The supervisor has its own singleton and upgrade lifecycle. It is not an
ordinary child whose lifetime is tied to the current coordinator process.

The [logical-machine vision](../../../visions/plugins/agent-dispatch/README.md#logical-machines-and-local-execution-authority)
extends that ownership model to self-contained container environments. Existing
remote-pool and central-authority options are not proof of a container-local
coordinator or coordinator-to-coordinator federation. Container composition,
authenticated supervisor execution enrollment and running adoption must be
qualified separately; this description does not install or activate them.

### Allocation progress, pool selection and diagnostics

The supervisor daemon derives desired registrations from the coordinator and
registrar declarations, then applies operator overrides. A discovered declaration
is not necessarily enabled, and a running lane process is not proof of an
available execution destination. Producers enqueue work; they do not allocate
its agent. Each worker-lane `Supervisor.poll_once()` reconciles existing
reservations, recovery and redelivery before considering new eligible tasks.
A blocked reconciliation or backend call can delay later allocations in that
lane while its process remains alive.

Lane selection applies repository scope, labels, task selectors, holds and
concurrency. There is no single universal discovery of all execution pools.
For the explicit remote fleet backend, `FleetSpawner` probes its configured
ordered host list for reachability and the required command, caches that result
briefly, and selects the first available candidate. This is not a load-aware
capacity guarantee. No-capacity deferral happens before reservation; reserved
attempts are recorded before nontransactional workspace/session creation.

The [local acquisition guide](session-acquisition.md) distinguishes ordinary
Bridge create/store/send from prepared-workspace acquisition and CLI/fleet
embodiment. In particular, the ordinary Bridge call can include worktree
resolution and preparation before a native session is ready. Launch preparation
is not necessarily just an executable start: the selected Worktrees launcher,
repository setup hooks and plugin preparation can perform additional work.
Bridge's local ACP arguments disable Copilot self-update with
`--no-auto-update`; this does not disable separate runtime reconciliation or
missing-plugin installation. The
[reconciler](../../agent-worktrees/src/agent_worktrees/reconcile.py)
and [Bridge local launch owner](../../agent-bridge/src/agent_bridge/transport.py)
define those separate behaviors.

Repository resources share one 25-second registry-resolution deadline across
distinct repository roots in an operation; each child lookup receives only the
remaining time. The ordinary startup agent-to-project lookup allows 18 seconds
for the Bridge CLI, including module loading. Explicit caller limits and the
full-registry fallback retain their own budgets. These lookup limits are
separate from an emitter's configured command timeout, which starts after
resource resolution, and from workspace creation or worker acceptance limits.

Task events, spawn reservations and Bridge creation/acquisition journals retain
different parts of the sequence. They are not a complete diagnostic transcript
of every scheduling decision, child process or failed allocation. Default
worker-lane [application diagnostics](diagnostic-logs.md#spawn-causal-records)
record cycle/stage entry before reconciliation, selection, reservation,
preparation, backend and bookkeeping calls, followed by returned/error records
with elapsed time. Existing task/generation/reservation identities correlate
ordinary Bridge caller outcomes; missing completion remains unknown. These
records do not capture Bridge-internal startup or native child streams. Ordinary
Bridge subprocess tracing is implemented by
[`launch_debug`](../src/agent_dispatch/launch_debug.py): it is opt-in through
`AGENT_DISPATCH_BRIDGE_CLI_TRACE` or the installation's `launch-debug.json`
(`bridge_cli_trace`). It records started/finished JSONL files under
`logs/bridge-cli`, with elapsed time, exit/timeout classification and bounded
diagnostics. It intentionally omits input content and scrubs sensitive values;
an unavailable trace sink warns but does not abort launch. Consequently, absence
of a trace does not prove no call occurred. Source support for these records
does not establish their availability in a particular deployed runtime.

## Assignment lifecycle: current versus target

The [worker-lane cycle](../src/agent_dispatch/supervisor_cycle.py) supports two
startup orders:

| Boundary | Legacy reservation-first path | Configured-pool path |
|---|---|---|
| Before launch | Reserve a queued task; the worker claims it later. | Select an eligible pool instance with capacity. Commit the task's `claimed` state, reservation and assignment together. The worker and native ID can still be unknown. |
| After launch | A worker holds the claim and calls `start`. | The worker checks the assignment and calls `start` with its workspace identity, native ID and current generation. |
| Recovery | Admission checks due time, earlier attempts and unresolved effects. | Startup attempts and decision nudges belong to the selected assignment. Exhaustion can requeue the task with a cooldown without freeing its earlier reservation. |

On the configured path an eligible cold worker waiting to resume gets a
freed slot before fresh work in the same pool. See [pool wake order](../../../docs/agent-lifecycle/pool-wake-order.md)
for the corresponding task and reservation values.

Fresh queued reservations refuse with `TaskError` (HTTP 409) before the stored
`not_before`, admit exactly at that deadline, and never change the scheduled
timestamp. Existing active/exclusive reservations still return `reserved=false`
as custody evidence without admitting another spawn. Suspended re-embodiment
retains its existing owned-workspace path; it is not new queued admission.

[Pool publication](pool-publication.md) supplies the catalog used by placement;
[pool claim and start](pool-claim-start.md) describes the caller opt-in,
budgets, worker acceptance and recovery. The [assignment/startup amendment](../../../efforts/active/agent-dispatch-monitor-and-confirmed-state/assignment-startup-amendment.md)
is the design and validation plan, not evidence that an installation has
enabled the complete flow.

## Retained startup and process capacity

Task completion does not prove that an admitted startup has finished. A terminal
task's `reserving` reservation remains a visible recovery blocker: neither an old
timestamp nor a momentary absence observation permits its retirement. A delayed
launch could still finish after that observation.

Successful launch callers publish `startup_complete=true` with their exact
session handle and captured `startup_revision` only after startup returns.
Recovery can promote a live body to
`spawned` without asserting this fact. Pending resume or redelivery clears it
before invoking the backend; changing the recorded handle also invalidates it.
Beginning a pending startup advances the revision atomically, so a delayed
completion from an earlier caller cannot close that newer operation.
Another resume or redelivery requires the predecessor's proven completion;
recovery promotion alone never authorizes a second caller. Cooling preserves
that completion and holds a coordinator-backed revision/handle-bound operation
guard across physical stop and `cold` publication. The full
[startup/cooling fencing contract](spawn-startup-fencing.md) covers ambiguous
stops, stranded deferral and legacy cutover requirements; a fresh snapshot is
not stop/resume serialization.
An incomplete startup is neither physically cooled nor made dormant. Historical
unproven `cold` rows retain capacity and cannot resume or pass terminal cleanup
until the original startup has been reconciled.
Historical rows and older clients default to unproven completion, not a backfill.
This field closes startup accounting, not task execution or effect authority.
If completion publication is lost, a delivered receipt and later task completion
still do not close startup. Capacity remains occupied until the original launch
completion is authoritatively reconciled for its captured revision; a body-gone
observation alone cannot supply that fact.

A completed or abandoned task's confirmed startup consumes no process slot only
after its exact recorded body is positively gone. Before terminal cleanup or
discounting capacity, the coordinator atomically checks the captured completed
revision and closes further startup admission in that reservation. A concurrent
newer startup refuses this fence; a successful fence refuses subsequent startup
and identity replacement. Live, unknown, failed or missing-identity observations
still occupy capacity. This control fence does not release the reservation,
exclusive key, task hold, workspace history or retained cleanup obligations.
Those keep their existing lifecycle owners; a separate eligible
task may use the freed process slot without inheriting the held resource.
An unresolved startup is logged and requires explicit reconciliation, not
automatic replacement or a second allocation. Unsupported receiver capabilities
remain unproven. Rollout must qualify the launcher cohort; source support is not
permission to operate older launchers that bypass startup admission.

## Ordinary ACP startup invocation

The ordinary Bridge backend freezes a versioned startup invocation with ready
agent facts in the existing generation/reservation-fenced coordinator transaction.
It reads that intent back before first send. The identity uses task/admission
generation plus ORIGINAL allocation lineage, creation key and revision, never the
current retry attempt or a prompt digest. Worker labels and the complete prompt,
including assignment and native-owner suffix, remain exact across deferral.
One-shot ordinary spawn and the supervisor use the same lane-aware,
original-lineage seed builder. Requested agent/charter selection is immutable
coordinator intent; changing it conflicts before receipt lookup or send.
Selection is not an ignored extra Bridge wire field.

Coordinator errors reading the seed reservation use the existing deferred
outcome in both callers, preserving the original diagnostic without allocating
or sending. Missing metadata and prompt-rendering errors are not converted.

Native metadata and prompt use the Bridge UTF-8 file/stdin codec. New storage
fields are explicit in the created/resumed-agent API request: older receivers
that reject or ignore them cannot pass required intent read-back. Unknown
historical intent never becomes a newly minted retry key. A positively
sessionless allocation is still governed by the existing keyed creation checks;
this does not reconstruct missing historical creation arguments or change their
facts hash.

After an uncertain send, the same stored invocation can read the original
Bridge admission receipt before attempting fresh work. Matching RUNNING/settled
receipts do not send another prompt. The fresh ordinary path retains QUEUED,
unowned, hold, reservation, native, workspace and retirement fences. A separate
receipt-only read of a historical g0 admission remains valid after an actual g1
claim without changing task state or granting fresh permission. Missing original
intent or receipt does not authorize a readiness write for a claimed task.
Receipt lookup itself performs no allocation/readiness refresh, owner command,
resume or fresh send. A receipt transport timeout or OS error defers with its
original diagnostic; it is never treated as a missing receipt or permission to
send. A later attempt reads the same historical invocation and native identity.
Both created and resumed storage compare persisted
immutable intent transactionally; only compatible mutable resumed SessionInfo
can refresh without replacing or erasing it. Missing original
intent in a legacy acquisition is an explicit reconciliation boundary, not
permission to migrate or send automatically.

Bridge protocol 45 is required before existing keyed create and by keyed send.
No unkeyed fallback or replacement backend is selected on unsupported peers.
An admitted turn is not proof the model executed it or completed/verified its
task. This source contract requires both producer and receiver support; rollout
is separately authorized.

## The problem

`agent-dispatch create --spawn` (and any watcher that "sees a queued task and
runs `embody`") has a fatal gap for an **autonomous PR-authoring** trigger:

- The queue's claim/dedup is **transactional** (a single-writer SQLite
  `BEGIN IMMEDIATE`).
- The **embody spawn is a separate, non-transactional step** (`agent-worktrees
  embody` in a subprocess).

Between *observing* a spawn-eligible task and *actually spawning* it there is an
open window. A crash, a re-poll, or any later re-surface of the same queued task
in that window **double-spawns** (two autonomous sessions competing on one task,
opening rival PRs) or **loses** the spawn. Concretely, `create --spawn` on a
colliding `dedup_key` returned the existing task but still invoked spawn a second
time.

"Usually once" is unacceptable precisely because the side effect is autonomous.

## The primitive: an atomic spawn reservation

A **spawn reservation** is an atomic record, distinct from the execution claim,
that guarantees **exactly one embody spawn per (task, attempt)**. A task may
also carry an `exclusive_key`, which extends the same guarantee across task ids
that represent successive episodes for one logical resource.

- **Distinct from the claim.** The execution *claim* is taken later, by the
  embodied worker, under its own worktree identity (`claim`/`start`/`complete`).
  The *reservation* is taken first, by the **spawner** (a `create --spawn` CLI,
  or — later — the supervisor loop), **before** launching embody.
- **Keyed** `dispatch-task:<task_id>:<attempt>`.
- **Lifecycle:** `reserving → spawned → settled`, with `cold` for a suspended
  reusable headless body, `releasing` while a failed/yielded/terminal attempt
  concludes its exact created allocation, `failed` for a bounded retry that
  mints a fresh attempt, and `rearmed` when an operator atomically retires
  failed history after repairing the transport.

  | state       | meaning                                                        |
  |-------------|----------------------------------------------------------------|
  | `reserving` | this spawner owns the (task, attempt) spawn; embody not yet confirmed launched. A restart reconciles a pre-recorded worktree to `spawned`, `failed`, or held-unknown. |
  | `spawned`   | embody launched; the session/worktree handle is recorded.      |
  | `cold`      | the headless process is stopped while its resumable session, worktree, and task ownership remain bound. |
  | `releasing` | release is requested and exact body teardown or absence is not yet proven; replacement remains fenced. |
  | `settled`   | the reserved attempt reached a terminal outcome or its body was released without a failed attempt. Optional `conclusion_state` / structured `conclusion_detail` keep worktree cleanup retryable and visible without retaining the active/exclusive-key fence. |
  | `failed`    | spawn failed or was lost and exact body absence is proven; a fresh attempt may now be reserved. Cleanup may remain `pending` or `held` as explicit conclusion metadata. |
  | `rearmed`   | a failed attempt was retired by an audited operator rearm; preserved for history but excluded from the dead-letter count. |

Operator rearm applies only to concluded failed history. If any failed
reservation still has `conclusion_state=pending`, the entire rearm transaction
is rejected: pending session/worktree cleanup remains durable and continues to
fence that worktree until a claimed cleanup result reaches `complete` or
`held`.
Pool-bound recovery additionally requires qualified retirement of every
accountable original attempt before rearm or fresh-conversation authorization
can write retirement markers; see [pool placement](pool-placement.md).

- **Exactly-one invariant.** `reserve_spawn(task_id)` is a single
  `BEGIN IMMEDIATE` transaction: if any reservation for the task is **active**
  (`reserving`/`spawned`/`cold`/`releasing`), it returns
  `(existing, reserved=False)` — the caller must **not** spawn. For an
  `exclusive_key`, the active lookup and a partial unique index use that key
  across all task ids, so two episodes cannot reserve the same resource. A new
  exclusive reservation carries the most recent recorded worktree and bridge
  session as reuse candidates. Otherwise the task must still be `queued` and
  unowned; a different task state is refused. It then mints attempt
  `max(prior)+1` (or `1`), `reserving`, and returns `(new, reserved=True)`. A
  prior `failed`/`settled`/`rearmed` reservation therefore never blocks a
  legitimate retry, but no two callers ever spawn the same attempt or exclusive
  resource.

**Dropping a carried session: `release_requested`.** The carried-session reuse
above is a *candidate*, not an unconditional carry-forward — a confirmed-gone
body must never keep getting resumed forever. `reserve_spawn` only drops a
carried `session_handle` once it finds the reservation that recorded it marked
`release_requested = 1` **and** in a terminal state (`settled`/`failed`/
`rearmed`). `fail_spawn`/`settle_spawn` take an explicit `release_requested`
flag the caller sets **only** once it has independently confirmed the body is
gone (never for an ordinary business-logic failure, where the body might still
be alive and worth resuming); `rearm_spawn` always sets it, since an operator
rearm explicitly starts the task over. Before this flag existed (fixed in
copilot-extensions#4990, filed as #4978), every genuine confirmed-gone
recovery path left it unset, so a dead body's session kept getting carried
forward into every later reservation — for this task *and* any other task
sharing the `exclusive_key` — perpetually failing a resume against a
confirmed-gone body instead of ever reaching a fresh spawn. See
`troubleshooting-agent-dispatch`'s "stuck on the same dead session" entry.

For ordinary same-worktree recovery, a receipt proving the retired native
conversation is binding even when the handle write never completed. A terminal
release without any native identity evidence remains unknown and refuses
automatic resume or creation. Ordinary inheritance across different tasks
retains the exact original allocation reservation, not merely a directory or
handle; an unproven legacy handleless origin refuses instead of searching
unrelated lane history.

Retired reservations keep session and allocation cleanup as separate
`conclusion_state`/`conclusion_detail` metadata. Positive body absence first
retires the active reservation atomically; only then may the supervisor run the
idempotent session end or worktree conclusion. A worktree cleanup retry takes an
expiring tokenized claim before touching the recorded worktree. If any newer
reservation has already inherited that worktree, the old cleanup becomes a
visible held obligation and does not run, even after that successor settles. If
the retry claims first, a concurrently reserved successor does not inherit that
worktree. A supervisor crash leaves the claim pending; after its bounded lease
expires another supervisor may safely reclaim it. Thus failed session-record
retirement remains retryable without reasserting ownership of the body or its
exclusive key.

Before ending a released local body, the supervisor checkpoints any known
durable Copilot session ID. If that write fails, teardown waits rather than
discarding the bridge's only identity mapping. Restarted cleanup uses the
checkpoint even when the bridge record has disappeared, and wrapping cleanup
in a retirement envelope preserves that identity. Legacy `session` fields are
accepted as identities only when they are nonblank strings; structured session
results are never coerced into IDs. Missing identity still preserves a recorded
lifecycle head as a visible cleanup hold, rather than guessing or deleting it.

### Where it lives

The reservation table lives in the **coordinator's SQLite DB** — the coordinator
is already the queue's single writer, so reservations inherit the same
atomic-under-concurrency guarantee with no new locking. HTTP surface:

```
POST /spawn-reservations               {task_id, reserved_by} -> {reserved, reservation}
POST /spawn-reservations/{key}/worktree {worktree, ownership, creating_host, driver}
POST /spawn-reservations/{key}/spawned  {session_handle, worktree, startup_complete?, startup_revision?}
POST /spawn-reservations/{key}/startup-fence {startup_revision}
POST /spawn-reservations/{key}/release  {detail, disposition}
POST /spawn-reservations/{key}/retire   {exact_absence, detail, conclusion_state?, conclusion_detail?}
POST /spawn-reservations/{key}/fail     {detail}
POST /spawn-reservations/{key}/defer    {detail}
POST /spawn-reservations/{key}/cold     {release_exclusive?, startup_revision?}
POST /spawn-reservations/{key}/settle   {detail, conclusion_state?, conclusion_detail?}
POST /spawn-reservations/{key}/conclusion {conclusion_state, conclusion_detail, claim_token?}
POST /spawn-reservations/{key}/conclusion/claim
POST /spawn-reservations/{key}/conclusion/validate {claim_token}
POST /spawn-reservations/{key}/conclusion/rearm-claim-held {expected_detail}
POST /spawn-reservations/tasks/{task_id}/rearm {permitted, reason, min_failures}
GET  /spawn-reservations                ?task_id&state&limit
GET  /spawn-reservations/{key}
```

`fail`, `settle`, and `defer` cannot move a `releasing` reservation. Only
`retire` exits that state, and it requires an explicit exact-absence proof from
the liveness/teardown owner. Public manual commands therefore cannot bypass an
unresolved body or orphan pending cleanup.

`DispatchClient` exposes each as a method. Events (`spawn.reserved`,
`spawn.spawned`, `spawn.failed`, `spawn.settled`, `spawn.rearmed`) are published
on the SSE bus.

Conclusion calls include `claimant_machine` only when explicitly supplied.
An unbound legacy claim remains a bodyless POST; a host-bound supervisor sends
its resolved identity through claim, validation, and outcome publication.

### Retired routing-assignment provenance (deprecated)

The routing-assignment contract (`routing-assignment-provenance/v1`) is
retired. It was deprecated on 2026-12-08. Its sunset date is 2027-03-08.
Until then, the coordinator keeps these routes as compatibility no-ops for
older installed clients:

```text
POST /spawn-reservations/{key}/routing-assignment -> {created: false, assignment: null, retired: true, deprecation}
POST /routing-assignments/{id}/transition         -> {changed: false, assignment: null, retired: true, deprecation}
POST /routing-assignments/{id}/billing-ref        -> {created: false, assignment_id, retired: true, deprecation}
GET  /routing-assignments?task_id=<id>&limit=<n>  -> []
GET  /routing-assignments/{id}/events             -> []
GET  /routing-assignments/{id}                    -> {assignment_id, retired: true, deprecation}
```

- Each response is a 200 with `Deprecation` (RFC 9745) and `Sunset`
  (RFC 8594) headers. The `deprecation` object names the contract, the dates
  and the migration.
- The routes still validate the earlier request bodies. Unknown or missing
  fields return 422.
- The routes store nothing and publish no `routing.*` events. List and event
  reads return empty lists. A single-assignment read returns only the retired
  marker. No response claims that a record exists.
- `DispatchClient` no longer has the routing-assignment methods. A current
  client never calls these routes, so it also works with an earlier
  coordinator.
- Fresh databases do not get the routing tables. An upgraded database keeps
  its existing tables and rows unchanged. A rolled-back coordinator creates
  any missing tables and reads its earlier rows again.

**Consumer migration:** stop calling these routes. There is no replacement.
Remove the compatibility routes (`coordinator_routing_retired.py`) only after
the sunset date and after the supported rollback window closes. That removal is
a breaking contract change and needs its own changefile.

### How `create --spawn` uses it (the bug fix)

`create --spawn` now **reserves before spawning**:

1. `reserve_spawn(task_id)`. If `reserved=False`, print a skip note and return
   (an active spawn already exists — the double-spawn is prevented).
2. Resolve a targeted/carried worktree or create one, then record that id plus
   `created|targeted|reused` ownership while the reservation is still
   `reserving`. A newly created worktree is stamped before launch with its
   task, reservation, attempt, driver, supervisor, and creating-machine
   provenance. It is deliberately top-level: the dispatch reservation owns its
   cleanup, so an interactive caller's worktree does not acquire a competing
   outbound-resource claim. A positively missing carried id may be replaced; an
   indeterminate lookup fails closed.
3. Run the spawn (`embody` or `bridge` backend) in that recorded checkout. The
   bridge backend first resumes a valid carried ACP session and creates a
   replacement only after the prior session is confirmed gone.
4. On success, `record_spawn(key, session_handle, worktree)`. A non-zero exit
   or missing mechanism moves a reservation-created allocation to `releasing`;
   `create --spawn` immediately attempts the same exact-ID managed teardown as
   the supervisor. A later run cannot retry until the ground layer safely
   removes the worktree or explicitly holds it for attention. `make_embody_spawn`
   treats a zero exit with no recognizable session id (`embody.parse_handle`
   found nothing usable) as a **failure**, not a success: a `SPAWNED`
   reservation with `session_handle=None` would otherwise be indistinguishable
   from one that never reached spawning anything at all, letting
   `release_requested_bodies`' absent-worktree shortcut (see below) wrongly
   treat a genuinely-launched but unidentifiable body as confirmed absent.
   The supervisor's own single spawn call site enforces the same rule
   generically for **every** `spawn_fn`, not only the built-in factories: a
   sessionless `ok=True` is downgraded to a failure before ever reaching
   `record_spawn`, so a custom caller-supplied `spawn_fn` can't reintroduce
   the ambiguity either.

Fail-safe: if the reservation call itself errors, `create --spawn` **does not
spawn** (better to leave the task queued than risk a second autonomous worker).

## The supervisor loop (built)

The reservation primitive makes a safe host-side supervisor possible. The loop
(`supervisor.py`, CLI `agent-dispatch supervise`) is built around one hard
invariant:

> **A task is spawned only when a *fresh* spawn reservation is acquired for it.**

Because `reserve_spawn` returns `reserved=False` whenever an *active*
(`reserving`/`spawned`/`cold`/`releasing`) reservation already exists, a task that is already being
spawned — or is still held by a slow-but-alive embody — is skipped. **Elapsed
time is not treated as death**, so a slow-but-alive embody is never
double-spawned. Each cycle:

1. **reconcile** — settle reservations whose task reached a **concluded**
   state (`submitted`/`completed`/`abandoned`). An exclusive reservation is not released merely
   because its task became terminal: live/unknown bodies remain bound, and only
   a confirmed-gone body or an explicit end/conclusion permits release. A
   completed idle **local** headless session may remain carried for the next task
   episode; a fleet body is ended because no remote carry/resume path exists.
   A provenance-bearing reservation-created worktree moves to `releasing`
   before settlement and remains fenced while exact-ID managed teardown is
   transiently pending. Legacy CLI worktrees explicitly opted in with
   `--disposable-cli-label` retain their existing post-settlement conclusion
   path: the dispatcher durably checkpoints the ACP session identity and marks
   conclusion pending, ends the idle or stopped local body, then asks
   agent-worktrees to conclude and remove the exact recorded session/worktree.
   A running worker or operational failure remains pending for a later
   reconcile; a preservation decision is held visibly.
2. **recover interrupted reservations** — a `reserving` row with a pre-recorded
   worktree is promoted when that worker is confirmed live. A confirmed-gone
   reservation-created worktree enters `releasing`; targeted/reused legacy
   rows may fail directly. Unknown liveness remains reserved. An unbound
   reservation is never guessed away.
3. **fulfill yield/release requests** — yielding marks the active reservation
   for release but does not settle it transactionally. The supervisor ends a
   confirmed-live headless body (or observes it gone), concludes only a
   provenance-verified reservation-created worktree, and persists pending or
   held cleanup across restarts. Targeted, reused, foreign-host, origin-unknown,
   dirty, committed, live, and obligated worktrees are preserved.
4. **poll** — for each eligible queued task (in the lane, due, matching the
   optional **label opt-in**), up to `--max-concurrent` in-flight: `reserve_spawn`
   → if reserved, pre-create and record its worktree → spawn embody →
   `record_spawn` (or fenced release on error). A task that accumulates
   `--max-attempts` **failed**
   spawn attempts is treated as **spawn-dead-lettered** by the supervisor — held
   out of auto-retry, with its failed history queryable via `reservations list
   --state failed` for a human — so a persistently-unspawnable task can't drive a
   retry storm. This does **not** mutate the task's queue status to
   `dead_letter`; it is a reservation-history guard.

CLI:

```
agent-dispatch supervise [--repo R | --all-repos] [--label L ...] \
    [--max-concurrent N] [--max-attempts N] [--no-heartbeat] \
    [--no-reactive] [--reactive-interval S] \
    [--embody-backend headless|cli] [--cli-label L ...] \
    [--headless-label L ...] [--disposable-cli-label L ...] \
    [--idle-nudge-exempt-label L ...] \
    [--headless-agent AGENT] [--interval S] [--once]
agent-dispatch reservations list [--task ID] [--state S]
agent-dispatch reservations fail|settle <key> [--detail ...]
agent-dispatch reservations rearm <task> --permit --reason "transport repaired" \
    [--min-failures 3]
```

By default each long-lived lane supervisor owns one authenticated local Agent
Bridge event client. It sends the complete set of active fleet reservation
host/session identities over one aggregate SSE connection; Agent Bridge then
multiplexes their logical subscriptions over its per-host persistent carriers.
Durable turn, session-state, and handoff boundaries coalesce into one ordinary
reconciliation wake. Cursors are acknowledged only after that pass completes.
Reservation settlement or rebinding replaces the aggregate subscription set.

Stream exit, heartbeat/progress failure, cursor invalidation, and local Bridge
cutover mark acceleration degraded and wake one immediate full pass. Reconnect
uses bounded backoff and rediscovers the active local Bridge endpoint. The
outage guard resets only after heartbeat or event progress, so an immediately
failing reconnect cannot turn backoff into short reconciliation polling. After
a cursor invalidation or replay gap, the completed full pass acknowledges the
identified authoritative head and continuity before reconnecting.
The ordinary `--interval` remains the sole correctness floor and continues unchanged
when Bridge or a remote carrier is missing or version-skewed. `--no-reactive`
disables push acceleration. `--reactive-interval` remains accepted only for
configuration compatibility and never enables polling.

Remote fleet Bridge commands use the same local Bridge owner and per-host
carrier as event subscriptions. Create, exact status/activity, end,
session-or-worktree resolution, and queued steering/redrive delivery therefore
do not create additional SSH processes while the command capability is present.
Dispatch retains its former bounded raw SSH commands only when the optional
local Bridge daemon or required command protocol is absent. Once that local
capability is accepted, a timeout, remote rejection, or carrier failure degrades
the operation without falling through to direct SSH beside the event stream.

The rearm is one coordinator write transaction. It succeeds only while the
task is still queued and unowned, no `reserving`/`spawned` reservation exists,
and at least three (or the explicitly higher threshold) failed attempts remain.
It changes those rows to `rearmed`, appends the operator reason to their audit
detail and the task event trail, then makes exactly one fresh reservation
attempt eligible. If a racing claim or reservation acquires the SQLite write lock
first, the rearm fails without mutation; if the rearm linearizes first, the
later claim or reservation observes the rearmed state normally.

Dead-letter visibility is set-oriented: a supervisor logs one bounded,
actionable summary when its blocked task set changes, rather than repeating one
warning per task on every cycle.

**Where that log (and every other `agent-dispatch.*` log call) actually goes.**
The coordinator, supervisor daemon and its separately launched worker lanes
configure the existing application handler at their own entrypoints.
`configure_file_logging` (`logging_setup.py`) writes the retained JSONL namespace
`<install_dir>/logs/diagnostics/{coordinator,supervisor}.jsonl`; old text files
remain discoverable and untouched. Resolve actual locations with
`agent-dispatch logs` rather than assuming the legacy default root
(`install_paths.install_dir()` owns it). Read the application records first when
diagnosing a stalled lane instead of guessing from `list`/`show`/`doctor`
output alone — see `troubleshooting-agent-dispatch`.

## Registered supervision (built) — register-and-return

The bare `supervise` above **is the foreground loop** — it holds the terminal
open. That is the transitional shape. The north star (see the vision Concept
*the supervisor*, Feature *registered-supervision*, Behavior
*supervise-registers-and-returns*) is that a caller **registers** a unit with the
host's **singleton** supervisor and gets back a durable **registration handle**,
and the call *returns*; exactly one supervisor process per machine-and-environment
runs every registration, each in its own subprocess.

The registration surface is built as the first increment of that architecture:

```
agent-dispatch supervise register [--kind KIND] [--id ID] [--spec JSON|@FILE] \
    [--machine M] [--env E] [--ensure] \
    # supervised-lane convenience flags (when --spec is omitted):
    [--repo R | --all-repos] [--label L ...] [--max-concurrent N] \
    [--max-attempts N] [--label-max-attempts LABEL=N ...] \
    [--headless-label L ...] [--disposable-cli-label L ...] \
    [--idle-nudge-exempt-label L ...] [--steering-disallowed-label L ...] \
    [--headless-agent AGENT] [--evaluator SPEC] \
    [--interval S]
agent-dispatch supervise status <id>
agent-dispatch supervise list [--kind KIND] [--machine M] [--env E] [--active]
agent-dispatch supervise remove <id>
agent-dispatch supervise serve [--machine M] [--env E] [--interval S] [--once]
agent-dispatch supervise daemon-status [--machine M] [--env E]
```

- **`register`** writes a durable **registration** row (kind ∈
  `supervised-lane | placed-supervised-lane | schedule | emitter | evaluator`,
  plus a `spec` — the config
  the unit's runtime consumes — scoped to a `machine`+`env`) and **emits the
  handle**; it does *not* start the loop. The id is the caller's `--id` or a value
  **derived deterministically** from `(kind, machine, env, spec)`, so
  re-registering the same unit **upserts** (idempotent by handle) rather than
  duplicating it, preserving `created_at` and the paused/active status.
  `--ensure` additionally makes sure the host's singleton daemon is running
  (starts it detached if not) so the just-registered unit is picked up.
- **`status <id>`** returns one registration; **`list`** enumerates them
  (filterable by kind / machine / env, `--active` to hide paused ones);
  **`remove <id>`** drops one.
- **`serve`** runs the **singleton supervisor daemon** in the foreground (see
  below); **`daemon-status`** reports whether a daemon holds this scope and the
  registrations it would run.
- Registrations live in the coordinator's single-writer SQLite (`registrations`
  table) beside tasks and schedules, reached over the same secured mesh.

### The singleton daemon (built) — one master, per-unit subprocesses

`supervise serve` is the **singleton supervisor daemon**: exactly **one master
process per machine-and-environment** reads the registration registry and runs
each **active** registration in its **own subprocess**, reconciling the running
set against the registry on every tick.

- **Single-instance.** At startup the daemon takes a **crash-safe OS lock** on a
  lock file keyed by the `supervisor:<machine>:<env>` scope. The kernel releases
  the lock automatically if the daemon dies, so a **restart reacquires cleanly**
  (no permanent lock), while a *live* second daemon for the same scope is refused
  and **stands down** (exit 3) rather than spawning a rival loop — the *one
  supervisor per machine-and-environment* guarantee. A double launch (e.g. two
  `--ensure` registers racing) is self-correcting: the loser stands down.
- **Reconcile each tick.** Start a newly-registered unit; **restart** one whose
  spec or attributed runtime revision changed; **wind down** one that was removed
  or paused (`terminate` its subprocess); **revive** one whose subprocess crashed,
  gated by a restart backoff and bounded by `max_restarts` (a crash-looping unit
  is left stopped and surfaced, never retried forever).
- **Migrate direct registrations into declarations without double-running.** When
  a repo declaration and a store-backed direct registration have the same
  effective `kind`+`spec`, the declaration is the one live child and the direct
  row stays dormant. Removing the declaration restores the direct row, making
  migration reversible. If the two entries share a logical id but their specs
  differ, both remain live and the daemon emits an explicit conflict diagnostic;
  it never silently chooses one of two distinct intents.
- **Isolation.** Each unit is its own child, so one busy or failing unit never
  blocks its siblings or the master.
- **Kinds.** Every registration kind is a runtime the daemon drives in its own
  subprocess: **supervised-lane** → the `agent-dispatch supervise` embody loop;
  **evaluator** → that loop with `--evaluator` (subsumes the foreground
  `supervise --evaluator` flag), the evaluator spec materialized to a file;
  **schedule** → the timer producer (`schedule serve`) over a one-entry spec (a
  *self-run emitter*, dedup-keyed `sched:<id>:<epoch>` by the producer);
  **emitter** → either a periodic command emitter (`emitter serve`) with a
  declared `command` argv, `interval_seconds`, and pin-not-failover job lease,
  or the reactive producer (`webhook`) over a config on the spec's `host`/`port`.
  Each registration's inline spec is
  **materialized** to a per-registration file under the run dir so its subprocess
  can read it. A kind the daemon can't build a command for is logged and skipped,
  never fatal.
- **Attributed plugin companions.** Active plugin discovery may contribute the
  non-direct `plugin-companion` kind. Its optional provider decides whether the
  unit is active and may add arguments/environment; provider uncertainty retains
  a previous answer only under the exact same declaration authority. The daemon
  validates plugin-root containment, strips inherited dispatch authority,
  launches through a pre-execution containment gate, and records PID plus process
  creation identity before plugin code runs. Windows uses a kill-on-close Job;
  POSIX uses a process group and can recover a matching receipt after supervisor
  restart. Confirmed unhealthy probes restart the unit; indeterminate probes do
  not.
- **Managed companion runtime declarations.** A plugin companion may carry a
  versioned `managed_runtime` data contract containing bounded logical runtime
  identities, plugin-relative Python project inputs, validation imports, and
  interpreter environment bindings. The contract is attributed and
  restart-significant, but this increment is non-operative: the daemon does not
  create a runtime, invoke a package manager, or alter launch behavior from this
  metadata.

> **Increment status.** The **registration store + verbs**, the **singleton
> daemon** (reconcile, per-unit subprocesses, crash-safe OS-lock single-instance,
> crash-revive, wind-down), the **four direct kinds** (supervised-lane, evaluator,
> schedule, emitter), and attributed-plugin-only **plugin companions** are built.
> The daemon runs each active unit as its own contained subprocess,
> subsuming the foreground `supervise --evaluator` flag into an evaluator
> registration. The bare `supervise` foreground loop remains available.

Registrar declarations can name any daemon kind with a generic `kind` + `spec`
shape. A periodic emitter declaration is therefore source-controlled beside its
producer and discovered like a pool:

```yaml
name: repository-sweep
kind: emitter
spec:
  id: repository-sweep
  command: [repository-sweep, tick]
  interval_seconds: 3600
  timeout_seconds: 900
filters:
  permit:
    machine: [host-a]
```

The machine filter selects which singleton may run the unit; the emitter's
`emitter:<id>` job lease is a second, cross-host single-producer guard.
`supervise daemon-status` inspects the discovered unit and `supervise override
disable|enable declared:<owner>:<name>` provides immediate pause/resume parity
without racing a declaration sync.

### Plugin-owned registrar drop-ins

Registrar discovery has three inputs:

- operator-managed pointers in `~/.agent-dispatch/registrar/pointers.json`; and
- declarations under a pointed repo's `.agent-dispatch/registrar/`; and
- attributed plugin candidates in `~/.agent-dispatch/registrar.d/*.json`.

The plugin contribution directory follows the agent-bridge `providers.d` and
agent-codespaces `config.d` conventions. A contributing plugin ships
declarations in its own footprint and its
`sessionStart` hook atomically writes an idempotent candidate manifest:

```json
{
  "schema_version": 1,
  "plugin": "example-producer@example-marketplace",
  "plugin_root": "/absolute/path/to/example-producer",
  "registrar": "references/agent-dispatch/registrar"
}
```

`registrar` is relative to `plugin_root`; path canonicalization must prove it
does not escape that root. The filename is only a stable collision-free key.
The manifest's canonical `name@marketplace` identity is the authorization key.

Unlike the operator-managed pointer registry, `registrar.d` is an **untrusted
candidate index**, not proof that a contribution should run. On every reconcile,
the singleton computes a machine-wide eligible plugin set:

1. truthy `enabledPlugins` in user-global Copilot settings
   (`~/.copilot/settings.json`, with the local override applied); plus
2. truthy `enabledPlugins` from every adopted project in
   `~/.agent-worktrees/projects.yaml`, joined to the current-platform checkout
   in `~/.agent-worktrees/repos.yaml` and read through the normal native-first
   repo-settings resolver.

One registered project enabling a plugin is sufficient; the contribution is
then available machine-wide and its declaration filters own repo/machine/env
scope. Missing agent-worktrees registries simply contribute no repo-enabled
plugins, leaving the user-global lane usable.

A candidate is active only when all of these hold:

- its exact `name@marketplace` source is in that effective enabled set;
- every registered-project checkout used as enablement evidence proves it is the
  registered repo: canonical Git top-level plus normalized remote identity match
  the joined `projects.yaml`/`repos.yaml` record;
- `plugin_root` is the **one unambiguous, currently resolvable** on-disk root for
  that source (an installed marketplace payload or the enabled repo's resolved
  local plugin), after canonicalization;
- the root's own plugin manifest names the requested plugin, and the marketplace
  resolution/installed layout proves the requested marketplace rather than only
  finding an arbitrary directory that happens to contain a plugin manifest;
- the relative registrar directory remains inside that root; and
- the manifest and declaration documents validate.

All enabling scopes for one canonical source must converge on the same real
plugin root. If two registered projects reuse a marketplace name for different
local plugin roots, or global and repo resolution disagree, that source is
**ambiguous and contributes nothing** until the conflict is removed. The
source-derived drop-in filename may be overwritten idempotently by several hooks,
but reconciliation never makes session timing or last-writer order choose the
active root.

Therefore a disabled plugin, an uninstalled payload, a deleted registered repo,
an existing path reused by the wrong repo, an obsolete or identity-mismatched
plugin root, an ambiguous source, a malformed manifest, or a path-escape attempt
contributes nothing even if its old `registrar.d` file remains. There is no TTL
and no uninstall cleanup requirement: the live eligibility/root check makes
stale entries inert.

Registrar activation and cache invalidation read the same Worktrees registry.
An explicit `AGENT_WORKTREES_HOME` selects that registry directly. Otherwise,
a separate `AGENT_HOME` follows its own footprint selector, and the default
profile follows the selected installation rather than watching legacy files
after a migration.

Both installers use the selected Worktrees runtime for machine identity. If
the current directory supplies no project context, they try project names
from the same runtime's `projects.yaml`. An explicit projects file or registry
directory takes precedence; a scoped application uses its sibling registry.
Worktrees app receivers still require the OS profile to opt in to the `new`
footprint (`HOME` on POSIX, `USERPROFILE` on Windows). A scoped Dispatch path
or registry override does not grant that opt-in.
For legacy Worktrees, `AGENT_HOME` selects the project state, not the
executable installed under the OS profile. An explicit legacy registry does
not reactivate a runtime retired by migration. If Worktrees follows the
migration to another receiver, Dispatch declines the mismatched lookup.
If the runtime cannot be bound to the selected registry or returns no machine
identity, the installers retain their hostname fallback rather than trying
another Worktrees footprint.

Plugin candidates are isolated from trusted discovery. The existing fail-loud
duplicate-name rule remains within the trusted `pointers.json` tier. Trusted
declarations win over plugin candidates with the same profile name. If two
manifests claim the same plugin source, both manifests are quarantined until the
stale sibling is removed. If two distinct plugin sources claim one profile name,
that **name alone** is quarantined from both sources; their other non-conflicting
declarations still reconcile. A malformed or conflicting plugin candidate
therefore cannot abort aggregation, preserve a last-known desired set, or
prevent an unrelated authorization removal from winding a unit down.
Diagnostics report every skipped candidate/name.

The trusted `pointers.json` surface remains for explicit operator/service
adoption. Plugin hooks never edit that aggregate JSON file; each owns only its
drop-in, so independent plugin starts cannot race or erase one another.
Enablement and root changes are desired-set changes: live reconcile starts,
updates, or winds down the affected units without restarting the singleton.

The runtime keeps independent last-known sets for the two tiers. A transient or
invalid trusted `pointers.json` read retains only the prior trusted declarations;
plugin candidates continue to reconcile, so a confirmed plugin disablement or
deletion still winds down its units. Within `registrar.d`, an unreadable registry
retains the prior candidate set and an unreadable declaration document retains
only that document's prior value. Confirmed malformed, missing, disabled, or
identity-mismatched entries withdraw immediately and never activate from cached
payload presence.

Operational warnings are fingerprint-deduplicated and capped at ten details per
refresh, followed by a suppressed-count summary. Run:

```
agent-dispatch registrar doctor
agent-dispatch registrar doctor --json
```

Doctor is exhaustive and renders trusted `pointers.json` health separately from
untrusted `registrar.d` findings while consuming the same classifier as the
runtime. Cleanup is intentionally report-only: agent-dispatch does not own a
receipt ledger that could prove a candidate file is safe to delete.

### Operator overrides (built) — the kill-switch

The running set is the declared/registered set **reconciled with operator
overrides**, and an override **wins**. `supervise override` is a fast, local,
reversible **enable/disable** veto on one supervised unit (addressed by its
registration id — the same id `daemon-status` / `list` show):

```
agent-dispatch supervise override disable <id> [--reason "..."]
agent-dispatch supervise override enable  <id>
agent-dispatch supervise override list
```

- **Precedence.** The daemon subtracts overridden-off ids from its desired set
  **after** it merges the declared + store-backed sets, so an override outranks
  both a unit's declaration and the discovery layer. A disabled unit is **wound
  down** on the next reconcile (the stop-not-desired path) and **stays down** —
  a later repo re-sync that re-declares it does **not** quietly revive it.
- **Out of band + local.** The override lives in a machine-local JSON store
  (`~/.agent-dispatch/overrides.json`, honoring `AGENT_DISPATCH_OVERRIDES`), *not*
  a repo commit + sync cycle — so a misbehaving unit is stopped **right now**
  without editing, or racing a repo-sync against, its declaration.
- **Reversible + legible.** `enable` clears the override and the unit returns to
  whatever its declaration/registration says; `override list` and `daemon-status`
  surface the overridden-off set (and each unit's reason) beside what is declared.
- **Fail-safe.** A missing or unreadable override store means "no overrides in
  effect" — a bad read never winds a unit down. This is the emergency stop that
  *discover-and-live-reconcile* needs to be safe.

### Embody body: headless by default, CLI opt-out

The supervisor embodies each spawned task as a **headless agent-bridge ACP**
session **by default** (`--embody-backend headless`) — the right body for a
dispatched/supervised task, which is a self-contained, autonomous unit that needs
no human attach. Headless also sidesteps the **CLI-start-prompt** path entirely (a
seeded CLI/mux session can *race the input-prompt caret and never deliver its
seed*, deadlocking at 0%). `--headless-agent AGENT` names the **venue** the
spawn targets (default `task-worker`): a real, addressable agent-bridge
machine/repo identity that controls access and resources. `--charter CHARTER`
names an *optional* `.github/agents/<charter>.agent.md` **behavior overlay** —
rendered as Copilot's own `--agent <charter>` flag — layered on top of the venue
without changing what venue is spawned. Venue and charter are independent axes:
the venue is what gets addressed/spawned, the charter (when set) is only what
shapes the spawned agent's behavior. `--charter` is supported for a fully
headless lane only today — `agent-worktrees embody` has no charter-binding flag
yet, so pairing `--charter` with `--embody-backend cli`/`script` (or any
`--cli-label`/`--script-label`) is refused up front.

`task-worker` is a historical fallback address, not a built-in pool or a worker
required by ownership claims. Installations must select a real registered venue
for their deliberate execution jobs; do not register a catch-all body merely to
silence the warning. Reconcile an obsolete lane with its producer, existing work
and owner/drain conditions before disabling it. A general-purpose execution pool
remains positive opt-in and must not consume every coordination record.

> **Preflight (fail-loud, best-effort).** At loop startup a headless lane checks
> that its `--headless-agent` is actually registered with agent-bridge on the host
> where the body will spawn — the local registry, or each `--pool` host over SSH
> for a fleet lane — and prints a one-line **WARNING** for any host where the agent
> is provably absent (the classic trap being the bogus `task-worker` default naming
> a charter nobody registered), or where it resolves only to a `managed: true`
> entry that cannot be borrowed as a charter profile. The check never blocks the
> lane and stays silent when the registry can't be read (bridge absent,
> unreachable, timeout) — it only warns on a confirmed miss / managed guard. It
> is skipped for `--once` so hot one-shot/cron polls stay cheap.

When a task *does* want an attachable **mux-wrapped CLI autopilot**
(`agent-worktrees embody`) — standalone/durable work a human may take over — opt
out:

- `--embody-backend cli` makes the **whole lane** CLI-embodied; then
  `--headless-label LABEL` (repeatable) forces specific labels back to headless (a
  mixed lane).
- `--cli-label LABEL` (repeatable) forces specific labels to CLI while the lane
  stays headless-by-default (the common opt-out).

The routing is **per label within one supervisor**, so a single service can
embody self-contained sweeps headless (the default), opt a "kick a session"
interactive label out to CLI, or opt a deterministic maintenance label out to a
plain script subprocess. The headless body reuses the **same autopilot seed**
as the CLI backend (claim-under-identity, contract-net evaluation, deferred
completion), so a headless-embodied task is *driven* identically; only its body
differs. The script body is deliberately non-agentic: a plain subprocess that
claims, starts, heartbeats, reports progress, requests steering, and explicitly
completes/abandons through the ordinary lifecycle client surface. A headless or
script body is not a worktree, so the worktree-keyed lease heartbeat does not
apply to it; reconciliation still settles its reservation on the task's
terminal state. `--embody-backend`/`--cli-label`/`--headless-label`/
`--script-label` apply to **local** (non-pool) spawn. In fleet (`--pool`) mode
the body choice is **fleet-wide** instead: fleet bodies are headless by default
too (only `--embody-backend cli` makes them CLI on the pool host; the legacy
`--headless` flag remains an explicit force), and the per-label flags are
ignored.

**Script payload contract.** A script-embodied task carries a JSON
`payload_inline` describing what to launch:

- `{"path":"C:\\absolute\\worker.py","args":["..."],"env":{"K":"V"}}`
  runs the file with agent-dispatch's own runtime Python.
- `{"argv":["some-exe","arg1","arg2"],"cwd":"C:\\absolute\\dir","env":{"K":"V"}}`
  runs the exact argv directly.

`agent_dispatch.script_worker.ScriptTaskRuntime` is the small helper contract
for those bodies. It reads the supervisor-injected task/coordinator context from
environment variables, wraps claim/start/heartbeat/progress/complete/abandon,
and treats a claimed worker's return without an explicit terminal call as a
protocol violation: an orderly exit auto-abandons in the helper, and a
confirmed-gone claimed process is abandoned by supervisor recovery.
An unclaimed worker instead waits through a structured
[worker-admission inhibition](action-controls.md#worker-admission) and retries
in the same process after clear. Cancellation does not abandon its queued task.
Recovery retains a gone unclaimed body's reservation while inhibited; after
clear, normal failed-spawn retry retains its task and logical creation identity.

The local supervisor and every worker use the ordinary `agent-dispatch` client
discovery path. The supervisor resolves a fresh client for every coordinator
operation, and a spawned worker's prompt carries only the task id plus a
**routing intent** -- discovery for the default local coordinator, or the
`--shared` moniker -- never a raw coordinator URL. A zero-downtime coordinator
cutover may change its dynamic loopback port while a long-running supervisor
still has an old keep-alive connection; neither that connection nor a worker
seed may pin newly-issued work to the retired address. A raw `--url` target
cannot be handed to a locally-spawned worker (it would bake a raw,
possibly-dynamic endpoint into the body); route by the default local
coordinator, `--shared`, or fleet mode (`--pool`/`--origin`, which routes by
machine alias).

### Disposable local-worker conclusion (built) — provenance-first priming

Every locally created dispatch worktree carries immutable task, reservation,
attempt, driver, supervisor, and creating-machine provenance. That proof
authorizes automatic conclusion for both CLI and local headless ACP bodies; no
label opt-in or branch-name inference is needed. Pre-existing targeted/reused
worktrees and legacy records without exact ownership are never treated as
dispatch-owned.

The older `--disposable-cli-label LABEL` path remains for explicitly declared
disposable worker classes whose worktrees predate allocation provenance. Its
name is historical: CLI/ACP tracking metadata is not ownership authority. A
registrar may supply the equivalent `body.disposable_cli_labels`.
For a local Bridge body, Dispatch checkpoints the native session identity and
asks Bridge to end the exact idle/stopped worker before ground conclusion.
Bridge's `end --if-idle` is terminal shutdown, not a resumable host detach; busy
turns, queued prompts and active background work retain their existing checks.

### Idle-confirm nudge exemption

A `STARTED` headless body that goes idle with no new activity is only
ambiguous when nothing else is watching it. A recipe/emitter-driven task type
already has its own resume mechanism -- an in-process evaluator, or an
external one driven entirely through this CLI -- and going idle there is that
task's correct resting state, not an unfinished turn; nudging it anyway can
push the worker toward a resolution its own charter never sanctioned.

`--idle-nudge-exempt-label LABEL` (repeatable; a registrar may supply the
equivalent `body.idle_nudge_exempt_labels`) exempts a task carrying that label
from the generic idle-confirm nudge entirely. The default (no exemptions)
preserves today's behavior for genuinely self-tracked work with no evaluator
watching it -- the case the nudge exists for.

### Steering-card permission gate

`agent-dispatch card set --request-input` suspends a task in
`awaiting_steer` until a human answers it -- a capability every task type
gets by default, whether or not a human is actually watching. Confirmed
live (the downstream tracker): Intelligence Dampener's reviewer reached
for this on its own initiative, blocking its normal automatic resume path
for over 2 hours because nothing was going to answer a card it should
never have posted in the first place.

`--steering-disallowed-label LABEL` (repeatable, `supervise register` only;
a registrar may supply the equivalent `body.steering_disallowed_labels`)
forbids a task carrying that label from posting a `request_input` card at
all -- enforced **coordinator-side** in `TaskQueue.set_card`, since the
call goes straight from the embodied worker to the coordinator and the
supervisor process never intermediates it (unlike the idle-confirm nudge
above). The **default is permissive**: an undeclared label may still post
a card, matching this facility's own policy of allowing steering by
default and naming only the task types with no human on the other end of
an answer (an evaluator-owned auto-reviewer, a batch log writer, an
Adjudication Board sweep/verdict worker). A card with no `request_input`
(a plain status note) is never gated.

On terminal task settlement the supervisor uses only the spawn reservation's
recorded `session_handle` and `worktree`. It never infers an allocation by
branch name or age. When the initial session handle is the known
`wt-<worktree>` mux placeholder, the supervisor upgrades it from the task's
durably captured `owner_session_id` (or a matching live-session observation)
before settlement; an already-exact handle is never replaced by a successor.
For a provenance-bearing allocation, the reservation stays active in
`releasing` while cleanup is transiently pending, preventing a retry from
allocating another worktree. The supervisor invokes:

```bash
agent-worktrees conclude-disposable \
    --worktree <exact-id> \
    --session <exact-session-id> \
    --policy dispatch-attempt \
    --reservation <exact-reservation-key> \
    --owner agent-dispatch \
    --remove \
    --json
```

The legacy label-scoped worker path instead invokes the existing wire form:

```bash
agent-worktrees conclude-disposable \
    --worktree <exact-id> \
    --session <exact-session-id> \
    --policy disposable-cli \
    --owner agent-dispatch \
    --remove \
    --json
```

The ground layer preserves any live mux/bound session, follow-up or resource
obligation, open pull request, branch drift, arbitrary dirty path, or local
commit. It also preserves a different or unresolved asserted lifecycle head
rather than making a clean checkout GC-eligible around a resumable session.
The historical `disposable-cli` policy no longer refuses ACP metadata or
converts it to CLI. Older Worktrees receivers can still return
`not-cli-worktree`; Dispatch records that as held cleanup, not success, and
never changes interfaces or retries another policy to bypass it.
Dirty generated overlays are preserved under the same rule as other dirty work;
a clean branch with zero commits ahead of the configured upstream may remain
behind without being rewritten. A safe result concludes the exact recorded
session, marks the checkout as a managed final worker, and immediately asks the
managed sweep to remove only that exact id with zero idle grace. The sweep
remains the deletion authority:
it freshly re-checks liveness, lifecycle state, Git state, and record invariants
under the same lifecycle fence used by CLI embodiment. Final Git removal is
non-forced, runs after the short record recheck lock is released, and retains
the tracking record whenever Git refuses removal.

A safe preservation decision (`dirty-work`, `local-commits`,
`session-mismatch`, and related reasons) is a structured held outcome, not an
error. `live-session` / `live-mux` and operational failures remain durably pending and
retry with exponential backoff. On the first live-session result, the supervisor
sends one bounded conclusion prompt to the exact same local ACP session and
worktree; it never creates a replacement merely to clean the first. Each cycle processes a bounded batch; after
twelve failed conclusion attempts (a teardown window of roughly 40 minutes at
the bounded cadence) the reservation becomes visibly held instead of hot-looping
forever. A removed or held outcome is idempotent and does not run again.

### Lease heartbeat (built) — the live-worker safety net

Each cycle the supervisor also **holds the lease of every confirmed-alive
embodied worker** (`hold_live_leases`, gated on `--no-heartbeat`). For each
`spawned` reservation whose task is leased (`claimed`/`started`), it probes the
embody session's liveness (`tracking.resolve_live_session` → the agent-bridge
live-session registry, cross-machine over SSH for a remote owner) and, **only on
a confirmed-alive result**, sends a lease heartbeat on the task's behalf. This
keeps a live-but-quiet worker (one not emitting progress between phases) from
being misclassified as recoverable — closing the "don't trust the LLM to emit
progress to prove it is alive" gap.

The safety hinge: heartbeats fire **only** on a positive liveness result. A
`None` probe collapses *dead* and *bridge-unreachable* together, so it is treated
as neither alive (no heartbeat) nor proof-of-death (no recovery). A genuinely
dead worker is recovered only once a later probe returns a positive `gone`
verdict; a transient bridge miss can't mask a live worker, whose own activity
still updates its task.

### Recovery and nudging (built) — confirmed death only

The supervisor now has the positive-death signal the earlier design deferred to:
`recover_gone` probes each spawned body with a tri-state verdict and acts only on
`gone`.

- **local CLI/worktree body** — probe the owner worktree's captured
  `owner_session_id` through the agent-bridge live-session registry (local or over
  SSH for a remote owner). A different/absent session is `gone`.
- **local headless body** — parse the local `agent-bridge` session id from the
  reservation handle and probe that session on this host.
- **headless fleet body** — parse `fleet-body:<host>:<session-id>` and ask the
  local Bridge for exact remote status over its shared carrier. A direct SSH
  status probe is compatibility-only.

For a confirmed-gone body, the supervisor yields the task on the dead owner's
behalf when it is still leased (preserving `goal` and `progress_log`), marks the
reservation failed, and the next cycle can reserve a fresh attempt. This legacy
replacement rule does not apply to `ordinary-bridge` or `restricted-bridge`
reservations: process absence does not retire their native conversation. Ordinary
started owners are suspended with their owner, native identity and reservation
intact; unfinished claims remain held for reconciliation, including a claim
before spawn publication or while the original reservation is releasing.
An ordinary started owner whose current same-native wake is still pending or
delivering stays started instead: that wake is how the Bridge resumes the
stopped native, and suspending would fence it stale. A `gone` verdict is also
ignored when the task's current wake changed while the probe ran, because the
verdict predates that delivery; the next pass probes again.
Restricted owners retain
their existing immutable binding. Stranded-cold cleanup likewise does not release
either driver's conversation to make a replacement. `live` bodies
are heartbeated; `unknown` bodies are left untouched. A confirmed-alive but quiet
worktree body can also be nudged once per stall window (`nudge_stalled`) instead
of being recovered. The remaining unsupported recovery path is **CLI/mux fleet**
auto-recovery: without a headless bridge session handle, a synthetic-owner fleet
body is still not auto-joined to the origin's live-session registry; use
headless fleet for recoverable remote sweeps.

**Queued ordinary continuation.** When a previously attached ordinary native
owner's task is queued and unowned, `redrive_unclaimed_spawns` can address that
same conversation from its retained `spawned` reservation. Queued `cold`
reservations remain held: redrive does not bypass cold-resume capacity admission. The existing
reservation read exposes version-2 `ordinary_redrive` facts and an `ordinary_redrive_error`
when unavailable. Missing support on an older coordinator is a hold, not a CLI
fallback; unsupported fact versions likewise hold before transport. Older readers
ignore the additive fields without changing their existing reservation semantics.
The snapshot checks the latest real task attachment, native/history,
worktree, allocation, host and reservation custody. A hold, release, retirement,
cooling, conflicting reservation, active waiter or unresolved owner/waiter wake
prevents the send; failed or superseded attempted wakes are not absence proof.
Qualified execution scopes remain held until supervisor send enrollment is
implemented, even if the owner-wake list is empty.

Before transport, the existing `record_spawn` operation atomically rechecks the
snapshot and records a pending startup revision together with the frozen
continuation invocation in reservation metadata. Terminal cleanup and capacity
release remain blocked while that startup is incomplete. An UNKNOWN return
retains the revision; a restarted supervisor can retry only that operation,
after fresh queued-task/native/custody admission. An unrelated pending startup
cannot use this path. Successful transport closes only the matching revision
and invocation, preserving any concurrent release state and intent. Generic
startup completion cannot close a retained continuation's pending revision.
Its historical marker does not own a later normal cold-resume startup revision;
that caller can complete normally without discarding the frozen redrive bytes.

The supervisor uses standard Bridge `send` with the captured native target,
one reservation-bound `:redrive` idempotency key and an explicit operation-bound
caller. The caller and frozen continuation prompt stay identical across retries,
supervisor launch contexts, restarts and later task-claim generations;
this is not a replay of the accepted startup invocation. No `--queue`, force,
replacement session or supervisor-side task claim is used. The original worker
must claim normally and start with its captured `--owner-session-id`; later
claims require matching original-native attachment history. A successful send
does not itself establish that the worker reclaimed or completed the task.

Version 2 negotiates the pending-startup request through the existing reservation
read before sending the additive `ordinary_redrive` field to `record_spawn`.
Version-1, missing and unknown declarations hold before publication or transport;
older callers keep their existing `record_spawn` syntax.
The supervisor also verifies that the startup-publication response contains its
exact pending revision and frozen operation before transport. A coordinator
rollback between discovery and publication cannot silently drop the new field
and still trigger a send. A lost publication response retains startup custody;
a later supported retry reconciles the stored operation, never infers absence.
An unavailable delivery identity/runtime is logged per candidate and retains
its pending startup; it does not abort processing the remaining reservations.
Native owner/waiter wake
commands also use an explicit key-bound caller. A receipt previously bound to a
different implicit caller is not permission to change its key or replay accepted
work: a conflict stays unresolved for reconciliation.

**Retiring an unleased worktree-only reservation.** A `release_requested`
reservation whose task never reached a captured `owner_session_id` (the normal
shape of a RESERVING-stage spawn failure — the attempt failed before any
session/claim ever existed) has no owner identity for `verdict_fn`/
`tracking.liveness_verdict` to key a `gone` verdict on, so that shared,
identity-keyed resolver stays `unknown` here exactly as it does for every
other claimed/started task's liveness GC — it must not be loosened generally,
since a generically claimed task's worktree may have no agent-worktrees
record at all, and an uncaptured `owner_session_id` can legitimately mean
"claim not yet registered" for a still-live worker.

`release_requested_bodies`'s own worktree-only retirement branch layers one
additional, narrowly-scoped check on top: when `verdict_fn` answers `unknown`
for exactly this shape (`task.get("owner")` and `owner_session_id` both
literally `None` -- not merely an owner string `_machine_from_owner` fails to
parse, e.g. a claimer's arbitrary non-`<machine>/<worktree>` worker id --
*and* the reservation's own `session_handle` is also empty, since a
spawned-but-never-claimed body (or one that yielded after claiming) can have
the same unset owner/owner_session_id while `session_handle` still names a
real recorded body whose liveness must resolve through its own path, not this
shortcut -- and the reservation's *own* recorded `worktree`,
`worktree_ownership == "created"`, and a `creating_host` matching this
supervisor's own `machine`, compared case-insensitively like every other
machine/SSH-alias comparison in this plugin — created by agent-dispatch
itself via `embody.prepare_reusable_worktree`, so the local agent-worktrees
registry is authoritative for whether it still exists), it cross-checks that
registry directly (`worktree_directory_present_fn`, default
`tracking.worktree_directory_present`, scoped to the **same allocation
project** persisted in the reservation's `allocation_project`, not a task-lane
or current worker-registry lookup). Missing legacy project provenance remains
unknown and does not run an absence probe. A failed probe degrades only this
reservation to `unknown`, never aborts the whole release pass. The probe also passes
`--include-other-platforms`: the registry's default `list` filters to the
host's *current* detected local platform, so a reservation created on this
same host under a different local platform (e.g. Windows vs. WSL) would
otherwise be silently omitted and its still-existing worktree misread as
absent -- presence, not per-platform enumeration, is what this probe answers.
It checks across every tracking status, not merely the ACTIVE-only set
`live_worktrees()` uses for orphan reaping — a `finalized` worktree may still
be fully present on disk. Only a confirmed absence retires the reservation;
an unresolved probe, a claimed task under any owner string (well-formed or
not), or a reservation whose `creating_host` differs from this host (a shared
cross-machine queue's reservation created elsewhere) all leave it `unknown`.
`worktree_directory_present`'s own docstring notes one residual, pre-existing
platform limitation it shares with `live_worktrees()`: agent-worktrees'
registry reader silently skips an unreadable tracking record rather than
reporting it, so an empty result cannot be perfectly distinguished from a
transient read failure for that exact record.

## Transport for a containerized producer

A producer running in a **Docker container** (e.g. a scheduled sweep container)
reaches the host coordinator over `host.docker.internal` (with
`extra_hosts: host.docker.internal:host-gateway`). Two facts shape the safe bind:

- The coordinator defaults to **loopback on an OS-assigned port** (advertised by
  `~/.agent-dispatch/run/endpoint.json`; `AGENT_DISPATCH_PORT` pins a legacy
  fixed port when deliberately set), which a container **cannot** reach through
  the host's `127.0.0.1`.
- On Linux, each compose service gets its **own** bridge network with its own
  host-local gateway (all in `172.16/12`, none LAN-routed), so no *single*
  host-local IP is reachable from every container. The address reachable from all
  of them **and** the host is the wildcard `0.0.0.0` — which also exposes the LAN.

So the containerized-producer transport is: **bind `0.0.0.0`, require a bearer
token, and firewall the port off the LAN** (allow loopback + the Docker bridge
subnets `172.16.0.0/12`; drop the LAN interfaces). The token is enforced by the
**bind-safety guard** (`server.check_bind_safety`): binding a wildcard host
without `AGENT_DISPATCH_TOKEN` is refused outright, so the powerful task-control
API can never land on the network unauthenticated. (A *specific* host-local bind
— loopback, a Windows vEthernet(WSL) IP, or one shared Docker bridge gateway — is
a deliberate non-LAN choice and is not guarded; a future shared-network refinement
could bind one gateway and drop the firewall requirement.) The producer sends the
same token as a bearer credential; producer credentials should be **create-only**,
separate from runner credentials.

## Fleet dispatch: a health-gated remote embody pool (Model C)

The supervisor spawns embody on its **own** machine by default
(`make_embody_spawn`). **Fleet dispatch** lets one always-on supervisor instead
fan bodies out across a **pool of capable-but-not-always-on hosts** — the shape a
containerized, always-on producer needs when the real work should run on
workstations elsewhere in the mesh. It reuses the supervisor loop and the
reservation primitive unchanged; only the spawn target and a capacity gate are
new (`fleet.py`).

Three properties define it:

- **Origin-owned lease (Model C).** The spawn reservation and the task lease stay
  on the supervisor's (origin's) coordinator, so at-most-once is **fleet-wide**,
  not per-pool-host. Only the *body* runs remotely; it drives the origin task's
  lifecycle (`claim`/`start`/`progress`/`complete`) **back to the origin over the
  existing bidirectional SSH mesh** — `ssh -n <origin> agent-dispatch <verb> …`
  (`-n` so a headless body's open stdin cannot hang the call),
  under a supervisor-assigned **synthetic owner** (the body's own worktree can't
  identify it to the origin). Because `ssh <origin>` would resolve the origin's
  machine identity, the body passes `--machine <pool-host>` on `claim` and
  `yield`, so pins, `machine:` selectors and `--exclude-self machine` apply to
  the host that runs the work. This introduces **no new network bind** on the
  origin: its control API never leaves loopback. The body runs **detached** on the
  pool host, so an SSH blip after launch never kills a running job.
- **Liveness-gated selection.** A pool host is a candidate only when it is
  reachable over SSH **and** has `agent-worktrees` (a single cheap
  `command -v agent-worktrees` probe inside a POSIX-only `case` construct,
  cached briefly) — or, in **headless-fleet**
  mode, `agent-bridge` (the binary a headless body embodies through). A probe
  counts only when it exits 0 **and** prints the resolved path. A bare
  `command -v` is not proof of a POSIX shell, because PowerShell resolves
  `command` to `Get-Command`; PowerShell and `cmd.exe` both reject the `case`
  construct. The headless probe
  also tries `where.exe agent-bridge` within the same timeout, so a Windows
  OpenSSH host qualifies; the CLI-embody probe stays POSIX-only because its
  remote command is a POSIX shell line. An unpinned task takes the first live
  pool host in config order. A task pinned to a `target_machine` runs **only**
  on that pool host (matched case-insensitively, like the claim): an asleep
  pinned host defers the task, and a pin outside the pool has no fleet
  candidate, because a body on any other host could not claim it. Selection
  also skips a host named by a `machine:` entry in the task's `excludes` and,
  when `requires` names `machine:` entries, any host they do not name (exact
  token match, as in the claim). A headless body on a Windows OpenSSH host needs
  the local Agent Bridge carrier: the SSH fallback sends a POSIX command line, so
  it uses the same probe to classify the host's login shell and refuses a host
  that resolves `agent-bridge` only through `where.exe` (a `cmd.exe` or
  PowerShell shell) instead of sending a command that shell would split.
- **Defer, don't fail, when the pool is asleep.** `FleetSpawner.can_spawn` is wired
  as the supervisor's **`capacity_gate`** — an optional pre-reservation check
  (default no-op → the local path is unchanged). When no host is live, the task is
  skipped for the cycle **without a reservation**, so an all-asleep pool never
  burns spawn attempts toward the dead-letter bound.

### Optional placement ordering (`fleet.placement_provider`)

A fleet lane can let an external provider order a **managed** subset of its
pool each cycle. The lane declares only a provider name and the managed hosts:

```yaml
fleet:
  pool: [devbox-1, linux-cde, devbox-2]
  origin: orchestrator
  placement_provider: {name: devbox, hosts: [devbox-1, devbox-2]}
```

`hosts` must be a non-empty, duplicate-free subset of `fleet.pool`; other pool
hosts are **unmanaged**. Both render paths (`to_supervise_args` and the daemon's
registration spec) emit `supervise --placement-provider '<json>'`.

The declaration never names what runs. The supervisor host looks `name` up in
its own trusted file, `placement-providers.json` in the agent-dispatch install
directory (`AGENT_DISPATCH_PLACEMENT_PROVIDERS` overrides the path):

```json
{"providers": {"devbox": {"argv": ["python", "/opt/order.py"], "timeout_seconds": 10}}}
```

Each entry has exactly `argv` (non-empty strings) and `timeout_seconds`
(0 < t <= 300). The timeout is the whole-call budget, including process-tree
cleanup. An unknown name, a missing or invalid entry, or invalid `hosts`
refuses the lane at registration or startup; nothing runs.

**Protocol (version 1).** stdin is `{"version": 1, "candidates": [...]}` with
the full managed host set; stdout must be `{"version": 1, "ordered": [...]}`,
a duplicate-free ordered subset of the candidates. A managed host that is not
in `ordered` takes no work this cycle. An optional `"scores": {host: number}`
map (known candidates, finite numbers) is recorded for audit only; it never
changes the order.

**Ordering.** Before liveness and before any reservation, unmanaged hosts keep
their configured positions and the managed positions are refilled in provider
order. Pool `[W1, CDE, W2]` with `ordered: [W2, W1]` tries `[W2, CDE, W1]`.

- **At most one call per lane per cycle**, made lazily for the full managed set
  and reused for every task in that cycle. There is no background sampler and no
  cross-cycle cache. Each lane runs in its own supervise process, so a slow
  provider slows only its own lane.
- **Failure** (start error, nonzero exit, timeout, bad JSON or version, unknown
  or duplicate ids) disables only the managed hosts for that cycle; unmanaged
  hosts stay eligible. When no eligible host remains, the task defers without a
  reservation or spent attempt and retries next cycle.
- **Hard pins.** A pin to an unmanaged host never calls the provider. A pin to a
  managed host uses this cycle's single result: it starts only when the host is
  in `ordered` and live; otherwise it defers and never moves to another host.
- **Audit.** A reserved placement can append one task event whose note starts
  with `fleet placement: ` followed by JSON: `decision_id`, `reservation`,
  `candidates_sent`, `provider_ordered` (and `provider_scores` /
  `provider_error`), `task_candidates`, `merged_order`, liveness `probes`,
  `selected`, `selected_provider_rank`, `spawn_ok` and `skipped` (each
  higher-ranked host passed over, with `excluded_by_task`, `not_live` or
  `not_reached`). Read it with `agent-dispatch events <task-id>`.
- **Audit delivery is best-effort diagnostics.** After the reservation's
  bookkeeping settles, the supervisor submits the decision to a bounded
  (32 records), single-writer, nonblocking outbox. One background thread posts
  it to the coordinator with a 2-second request timeout, so the sink never
  delays the cycle or spawn settlement. A decision can be missing from the task
  events, and is not retried, when:
  - the outbox is full: the new record is dropped;
  - a transport error occurs (unreachable coordinator, timeout): the writer
    backs off for 60 seconds, and records submitted or dequeued during the
    backoff are dropped;
  - the coordinator does not support the route (404 `Not Found` or 405): the
    outbox is disabled for the rest of the supervisor process, and every later
    record is dropped;
  - the coordinator refuses one record for another reason (for example 422, or
    404 for an unknown reservation): only that record is lost;
  - the supervisor shuts down: shutdown does not wait for the writer, so
    records still queued can be lost.

  Records omitted by the queue (full, disabled or in backoff) are counted
  in-process in `dropped` (with `submitted` and `delivered`) and logged at
  debug level; a failed delivery attempt is logged as a warning. These counts
  are not exported as metrics. A missing `fleet placement:` event therefore
  does not mean that the placement did not happen: the reservation's own
  bookkeeping stays authoritative.
- A lane without `placement_provider` never calls a provider and behaves as
  before. The legacy environment-variable lane path does not support it.

**Adoption and rollback (mixed versions).** A placement lane registers under
its own kind, `placed-supervised-lane`, not `supervised-lane`. The registration
validator requires `fleet.placement_provider` for that kind and refuses it on
any other kind, so the requirement cannot be stored or run as an ordinary lane.
A supervisor daemon or coordinator that predates placement treats the kind as
unknown: the coordinator refuses to store it, and the daemon logs
`skipping registration` and launches nothing. Such a lane stays down instead of
running without its provider. Its declaration also fails on an older parser,
which rejects the unknown `fleet` key.

Upgrade every supervisor host and its coordinator first, then add
`placement_provider` to declarations. Before a rollback, remove
`placement_provider` (the lane returns to `supervised-lane`), or accept that the
placement lane stays down until the upgrade returns. Direct registrations use
`supervise register --kind placed-supervised-lane --spec '<json>'`.

### Headless-fleet body (`--headless`) — the reliable remote embodiment

By default a fleet body is a **CLI/mux embody** on the pool host
(`agent-worktrees embody`). A seeded CLI session historically could *race the
input caret and never deliver its startup seed* on a since-fixed CLI startup
bug -- a kicked fleet body no longer risks that specific race on an up-to-date
CLI. Independent of that history, `--headless` (fleet-wide) still has its own
standing benefits: it embodies each fleet body as a **headless agent-bridge
ACP session** on the pool host — `ssh <host> agent-bridge create <agent> "<fleet
seed>" --no-wait` (`fleet.py` → `embody.spawn_fleet_headless_worker`) — spawning
the body in that host's own persistent agent-bridge daemon, which owns it
independently of the launching SSH invocation. It sidesteps the
CLI-start-prompt path entirely, so a bounded sweep embodies reliably on a remote
pool host with **no human attach**.

The seed is the **same** Model-C fleet seed as the CLI body
(`fleet_autopilot_worker_prompt` — drive the origin lease over `ssh <origin>`
under the synthetic owner), so a headless-fleet task claims + loops + progresses +
completes identically; only the *body* differs. A headless-fleet body is **not a
worktree**, so the *worktree-keyed* liveness probe doesn't apply — instead its
recovery handle is the **pool host's agent-bridge session id** (captured from
`create --no-wait --json` and stamped on the reservation as
`fleet-body:<host>:<session-id>`). The supervisor probes *that* through the
local Bridge carrier (`embody.fleet_body_verdict`, with bounded direct SSH only
when the command capability is absent)
for the same tri-state verdict: a **confirmed-live** body is heartbeated
(`hold_live_leases`) so a quiet-but-alive sweep isn't wrongly recovered, and a
**confirmed-gone** legacy body (its ACP session terminal or absent) has its reservation
released (`recover_gone`) so the next cycle re-embodies it — resuming from the
task's `progress_log`. As always, an `unknown` probe (ssh/bridge unreachable,
lagging reconcile) is never treated as death, so recovery cannot double-spawn a
live body. `--headless-agent AGENT` names the headless spawn profile
(default `task-worker`); on a fleet lane, `@host` targets the agent named after
each selected pool host.

For local headless bodies, a settled ACP turn is an implicit suspension
boundary. The supervisor publishes `IDLE`, suspends the task, and uses
`agent-bridge stop --reap-host` so both the Copilot process and its owned
Session Host release capacity while the ACP session record, task owner,
worktree, and reservation remain durable. A later steer or Resume sends the
next turn to that same session id, starts a fresh child, and returns the cold
reservation to `spawned`; it does not release the task for a new embodiment.
Ordinary and restricted native reservations retain their conversations on process
loss; only the legacy drivers follow replacement-based liveness recovery.

If retry preparation retains a worktree but the bridge recovery handle was
never captured, the headless factory resolves that worktree's existing
conversation through the bridge's non-forcing resume path. It does not call
`create` merely because the process or bridge handle is absent. A live
interactive holder defers the attempt; transport or metadata failures remain
explicit failures, not success-shaped fresh conversations. A genuinely new
allocation still creates its first conversation. The disposable-CLI label
remains a terminal cleanup policy, not permission to replace conversations
between candidate rounds.

This resume path is withheld, never attempted, when the retained worktree's
carried conversation was deliberately retired (an operator rearm starts the
task over): the worktree's own resume fallback resolves whatever session is
latest in that directory, independent of the reservation's own session
handle, so applying it to a retired conversation would silently resurrect
it instead of starting the genuinely fresh one the rearm intended. The
retired marker survives a retry that itself fails before recording a
replacement session, and clears again the moment a new, not-yet-retired
session is recorded. Every spawn entry point (the supervisor's headless
factory and the one-shot `create --spawn` CLI path) applies this same
decision via `spawn_factories.resume_worktree_eligible`.

CLI:

```
agent-dispatch supervise --pool host-a,host-b [--origin <alias>] \
    [--headless [--headless-agent AGENT]] [--label L …]
```

`--origin` is the supervisor machine's own SSH alias that bodies report back to
(defaults to the resolved local machine). Omit `--pool` for local spawn. Add
`--headless` for a headless agent-bridge ACP body on the pool host instead of a
CLI/mux one. `--charter CHARTER` layers a `.github/agents/<charter>.agent.md`
behavior overlay on the headless fleet venue (`--headless-agent`) — supported
for a headless fleet lane only; combining it with a CLI-embodied fleet lane
(`--embody-backend cli`) is refused up front, since `agent-worktrees embody`
has no charter-binding flag yet.

**Recovery-on-kill (headless fleet):** because the recovery handle is the pool
host's bridge session, a killed headless-fleet body is auto-recovered
(confirmed-gone → re-embody from progress), closing the fleet gap in the
liveness model. A **CLI/mux fleet body** still records a worktree handle but under
a synthetic owner it is not auto-joined to the *origin's* live-session registry,
so its auto-recovery remains deferred (the headless body is the recoverable fleet
path today).

**Deliberately deferred:** per-host concurrency caps (the global
`--max-concurrent` still applies fleet-wide); and load-aware pool selection beyond
config order.

## Running as a persistent service (the always-on last mile)

`agent-dispatch supervise` is only useful when something keeps it running: a
dispatched task queues forever until a supervise cycle observes it. On a
standalone deploy host the plugin installer therefore manages persistent
supervisors alongside the coordinator — systemd user units on Linux, Scheduled
Tasks on Windows — using the same `install|update|status|start|stop|uninstall`
verbs.

The legacy primary supervisor is unchanged: Linux installs
`agent-dispatch-supervisor.service`, Windows installs the Scheduled Task
`agent-dispatch-supervisor`, and both read `~/.agent-dispatch/supervisor.env`.
Existing hosts that use only the primary env keep the same behavior.

A host that needs more than one supervisor can add named profiles under
`~/.agent-dispatch/supervisors/<name>.env` (Windows:
`$HOME\.agent-dispatch\supervisors\<name>.env`). Profile names must contain only
letters, digits, `_`, or `-`. Each profile uses the same env-var schema as
`supervisor.env`; the installer maps it to its own supervisor:

- Linux: `agent-dispatch-supervisor-<name>.service`
- Windows: Scheduled Task `agent-dispatch-supervisor-<name>`

All supervisors share the generated launcher (`supervise-service.sh` on Linux,
`supervise-service.ps1` on Windows). The unit/task supplies the env file, so the
launcher stays generic and turns that env's label list into repeated `--label`
flags before running `supervise --all-repos`.

It is just the existing `Supervisor.serve` loop hosted persistently, so the
spawn-reservation guarantee (one embody per (task, attempt), across restarts and
multiple loops) is unchanged.

**Safety: every supervisor is label-gated independently.** `--all-repos` avoids
the lane-scoping gotcha where a short `--repo owner/name` form silently filters
*every* task out, which makes the **label opt-in the only thing between a
supervisor and embodying every queued task** (handoffs, interactive
worktree-pinned tasks, …). A primary or profile supervisor is enabled and
started only when its own env file sets at least one label; with no labels set
it is installed but left inert. The generated launcher also hard-refuses to run
label-less as a defense-in-depth guard.

```
AGENT_DISPATCH_SUPERVISE_LABELS=            # comma/space list; REQUIRED to enable
AGENT_DISPATCH_SUPERVISE_INTERVAL=30        # poll seconds
AGENT_DISPATCH_SUPERVISE_MAX_CONCURRENT=1   # max-one-active by default
AGENT_DISPATCH_SUPERVISE_MAX_ATTEMPTS=3     # dead-letter after N failed spawns
AGENT_DISPATCH_SUPERVISE_LABEL_MAX_ATTEMPTS= # optional LABEL=N overrides
AGENT_DISPATCH_SUPERVISE_HEADLESS_LABELS=   # labels embodied headless-ACP (subset of LABELS)
AGENT_DISPATCH_SUPERVISE_HEADLESS_AGENT=    # agent-bridge agent for headless bodies (default task-worker)
AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=        # advanced, e.g. --pool a,b --origin host [--headless]
```

Profile reconciliation is idempotent: `install`/`update` writes the primary
supervisor, writes every valid profile whose env file exists, and removes any
`agent-dispatch-supervisor-<name>` unit/task whose `supervisors/<name>.env` has
been deleted. Reconcile never touches the primary. `start`, `stop`, `status`,
and `uninstall` iterate the primary plus every present profile; status prints
whether each supervisor is active/enabled or inert because labels are absent. A
WSL guest or client-only host (`--no-service`) installs none and removes stale
supervisors; `--no-supervisor` opts a full host out of all supervisors while
leaving the coordinator installed.

On Windows, `install`/`update` stops the service-manager roots and inventories
the detached process tree before starting the current launchers. It retires
every prior `conhost`/PowerShell wrapper, supervisor master or direct loop,
registrar child (lane, evaluator, schedule, emitter), and descendant across all
installed runtime slots. The retirement runs once before the primary/profile
reconcile, so an old generation cannot keep producing after a version update and
starting one profile cannot tear down a sibling started moments earlier.

Example multi-label supervisor profile (`~/.agent-dispatch/supervisors/review.env`):

```
AGENT_DISPATCH_SUPERVISE_LABELS=code-review,nightly-scan
AGENT_DISPATCH_SUPERVISE_INTERVAL=30
AGENT_DISPATCH_SUPERVISE_MAX_CONCURRENT=1
AGENT_DISPATCH_SUPERVISE_MAX_ATTEMPTS=3
AGENT_DISPATCH_SUPERVISE_HEADLESS_AGENT=review-worker
AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=--pool anomalous-potato-wsl --origin mantis-counter --headless
```

## Genericity

Nothing here is specific to any one producer. The reservation is keyed only by
task id + attempt; the supervisor is a generic delegation-layer capability. Its
first consumer is an external nightly-sweep producer, but no consumer-specific
identifier appears in this code.
