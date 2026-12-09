# agent-bridge: one owner per session (design note)

Back to the [canonical effort](README.md).

Status: accepted. R0 (the interleaving harness and characterization suite),
R1 (the index writer, 3.6), R2 (the single write point for `status`, `client`
and `_prompt_task`), R3a (the owner package) and R3b (per-session operations
routed through it) are implemented; section 4 lists the rest. Scope: `plugins/agent-bridge`. A
prerequisite for the remaining Session Host slices, S6a-2 (hosted relaunch) and
S6b (removal of the process-owned path); builds on S6a-1 (#15750), which has
landed. Section 9 records how the design changed in review and implementation.

## 1. Why

S6a-1 took 17 review rounds. Apart from the command-classification findings of
rounds 1, 2 and 4, almost every finding falls into one of five classes. Each fix
added a guard, and the next round found a new way around it:

| Class | Rounds | Shape |
|---|---|---|
| Interleaving at an await | 5, 6, 7, 8, 9, 11, 15 | Two operations on one session both pass their checks (for example admit and stop, interrupt and admit, stop and reattach, publish and an owed cancel, a resync fence and an admitted prompt). Then one awaits, and the other changes the state the first one already decided on. |
| Cancellation ownership | 14, 15, 16 | Something is committed or spawned, then an await is cancelled before an owner is recorded. Nothing cleans it up. |
| Side effect before a refusable decision, or a durable mark after publish | 12, 15 | A gate is invalidated, a record retired, or a client or IDLE status published. Then a later check refuses, or a durable write fails. |
| Blocking or serial waits on the loop | 10, 13, 14 | The Host-index lock sleep-polls on the event loop. Per-Host network waits run one after another inside the heartbeat. |
| Cleanup confirmation | 16, 17 | A teardown reports "gone" on evidence that isn't valid on every platform, or a shutdown cancels the cleanup. |

These classes share one structural cause. Many modules mutate session state from
many concurrent coroutines, under several partial locks. The invariants hold
because of "re-check after every await" conventions, not by construction:

- `session.client` is assigned in 15 modules: session_resume (8 sites),
  session_start (3), session_host_reattach, session_host_liveness and
  runtime_idle (2 each), and one site each in session_lifecycle,
  session_host_connection, session_cold_drain, retained_recovery_settlement,
  retained_postload_completion, remote_relationships, remote_acp_sessions,
  local_launch_owner, cold_outages and acquisition_worktree_writer.
- Session `status` is written in about 20 modules. Some grep hits are other
  objects' status fields, so the counts are approximate. session_resume alone
  has about 15 sites, session_prompts about 5, remote_acp_sessions about 4, and
  session_start, session_lifecycle, session_handoff and session_core about 3
  each.
- `_prompt_task` is read or written in 18 modules.
- Several private flags have more than one writer: `_handoff_pending` (9
  assignments in 8 modules), `_stop_requested` (7), `_queue_recovery`,
  `_kick_after_teardown`, `_handoff_in_progress`, `_native_turn_transport`,
  `_bridge_send_identity` and `_remote_requested_session_id`.
- Per-session synchronization is spread over several primitives:
  - `_lifecycle_lock`, a `SessionLaunchLock` (a context-marking `asyncio.Lock`),
    serializes launch-bound operations.
  - `_turn_start_lock` serializes admission.
  - `_codespace_ownership_lock` covers CodeSpace ownership.
  - `turn_admission` adds a teardown epoch, a one-shot `SendGate` and a resume
    pin carried in context variables.
  - `pending_stop`, `queued_recovery` and the Host-index launch fence add
    durable obligations.
  - `owned_passes` and `committed_cleanup` add ownership for work that outlives
    its caller.
- Manager-wide task sets hold per-session work outside any per-session owner:
  `_remote_reap_tasks`, `_hosted_reap_tasks`, `_background_tasks`,
  `_auto_handoff_tasks` and `_backfill_tasks`.
- `SessionManager` combines 14 mixins that share `self`. Nine modules on this
  path sit at 944-999 lines, against the 1000-line module cap:
  - 999: session_resume, session_prompts and session_core;
  - 998: session_manager;
  - 997: session_start;
  - 957: session_lifecycle and session_host_launch_fence;
  - 952: session_targeting_cli;
  - 944: session_host_recovery.
- Two cross-process ledgers sleep-poll a file lease:
  - `HostIndex._locked_index` (session_host/host_index.py) retries
    `SingleInstance.acquire()` with `time.sleep(0.02)` for up to 5 s.
  - `hosted_cleanup_pending` does the same in `_exclusive()` (a lease wait)
    and `settled()` (a poll for a grace period).

  S6a-1 moved the async callers' index transactions into worker threads, one
  call site at a time (`run_off_loop`, `_fence_launch_off_loop`,
  `_register_host_launch_off_loop` and others). The synchronous methods are
  still callable from async code, and nothing enforces the rule.

S6a-2 and S6b change the same resume, start and teardown paths. Built on this
structure, they would run into the same review treadmill.

## 2. Goals and non-goals

Goals:

1. Exactly one in-process owner per session decides every state transition, one
   at a time. Nothing awaits between reading the state and recording the
   decision.
2. Every task a session starts is registered with that session's owner before
   its first await. The owner's structure provides the cancellation, shutdown
   and cleanup guarantees, not per-call-site conventions.
3. Host-index and cleanup-ledger I/O never blocks the event loop. A runtime
   assertion enforces this, not review.
4. The transition table is explicit data, and tests enumerate it.
5. The work ships as single-purpose PRs of about 800 changed lines or fewer,
   with no flag day and, by default, no v1/v2 selector (section 4).

Non-goals:

- Changing the wire protocols (ACP and the Session Host envelope), the HTTP and
  CLI surface, or the public `SessionStatus` values.
- Cross-process coordination. The Host-index compare-and-set and the
  zero-downtime cutover claims stay the cross-process authority. The owner is
  in-process only.
- Tier 2, a far-side Host over SSH. It stays additive on top of the prepared
  launch seam (`PreparedLaunch`).

## 3. Target design

### 3.1 The owner and its registry

`SessionOwner` lives in a new package, `agent_bridge/session_owner/`. Each live
session has exactly one owner, which is its own asyncio task. The owner holds:

- `state: OwnerState`, the internal state enum (3.2);
- `obligations`, the durable owed work (3.2);
- `inbox`, a FIFO of sequenced envelopes holding commands and effect events
  (3.3);
- `effects`, the registry of the session's child tasks (3.5);
- the session's handles: client, Host attachment, native turn transport and the
  current turn record.

The manager keeps an **owner registry**:

- **Get-or-create is atomic.** It is a synchronous dictionary operation on the
  loop with no await, so two callers can't create two owners for one session.
- **Owners are lazy.** An owner is created when the first command or startup
  obligation for its session arrives, not for every loaded record.
- **Retirement:**
  1. An owner in `ENDED`, or at rest in `DORMANT` or `STOPPED` with no
     obligations, no effects and an empty inbox, retires itself.
  2. It closes its inbox, so later enqueue attempts fail over to the registry.
  3. It removes its registry entry only if the entry is still this owner (an
     identity check).
  4. A later command creates a fresh owner from the persisted record.
- **Unexpected exit.** A done-callback on each owner task marks the session
  `FAILED` if the task exits through an exception. Its durable obligations stay
  as written, and its pending reply futures fail with "owner failed".

There is no supervisor TaskGroup. A shared TaskGroup would let one owner's bug
cancel every other session's owner. On Python 3.11 it also refuses new tasks
while it shuts down, which collides with the held-cancel primitives that
irreversible cleanup relies on.

One owner step:

```
async def run(self):
    while not self.retired:
        env = await self.inbox.get()                 # FIFO by global sequence number
        step = decide(self.snapshot(), env.message)  # pure and synchronous
        if step.durable:                             # intent records, clears, CAS
            outcome = await self.persist(step.durable)   # writer thread; bounded
            if not outcome.ok:
                step = decide(self.snapshot(), PersistRefused(step, outcome))
        self.commit(step)                            # state, handles, status: no await
        for effect in step.effects:
            self.start(effect)                       # registered before its first await
        env.settle(step.reply)                       # exactly once; may be deferred
```

The order is **decide, persist, commit, then effects and reply**. Nothing is
published before its durable writes succeed. A failed or refused persist commits
nothing: the refusal is decided as an event (for example, a reattach stays
pending), and the command gets an explicit error or unconfirmed reply. That
closes the durable-mark class.

`persist` awaits the index writer (3.6), so the event loop never blocks. Only
this owner waits, for at most the writer's per-transaction deadline (default 5
s, today's lease bound). Every other session keeps running. A persist can't be
an effect that runs alongside later decisions: a later message would be decided
against a state that might still be rolled back.

Rules that remove the finding classes by construction:

- **Nothing interleaves.** `decide()` is a pure function of (snapshot, message).
  Apart from the bounded persist, the step has no await between reading the
  state and committing, so no other operation on this session can interleave.
  (Interleaving class.)
- **Add before act, clear after confirm.** A step that will do something
  irreversible writes its intent obligation (`cleanup_owed`, `pending_stop`,
  `retirement_pending`) in persist, before the effect starts. It clears that
  obligation only in the step that handles the confirmation event. A partial
  failure leaves an extra obligation, never a missing one. Obligations are
  idempotent: honouring one that turns out to be already done is a no-op.
  (Cancellation and durable-mark classes.)
- **Refusals have no side effects.** A refusing step has no persist, no effects
  and no obligation changes. A test checks this for every refusing cell of the
  table. (Side-effect-before-decision class.)
- **Handlers never wait on the network.** Anything slower than a local write
  runs as an effect task: ACP init, a cancel-and-settle, a reattach, a reap. A
  stop that arrives while a launch is in flight is decided at once.
- **Results come back as events.** Effects never mutate session state. They post
  events to the inbox, and those are decided like any other message. Each event
  carries its effect's generation (3.4).

### 3.2 Internal state and obligations

The public `SessionStatus` values (CREATED, STARTING, RUNNING, IDLE, STOPPING,
STOPPED, FAILED, ENDED) stay the external contract. Status becomes a projection,
`project(state, obligations)`, written in exactly one place: `commit`.

The internal state is finer and closed:

| State | Meaning | Projects to |
|---|---|---|
| `NEW` | Created, never launched | CREATED |
| `LAUNCHING` | A launch effect is in flight (prepare, spawn, register, ACP init) | STARTING |
| `RECOVERING` | Loaded after a restart with an indexed Host; a reattach effect is in flight | STOPPED |
| `RECOVERING_CANCEL` | Reattached with `pending_stop` owed; the forced cancel is being written and settled, and the client is not yet published | STOPPING |
| `IDLE` | Client attached, no turn | IDLE |
| `ADMITTED` | Prompt accepted; the send effect hasn't passed the write boundary | RUNNING |
| `TURN` | Prompt written; turn running | RUNNING |
| `ADOPTED_TURN` | A reattached Host may be running a turn that no local prompt owns. Unknown counts as live. | RUNNING |
| `INTERRUPTING` | An Interrupt reached a prompt that was or may have been written. The session stays attached and waits for the cancel write and the interrupted turn to finish (3.8). | RUNNING |
| `STOPPING` | Stop decided; cancel, settle, then detach or reap in flight | STOPPING |
| `RELAUNCHING` | Resync, the resume ladder or recreate: retire the old launch, then launch | STARTING |
| `HANDOFF_SOURCE` / `HANDOFF_TARGET` | One side of a session handoff (3.7) | RUNNING / STARTING |
| `DORMANT` | No client; resumable | STOPPED |
| `FAILED` | Launch or recovery failed; resumable | FAILED |
| `ENDED` | Terminal | ENDED |

Durable obligations are orthogonal to the state and survive a restart:

- `pending_stop`;
- `queued_recovery`;
- `retirement_pending`;
- `manual_permissions`, which is monotonic: it can only tighten;
- `cleanup_owed`, an unconfirmed reap, written as an intent record before the
  reap starts.

They live where they live today.

**Store ordering.** Each obligation has one authoritative store:

| Store | Authoritative for |
|---|---|
| Host-index launch record | Indexed launches: `pending_stop`, `manual_permissions`, `retirement_pending`, `cleanup_owed` |
| Session database | Status, queued prompts, `queued_recovery` |
| Hosted-cleanup ledger | Unindexed local launches; #15829 tracks giving them a durable record |

When one step writes more than one store, it applies the add-before-act and
clear-after-confirm rules in this order: obligation adds in the index, then the
database, then the ledger; obligation clears in the reverse order. If the step
fails partway, the stores hold a surplus obligation, which the next owner of
that record honours idempotently. A step never commits in memory a change that a
later store refused.

**Read-time status inputs.** Today, some status is computed when it's read:

- `public_state()`, `is_at_rest()` and `liveness_state()` (session_manager.py
  about 890-940);
- `metadata_in_use()` (about 875-886), which reads `_lifecycle_lock.locked()`,
  `_codespace_ownership_lock.locked()`, `_turn_start_lock.locked()` and
  `_prompt_task`.

These stay public. Their owner-backed forms:

- `metadata_in_use` means a non-empty inbox, an in-flight persist or effect, or
  a state other than an at-rest state.
- `is_at_rest` means the state is at rest and there are no in-flight effects.
- `liveness_state` reads the owner's last `InspectResult`.

R0 characterizes every one of these inputs, so each conversion proves the
answers are the same.

### 3.3 Messages, ordering and replies

**Commands** come from callers through the manager API, and each carries a
reply future: `Start`, `Submit(prompt, queued)`, `Interrupt`,
`Stop(exact, reason)`, `End`, `Resync`, `Resume(implicit, permission_callback)`,
`Handoff`, `Inspect(deadline)` (heartbeat), `Drain` (redeploy) and `Shutdown`.

**Events** come from the owner's own effects and timers: `LaunchSucceeded`,
`LaunchFailed`, `ReattachSucceeded`, `ReattachUnreachable`, `PromptWritten`,
`TurnFinished`, `CancelWritten`, `CancelSettled`, `HostExited`, `InspectResult`,
`CleanupConfirmed`, `CleanupUnconfirmed`, `PersistRefused` and
`TimerFired(kind, gen)`.

**Ordering.** There is one FIFO inbox, and every envelope gets a global
sequence number when it's enqueued. There is no priority lane. A priority lane
would let dependent messages overtake each other: an Interrupt would overtake
the Submit it targets, and a Stop would overtake the Start it should cancel.
Head-of-line delay stays small because decisions are synchronous and the only
wait inside a step is the bounded persist.

Commands that end the session (`Stop`, `End` and `Shutdown`) **sweep** when
they're enqueued. Any earlier-sequenced Start, Submit, Resync, Resume or Handoff
command that hasn't been dequeued yet is marked superseded. When it's dequeued, it's
refused with reason "stopping", with no persist and no effects. This is a valid
linearization, because none of those commands had been acknowledged. Interrupt
does not sweep the inbox: it's decided in order, after the Submit it follows.
It does clear the durable prompt queue (3.8), and by then that queue holds every
queued Submit sequenced before it. Tests cover each overtaking pair: Submit then
Interrupt, Start then Stop, Submit then Stop, Resync then Stop, Resume then
End, and Handoff then Stop.

**Reply futures:**

- Each settles exactly once. A double settle is an owner bug and fails loudly.
- A caller cancelled before its command is dequeued withdraws the command. The
  envelope is dropped unanswered, so a cancelled Submit is never sent later.
- Once a command is dequeued, the caller's cancellation doesn't cancel it. The
  manager awaits the reply under `asyncio.shield`, and the owner finishes the
  step and its effects. R3b's routed entrypoints forward the cancellation
  instead (9): the step is cancelled, at most once, and the caller waits for
  its cleanup, as if it had run the body itself.
- A command that can't complete within its bound replies with an explicit
  unconfirmed outcome (today's `stop_unconfirmed`), and its obligation stays
  recorded.
- When an owner exits for any reason, it fails every pending future and every
  queued envelope with "owner ended" or "owner failed".

**Re-entrancy: external entrypoints versus owner-local calls.** Operations
reach a session in one of three ways:

- **External entrypoints.** Each public per-session manager method (for example
  `resume_session`, `stop_session`, `submit_prompt` or `interrupt_turn`) becomes
  a thin wrapper. It builds an envelope, enqueues it on that session's owner,
  and awaits the reply. Routes, the CLI, manager-level passes (heartbeat and
  monitoring, startup reattach, dormancy, managed-message drain), detached
  background tasks and other sessions' owners all use these.
- **Owner-local calls.** When a running step needs another operation on its
  own session, it calls the public method, and the routing runs that method's
  body inline, as part of the same step, because the caller is already the
  session's step. There is no envelope, no reply future and no second pass
  through the inbox, and the step already has the session to itself. Implicit
  resume and the handoff source's own resume and stop are this kind (4, R3b).
- **Tasks spawned by an earlier step** (turn runners, ACP callbacks, the
  auto-handoff task) are not inside the running step. They use external
  entrypoints, so their command is sequenced after the current step.

Until R6 makes a launch an effect, R3b runs two external entrypoints beside
the running step when a launch-carrying step runs with nothing queued behind
it: an Interrupt, and an End of a remote ACP session (9). A Stop's refusals and
its durable stop request run in the caller when it is sent; only its teardown
is a step (9).

A context variable carries `(owner, step sequence)`. It is set for each step,
and child tasks the step creates inherit it. That includes the task Python 3.11
creates inside `asyncio.wait_for`. An enqueue on owner O fails loudly when the
sender's variable names O's *currently running* step. That send could only
deadlock, so it's an owner bug and never a way to compose operations. A sender
whose variable names an earlier step of O is allowed: that step has finished.
Effects started through `detached_context` clear the variable.

One hazard is left: a step that waits on a task spawned by an earlier step.
Today's interrupt and stop do this, with a wait bounded to 10 s on the turn
task. If that task awaits a reply from the same owner, each side waits for the
other until the bound expires. R0 records which same-session calls the turn
runner and ACP callbacks make. R3b keeps those waits bounded, and logs a step
whose bound expires while the inbox holds a command from the task it's waiting
on. Turning such calls into posts (enqueue without awaiting the reply) is left
to the family slices.

### 3.4 Generations and timers

There are two generations:

- **`launch_gen`** increases on every launch, relaunch and reattach.
- **`turn_gen`** increases on every admission, interrupt and stop.

An event carries the generations its effect started under.

**Superseded events are never dropped if they carry a live resource.** Two
examples:

- A `LaunchSucceeded` or `ReattachSucceeded` with a stale `launch_gen` holds a
  live client and Host attachment. The step that sees it starts a reap or
  detach effect for that attachment, chosen by the launch record's reapability,
  and records `cleanup_owed` first.
- A `TurnFinished` with a stale `turn_gen` updates nothing, but it still
  releases the turn's transport. The one exception is the turn an Interrupt or
  Stop is waiting for. `INTERRUPTING` and `STOPPING` record that turn's
  generation, and its `TurnFinished` (and its cancel's `CancelWritten`) settle
  them (3.8).

Events that carry no resource are dropped when they're stale. A table test
delivers every event kind with a stale generation in every state.

**Timers are events.** No handler sleeps. A timer effect posts
`TimerFired(kind, gen)`, and a timer whose generation is stale is dropped. The
timers are:

- the stop settle bound (`_STOP_SETTLE_SECONDS = 10`, session_lifecycle.py);
- the pending-stop reach bound and retry backoff (`_REACH_SECONDS = 20` and
  `_RETRY_BASE_SECONDS = 30`, pending_stop.py);
- the drain auto-release (`DRAIN_AUTO_RELEASE_S = 900`, session_core.py);
- the idle-shutdown interval;
- the heartbeat inspection deadline.

### 3.5 Effects, the write boundary, cancellation and cleanup

Every effect starts through `self.start(effect)`, which creates a task and
registers it in the owner's effect set (kind and generation) before the
coroutine's first await. A done-callback converts the task's outcome, including
an exception or a cancellation, into an event. An effect never mutates session
state directly.

**The prompt write boundary.** The ACP prompt frame is enqueued inside
`AcpClient._prompt_rpc` (acp_prompts.py: `_prompt_or_transport_lost` calls
`check_send_boundary()` and then `_prompt_rpc` with no await between them).
"Cancel the send effect before it writes" can't be guaranteed by task
cancellation, so the synchronous currentness check stays, in this form:

1. The send effect holds the turn record it was started with, which includes
   that turn's `turn_gen`.
2. Immediately before the SDK call, with no await between, it checks
   synchronously that the record's `turn_gen` still equals the owner's current
   `turn_gen`, and sets `turn.write_started = True`. If the check fails, it
   raises `PromptSendDropped`, as today.
3. Stop or Interrupt decided in `ADMITTED` bumps `turn_gen` in `commit`. Then it
   reads `turn.write_started`:
   - If it's false, the prompt can no longer be written. The turn ends
     cancelled with nothing to cancel, and no cancel is written. A cancel with
     no turn to stop could reach the agent after the next admission and cancel
     that prompt.
   - If it's true, or if the state is unknown for any reason, the step writes
     the cancel, as it would in `TURN`. It moves to `INTERRUPTING` (Interrupt)
     or `STOPPING` (Stop), never straight to `IDLE`, so no new prompt is
     admitted until that cancel and the interrupted turn have finished.

`turn.write_started` is the only field an effect writes. It is write-once, and
the owner reads it only in a later step. Single-threaded loop semantics make the
check and the flag one atomic step relative to every owner decision. The
`SendGate` object and its context variable go away; this check replaces them.

**Held cancellation exists only inside effects.** Irreversible steps (a reap, a
pinned group kill, an index retirement) keep using `committed_cleanup`'s
held-step primitives (`step_held`, `run_held` and `finish_committed`) and the
fence's `_await_worker`, but only inside effect tasks. The owner loop never
holds a cancellation. Each such step's intent record (`cleanup_owed`) was
written in persist before the effect started. If loop shutdown cuts the step
short, the next process's `RECOVERING` pass drains the obligation.

**The heartbeat and startup passes.** These passes send `Inspect` or `Recover`
to the owners that have live or unknown Hosts or due obligations, and await the
replies under one pass deadline, with bounded fan-out (a concurrency limit).
Each owner deduplicates its own in-flight inspection (one per kind), so a
hanging Host costs a pass its budget at most once. This replaces
`owned_passes`.

**Orderly shutdown** (drain, redeploy or process exit):

1. The manager broadcasts `Shutdown` to every owner.
2. Each owner decides to detach or reap each launch, exactly as the drain does
   today, and starts those effects.
3. The manager joins all owners with one bounded deadline.
4. Any owner still running at the deadline has already persisted every intent
   it needs, so the next process recovers it.

The design doesn't rely on the order in which `asyncio.run` cancels leftover
tasks, which is undefined.

### 3.6 Host-index and cleanup-ledger I/O

**Chosen: one writer thread per event loop, over the existing JSON files.** In
production the bridge has one loop, so this is one writer per process. The
writer runs every index and cleanup-ledger transaction that async code awaits:
wait for the locks, read strictly, compare-and-swap, then atomically replace the
file. The file lease is a byte-range lock, so this works the same way on
Windows.

- **Serialization.** Every transaction on a store, from any writer, any
  synchronous caller's thread and any bridge process, takes two locks in this
  order. First, a process-wide `threading.Lock` per store path
  (`process_lock`) queues this process's threads without polling, including
  the writers of two event loops in one process. Second, the store's file
  lease excludes other bridge processes and generations. Both waits share the
  existing bound, and past it the transaction fails as busy, as before. For a
  writer job that bound starts when the job is submitted, so time spent in
  the writer's queue counts against it. A job whose bound passed while it was
  queued is refused as busy before it takes a lock or creates anything, and a
  job that starts late waits only for what remains. Every blocking wait inside
  a job is timed against that one deadline: the process lock, the index lease,
  and the ledger's process gate and lease.
- **Jobs are data, not code.** An `IndexJob` names one of the index's own
  compare-and-set methods (`admit`, `fenced_launch`, `register`,
  `set_resume_flag`) with plain arguments. A `LedgerJob` names one ledger step
  (`settle` or `sweep`). Closures, bound methods and partials are refused, and
  so is a fenced commit's `apply` callback, which stays on the loop. Each named
  method already is the store's compare-and-swap, so a generic `Txn` spec isn't
  needed. The writer never touches a session, a client or a manager map. The
  caller publishes the outcome on the loop, so cache publication and
  transactions can't race. That race is the S6a-1 round-14
  register-versus-refresh finding.
- **Purity.** A critical section (`critical_section`) does only its store's
  read, compare-and-set and flush, plus bounded local process-identity probes
  (`/proc`, native process queries, a signal-0 check). It never awaits: an
  operation that returns an awaitable is refused. It never starts a subprocess
  or opens a network connection: with `AGENT_BRIDGE_STRICT_INDEX_IO=1`, an
  audit hook refuses either inside a critical section on any thread.
- **Cancellation.** A caller's cancellation withdraws a job that hasn't
  started yet. The job then never runs, commits nothing and settles as a
  refusal. A cancellation that arrives after the job started is held until the
  job finishes, then re-raised. A caller holding a session's launch lock
  therefore never releases it while its transaction may still commit, and its
  wait is bounded by its own job's deadline, not by the jobs queued ahead.
- **Reads.** The unlocked `refresh()` and `_load()` reads are unchanged. They
  take no lock and never wait: writes are atomic replaces, and a read that a
  mutation's publication overtook is discarded.
- **Cleanup ledger.** `require_settled_async` runs each sweep and settle step
  as a writer job and waits between steps on the loop, so neither the loop nor
  the writer is held for the exit grace.
- **Shutdown.** Shutdown is a fence: once it returns, no job submitted before
  it is still running. Queued jobs that haven't started are cancelled and
  reported to their callers, and the writer finishes its current transaction,
  whose deadline bounds its lock waits, and is joined. Until the join
  returns, the writer stays registered as closing, and a job submitted
  meanwhile is refused in the same way rather
  than starting a second writer. A job submitted after the join starts a
  fresh writer, which can't overlap the joined one. Jobs touch only the index
  and ledger files, never the bridge database, and a late Host registration or
  retirement is still worth committing for the next generation. If the join
  fails, the writer stays closing and refuses every later job.
- **Enforcement.** `_locked_index` and the ledger's `_exclusive` flag a lock
  wait taken on an event loop thread. In production this warns once per call
  site. Raising there would turn every unconverted call site into an outage.
  With `AGENT_BRIDGE_STRICT_INDEX_IO=1`, which the agent-bridge test suite
  sets, it raises for bridge code that isn't listed in `LEGACY_ON_LOOP`, so
  CI catches a new on-loop caller. The list names the synchronous call sites
  that predate the writer. The family slices convert them and remove each
  entry, and R10 empties the list. Synchronous callers outside any loop, such
  as the CLI, keep the synchronous API.

**Deferred indefinitely: SQLite in WAL mode.** It would change the format.
During a zero-downtime cutover, two bridge generations would then need a
dual-write window, and the cutover claims and version-mux readers would move
with it. That risk isn't justified while one writer per process removes the loop
blocking.

### 3.7 Flows the table must cover

Each flow below gets declared rows in the family PR listed:

| Flow | Handling | Family |
|---|---|---|
| Implicit resume (`DORMANT` + Submit) | `LAUNCHING`; the prompt becomes a queued obligation, delivered on `LaunchSucceeded` | Prompt |
| Handoff | `Handoff` to the source owner moves it to `HANDOFF_SOURCE` and sends `Start(handoff)` to the target owner. The two-owner protocol runs with one cross-owner deadline. Owners never wait on each other while holding state: they exchange events. When both must be addressed together, the lower session id goes first. `_handoff_pending` and `_handoff_in_progress` become state. | Handoff |
| `runtime_idle` transfer, borrowed sessions, maintenance-refresh status | Commands to the owner (`Transfer`, `Borrow`, `Release`, `Refresh`). Their status writes become projections. | Runtime |
| Cold drain | `Drain` plus `TimerFired(drain_release)`; the cold-outage records become obligations | Teardown |
| CodeSpace and container ownership, parity faults | `_codespace_ownership_lock` becomes owner state; a parity fault is an event that moves to `FAILED` with a reason | Start |
| Remote ACP sessions | The same owner; the launch effect is the remote attach, and the remote status writes become events | Start |
| Native turn transport | Part of the turn record, released with the turn | Prompt |
| Owed cancel on reattach | `RECOVERING` → `RECOVERING_CANCEL` → `IDLE`, and the client is published only after the cancel is written, settled and its mark durably cleared. Fixes S6a-1 rounds 11 and 12 by construction. | Recovery |

### 3.8 Transition table (key rows)

The table is data: a mapping from `(OwnerState, message type)` to a handler, in
`session_owner/transitions.py`, plus a declared `REFUSE(reason)` for each
unsupported pair. A pair with no entry fails the build. It's never a silent
no-op.

**The queue rule.** The durable prompt queue (session database) is cleared by
Interrupt and End and kept by Stop, as it is today. Today `interrupt_turn`
clears it before writing the cancel, and `test_interrupt_clears_queue`,
`test_end_clears_queue` and `test_stop_preserves_queue` cover these behaviours.
In the owner, an Interrupt that cancels or drops a prompt clears the queue in
its persist step, whether or not that prompt was written. The clear emits
`queue_cleared` with reason `interrupted`, and it comes before any cancel is
written. If that persist fails, the Interrupt is refused and nothing else
changes (3.1). The clear is durable and happens in the step that decides the
Interrupt. So the later settlement can deliver only prompts queued *after* the
Interrupt was decided, never one it cleared.

**Interrupt settlement.** A prompt that was or may have been written can only
be stopped by a cancel. That cancel can reach the agent late, so the session
admits nothing new until both of these have happened:

- the cancel effect has finished (`CancelWritten`, or the write failed);
- the interrupted turn has finished. For a local turn that's its
  `TurnFinished`. For an adopted turn it's the Host reporting that the turn
  ended.

`INTERRUPTING` records the interrupted turn's generation and waits for both.
Only a prompt that was definitely never written returns straight to `IDLE`.
The send effect always reports how it ended, written or not, so `INTERRUPTING`
never waits for a turn that didn't start. The cancel and any later prompt use
the same ordered ACP stream, so once the cancel is written it can't arrive after
a prompt admitted later.

| State | Message | Next | Persist / effects / reply |
|---|---|---|---|
| NEW, DORMANT, FAILED | Start / Resume | LAUNCHING | `launch_gen`+1; launch effect |
| LAUNCHING | Stop | STOPPING | persist `cleanup_owed`; cancel the launch effect (its held cleanup reaps); reply once cleanup is confirmed or unconfirmed |
| LAUNCHING | LaunchSucceeded (current) | IDLE | publish the client; reply to Start |
| any | LaunchSucceeded (stale) | same | persist `cleanup_owed`; reap or detach effect |
| LAUNCHING | LaunchFailed | FAILED | reply with the error; cleanup is already owned by the effect |
| RECOVERING | ReattachSucceeded, `pending_stop` owed | RECOVERING_CANCEL | write the forced cancel (effect) |
| RECOVERING_CANCEL | CancelSettled | IDLE (serving a Resume) or STOPPING → DORMANT (startup pass) | persist: clear `pending_stop`; then publish the client (Resume) or detach as the stop would have. If the persist is refused, stay and retry. |
| RECOVERING | ReattachUnreachable | RECOVERING | keep obligations; `TimerFired(reattach_retry)` with backoff |
| RECOVERING | Stop | RECOVERING | persist `pending_stop`; reply unconfirmed unless a reattach completes within the bound |
| RECOVERING | Interrupt | RECOVERING | refuse as unconfirmed ("the Session Host is not attached"), as today |
| IDLE | Submit | ADMITTED | `turn_gen`+1; send effect |
| IDLE, DORMANT, FAILED | Interrupt | same | reply "nothing to interrupt"; the queue is kept, as today |
| LAUNCHING, RELAUNCHING | Interrupt | same | if the launch carries an implicit resume's prompt: `turn_gen`+1, persist: clear the queue, and that prompt ends cancelled, never written. Otherwise reply "nothing to interrupt". The launch continues. Today this path drops the unsent prompt but keeps the queue. R0 characterizes it, and R6b makes the alignment an explicit, tested change. |
| ADMITTED | Stop | STOPPING | `turn_gen`+1; the queue is kept; write the cancel if `write_started` (or unknown); otherwise the turn ends cancelled |
| ADMITTED, `write_started` false | Interrupt | IDLE | `turn_gen`+1; persist: clear the queue; the turn ends cancelled; no cancel is written and nothing is delivered; reply |
| ADMITTED, `write_started` true or unknown | Interrupt | INTERRUPTING | `turn_gen`+1; persist: clear the queue; record the interrupted turn; write a forced cancel |
| ADMITTED | PromptWritten | TURN | none |
| TURN, ADOPTED_TURN | Interrupt | INTERRUPTING | `turn_gen`+1; persist: clear the queue; record the interrupted turn; write a forced cancel |
| TURN | TurnFinished (current) | IDLE | deliver the next queued prompt, if any |
| TURN, ADOPTED_TURN, INTERRUPTING | Submit | same | refuse "busy" (direct) or enqueue (queued) |
| INTERRUPTING | Interrupt | INTERRUPTING | persist: clear the queue again; no second cancel, because the first is already written or being written |
| INTERRUPTING | CancelWritten / TurnFinished for the interrupted turn | INTERRUPTING until both have arrived, then IDLE | on IDLE: reply to the Interrupt, then deliver the next queued prompt, if any. Only a prompt queued after the Interrupt can be there. |
| INTERRUPTING | `TimerFired(interrupt_settle)` | INTERRUPTING | reply to the Interrupt (today's 10 s bound); admission stays closed, and the wedged-turn watchdog (Inspect) is the backstop |
| TURN, ADOPTED_TURN, INTERRUPTING | Stop | STOPPING | the queue is kept; write the cancel, unless an Interrupt's cancel is already written or in flight; `TimerFired(stop_settle)`; then detach (reapable or non-reapable) |
| any attached | HostExited | DORMANT | persist `queued_recovery` if prompts are queued |
| IDLE, ADOPTED_TURN, TURN | Resync | RELAUNCHING, or refuse | refuse while a local turn is live, with nothing changed; otherwise persist `retirement_pending`, then retire, then launch |
| RELAUNCHING | LaunchSucceeded / LaunchFailed | IDLE / FAILED | as for LAUNCHING |
| DORMANT with `queued_recovery` due | Inspect | LAUNCHING | resume to deliver the queue |
| STOPPING | Submit / Resync / Resume | STOPPING | refuse "stopping" |
| ENDED | any command | ENDED | refuse "ended" |

Under the owner, the admission epoch, the `SendGate`, the resume pin, the
teardown fence, the `_stop_requested`, `_stop_settling` and `_stop_notices`
flags, and `owned_passes` all become unnecessary. They are deleted as each
family converts.

## 4. Migration and slicing: a strangler, not a selector

The migration has two steps, with no v1/v2 selector. Running v1 and v2 side by
side behind a selector was rejected as the default for these reasons:

- Several families would exceed 800 lines.
- Mixed v1/v2 traffic would be hard to reason about.
- The single-writer assertion couldn't be enabled until v1 was gone.
- An off-by-default v2 gets no real use before the flip.

**Step 1: serialize.** Route every existing per-session operation through the
owner's FIFO inbox, so operations on one session stop overlapping. The handler
logic is unchanged and the owner just runs it one step at a time. What changes
is the call structure (3.3):

- Each public per-session method becomes an external entrypoint that enqueues
  and awaits the reply (`@routed`); the owner runs its unchanged body as the
  step.
- A handler that today calls another public method on its own session runs
  that method's body inline, inside the same step: the routing sees that the
  caller is already the session's step and doesn't enqueue. The known sites,
  all of which R0 characterizes first:
  - the implicit resume in the submit path;
  - the queued-prompt drain kick and its resume, inside the locked submit or
    queue step;
  - the context-pressure handoff inside that same step;
  - the handoff source's own resume, and its forced stop at the end;
  - resync's nested resume;
  - end-if-idle's end;
  - the reattach "Resume" nudge, when reattach runs inside a resume.
- A call to *another* session (the handoff successor, a parity end, a start that
  ends an existing session) stays an external call to that session's owner. R0
  checks that no two owners can wait on each other this way, and R9 later turns
  those calls into event exchanges.
- Background tasks (turn runners, ACP callbacks, the auto-handoff task) and
  manager-level passes stay external callers.

Then:

- `Stop`, `End` and `Shutdown` sweep queued commands (3.3).
- If a preemptible handler is in flight (start, resume, resync or the admission
  wait), they cancel it and rely on the cancellation-safe cleanup that S6a-1
  hardened.
- Turn bodies keep running as background tasks, now registered with the owner.

This step alone removes most of the interleaving class, because the remaining
races were between handlers, not inside one.

**Step 2: convert family by family.** Replace one family's v1 handlers with
decide/persist/commit/effect handlers at a time. Converted and unconverted
handlers can't interleave, because the owner still runs one step at a time.

| # | PR | Behaviour change | Notes |
|---|---|---|---|
| R0 | Interleaving harness and characterization suite | none (tests only) | Named checkpoints (`interleave_points`, a no-op in production) pause one operation while another runs; R0 places `interrupt.fenced` and `stop.fenced`, and later slices add checkpoints where a scenario needs one. A pinned inventory classifies every call one per-session method makes to another through `self` (same session, other session, or a background task or manager pass), so a new call fails until it is classified. Recorded flows show which same-session calls run nested in the caller's task. Scenarios cover Interrupt and Stop queue behaviour and a Stop during an implicit resume, and the read-time status inputs (3.2) are characterized. S6a-1's findings keep the regressions that landed with each fix. The suite runs once, on the one code path. |
| R1 | Writer thread per event loop for the Host index and cleanup ledger; data-only jobs; on-loop lock-wait check (warns in production, strict in tests) | none (latency only) | `_fence_launch_off_loop`, `_register_host_launch_off_loop` and similar helpers run their transactions as writer jobs, and the cleanup ledger's settle wait polls on the loop between writer steps. `run_off_loop` remains only for blocking reaps. Existing on-loop call sites are listed in `LEGACY_ON_LOOP`. |
| R2 | One write point for `status`, `client` and `_prompt_task` (`session_state.publish`) | none | Mechanical change across about 20 modules; a source scan test keeps direct writes out. Until R3b installs R3a's owner check through `install_write_check`, the check only requires a write to run on an event-loop thread. Hydration from the database (`session_state.hydrating`) is exempt, because it runs before anything else can reach the sessions and may run from a CLI or a worker thread. A failed check warns once per call site, or raises under `AGENT_BRIDGE_STRICT_SESSION_WRITES=1`, which the agent-bridge tests set. |
| R3a | Owner, registry, inbox (FIFO, sequence numbers and sweep), reply futures, effect registry, the preemptible region and the owner write check | none (not wired) | Unit-tested on its own. It provides the write check; R3b installs it. |
| R3b | Step 1: route each per-session entrypoint through the owner (`@routed`), with Stop, End and Shutdown preempting the launch regions; install the owner write check (observe-only) and shut the owners down with the daemon | operations on one session serialize | The risk PR. A same-session nested call runs its body inline in the current step, and the self-send guard (3.3) fails loudly on one sent from a task the step waits on. It runs the full R0 suite. Turn tasks a step starts run as the owner's effects. |
| R4 | State enum, `decide()` skeleton, transition table and exhaustive table tests | none | States are derived from the current fields. |
| R5a/b/c | Teardown family: Stop and End; Interrupt; Shutdown, drain and cold drain | per family | Subsumes the teardown fence, the stop flags and `pending_stop.reach`. |
| R6a/b | Prompt family: Submit and the write boundary; queued delivery and implicit resume | per family | Subsumes the admission epoch and `SendGate`. |
| R7 | Resume family: Resume, Resync, recreate, retire-then-launch | per family | S6a-2's hosted relaunch becomes this family's effect body (section 5). |
| R8a/b/c | Recovery and start: Inspect and the heartbeat pass; `RECOVERING` and `RECOVERING_CANCEL`; Start, remote attach, CodeSpace and container | per family | Subsumes `owned_passes` and the `queued_recovery` polling. |
| R9 | Handoff and runtime transfer, borrowed and maintenance-refresh status | per family | |
| R10+ | Deletion: turn_admission epochs, launch-lock call sites, stop flags, mixin bodies the owner replaced; the R2 assertion goes strict, and `LEGACY_ON_LOOP` is empty | deletion only | Several small PRs. |

Ordering notes:

- R0, R1 and R2 are independent and can be reviewed in parallel.
- R3b needs R0, so the change in concurrency is measured against the
  characterization suite.
- R5 comes before R6, because admission is defined by what teardown refuses.
- If a family doesn't fit in about 800 lines, split it by message, never by
  layer.

**Fallback.** If one family can't be split and can't be reviewed in increments,
that family alone gets a short-lived selector, removed in the next PR. The whole
migration never runs behind one.

**Test migration budget.** About 102 test files assign `.status` or `.client`
directly (about 477 sites, some on other objects), and about 58 touch private
lifecycle internals (`_prompt_task`, the lifecycle and turn-start locks,
`_stop_requested`, `_handoff_pending`, `turn_admission`). Each family PR moves
its own tests onto owner commands and test helpers, so no single PR carries the
whole migration.

## 5. How S6a-2 and S6b rebase

- **S6a-2 (hosted relaunch for resume, resync and recreate).** Its pure parts
  need no owner changes: `RelaunchRound`, the prepare step
  (`hosted_relaunch.prepare_relaunch`), `refuse_unhostable`, and
  `hosted_relaunch.relaunch_hosted` as a function that retires and then
  launches, given a `PreparedLaunch`. Preparation runs before the retirement
  and changes nothing the running launch depends on, so a refused preparation
  leaves the session's launch in place.
  - The behavioural part (Resume, Resync and recreate starting the hosted
    relaunch instead of the process path) integrates after R3b, on the
    serialized v1 handlers. Serialization removes the interleavings that would
    otherwise drive its review rounds.
  - R7 later moves the same function into the `RELAUNCHING` effect body.
  - Under the owner, the fence's `_retire_before_owned_spawn` collapses into
    "retire, then launch" inside one effect, and no reattach can run at the same
    time.
- **S6b (no process-owned path)** deletes the process-owned launch branch and
  makes any unhostable target a declared `FAILED` with a reason. It depends on
  S6a-2 and R3b, not on the full rewrite.
- **Decision on publication.** S6a-2's pure parts are published as their own
  no-behaviour-change PR once S6a-1 (#15750) merges. They aren't exposed to the
  interleaving class, and splitting them off shrinks the later integration PR.
  The behavioural part waits for R3b, and S6b waits for S6a-2 and R3b. Until
  then, the behavioural part stays an unpublished local branch, restacked onto
  each owner PR that touches the resume path.

## 6. Test strategy

- **Transition table.** Every (state, message) cell is declared. A table test
  builds each state, sends each message, and checks:
  - the next state, persist, effects and reply;
  - for refusing cells, that nothing was persisted, started or changed.
  
  Adding a state or message without declaring its cells fails the build.
- **Stale events.** Every event kind is delivered with a stale `launch_gen` or
  `turn_gen` in every state. Resource-bearing events must produce a reap or
  detach effect. The named case is: an effect finishes, its event is queued, and
  then a Stop is processed first.
- **Overtaking pairs.** Each pair from 3.3 is covered: Submit then Interrupt,
  Start then Stop, Submit then Stop, Resync then Stop, and Resume then End.
- **Queue behaviour per command.** Separate cells check that Interrupt clears
  the durable queue, Stop keeps it and End clears it. The Interrupt cells cover
  `ADMITTED` with `write_started` false, true and unknown, plus `TURN`,
  `ADOPTED_TURN`, `INTERRUPTING`, and `LAUNCHING` carrying an implicit resume's
  prompt. Each one checks that, after the Interrupt settles, no cleared prompt
  is delivered and a prompt queued after the Interrupt is.
- **Interrupt settlement races.**
  - `ADMITTED` with `write_started` true and its `PromptWritten` still queued:
    an Interrupt arrives, then another Submit before the cancel settles. The
    Submit is refused (direct) or queued (queued). The old cancel never cancels
    the new prompt, and the late `PromptWritten` is treated as stale.
  - The interrupted turn finishes before `CancelWritten` arrives. The session
    stays `INTERRUPTING` until the cancel write has finished, and only then
    admits the next prompt.
  - `TimerFired(interrupt_settle)` replies to the Interrupt but keeps admission
    closed until both settlement events have arrived.
- **Same-session nested calls (R0, before R3b).** Implicit resume, the handoff
  source's resume and stop, resync's nested resume, end-if-idle, the
  queued-prompt drain kick, the context-pressure handoff and the reattach
  "Resume" nudge are characterized as they run today. The pinned call-site
  inventory covers all of them. Implicit resume, the handoff source's resume
  and stop, end-if-idle, the drain kick and the context-pressure handoff also
  run as recorded flows, while resync's nested resume and the reattach nudge
  keep their existing outage and reattach tests. After R3b, each runs to
  completion as one owner step. Any enqueue from inside the running step,
  direct or from a child task the step awaits, fails loudly instead of
  deadlocking. The auto-handoff that a turn's settle schedules runs in its own
  task, so it stays an external caller.
- **The write boundary.** A Stop or Interrupt decided at each point around the
  send effect (before the check, between the check and the SDK enqueue, after
  the enqueue) leaves the prompt either unsent or cancelled, never sent after
  the stop.
- **Persist failure.** For every cell that persists, a refused or failed write
  publishes nothing. For multi-store steps, a failure between stores leaves only
  surplus obligations.
- **Interleaving scenarios (R0).** Each scenario pauses one operation at a named
  checkpoint and runs another. R0 covers a Submit while an Interrupt is fenced
  (prompts queued before the Interrupt are cleared, and one queued during it
  runs after the cancelled turn), a Submit while a Stop is fenced (queued, not
  sent, and kept) and a Stop during an implicit resume. The S6a-1 findings keep
  the regressions that landed with each fix. All of them hold under R3b's
  serialization and under each converted family.
- **Cancellation.** For each effect kind, cancel at each registered checkpoint,
  including cancelling owners during loop shutdown. Each committed step must be
  either completed or recorded as `cleanup_owed`.
- **Reply futures.** Each settles exactly once. A caller cancelled before
  dequeue withdraws its command, and an owner exit fails its queue.
- **Loop responsiveness.** When another process holds the index lease, an
  unrelated coroutine is delayed by no more than one tick. The runtime assertion
  fails any `_locked_index` call from a loop thread.
- Validation stays bounded: the owner package's tests, the R0 suite and the
  affected-file batch for each PR.

## 7. Operations

- **Observability.** Each owner exposes its state, inbox depth, in-flight
  effects (kind, generation and age), the latency of its last step and the age
  of its oldest unsettled reply. The diagnostics surface lists them.
- **Transition log.** A structured log entry per committed step: session, state
  before and after, message kind, sequence number and generations.
- **Stuck-owner detection.** The heartbeat flags an owner whose oldest reply or
  in-flight persist exceeds its bound. It reports the owner and doesn't kill it.
- **Scale.** Owners are lazy and retire when at rest (3.1). On load, sessions
  that were active are set to STOPPED (session_core.py, about 811-817), so they
  don't get owners until a command or an obligation arrives. Heartbeat fan-out
  is bounded by a concurrency limit.
- **Windows.** `CleanupUnconfirmed` stays distinct per platform: the job object
  and `taskkill /T` on Windows, the pinned process group on POSIX. The elevated
  relay child exits only on stdin EOF, so its detach and reap effects must close
  stdin explicitly.

## 8. Risks and mitigations

| Risk | Mitigation |
|---|---|
| R3b changes concurrency for every operation at once | R0 characterization first. The handler logic is unchanged; only the call structure changes (routed entrypoints whose bodies run inline when the caller is already the session's step). Stop, End and Shutdown preempt through the existing hardened cancellation cleanup. The step-latency and stuck-owner signals catch a slow handler blocking its session. |
| Head-of-line delay behind a contended persist | Bounded by the writer's per-transaction deadline. Only that session waits; the loop and other sessions don't. Queue depth and step latency are observable. |
| A long handler during step 1 blocks its session's queue | Only preemptible handlers run long, and Stop, End and Shutdown preempt them. Queued Submits on a busy session are refused or enqueued as they are today. |
| Re-entrancy deadlock (an operation on a session calling that same session) | Same-session nested calls run their bodies inline inside the current step (3.3, 4). A self-send guard keyed on the running step fails loudly on a missed site, including from a child task the step created. A step waiting on an earlier step's task is bounded, and the owner logs it when that task is waiting for the owner. |
| One owner's bug affects other sessions | One task per owner with no shared TaskGroup; the done-callback fails only that session. |
| Cross-process races during a zero-downtime cutover | Unchanged: the index compare-and-set and the cutover claims stay authoritative, and R1 keeps the file format. |
| Delay to Tier 1 (the remaining hosted slices) | S6a-2 integrates after R3b rather than R7. S6b depends only on S6a-2 and R3b. |
| Hidden callers that mutate session state directly | R2 funnels the writes, and its assertion (warn, then strict at R10) flags stray writers. |

## 9. Review and changes

An independent critique of revision 1 found that it would have reintroduced
several of the S6a-1 failure classes inside the new owner. Revision 2 changes:

- **Superseded events** that carry a live client or attachment become reap or
  detach effects, never drops. A per-turn generation is separate from the launch
  generation. (3.4)
- **The prompt write** happens inside the SDK call, so task cancellation can't
  stop it. A synchronous currentness check plus a write-once `write_started`
  flag replace the claim that the gate is no longer needed. An unknown flag
  means the cancel is written. (3.5)
- **The priority lane is gone.** One FIFO with sequence numbers, plus a sweep
  for Stop, End and Shutdown, so dependent commands can't be overtaken. (3.3)
- **Step order** is decide, persist, commit. A refused persist publishes
  nothing. Rules are stated for multi-store ordering and partial failure. (3.1,
  3.2)
- **The supervisor TaskGroup is gone.** Owners are separate tasks in a registry
  with a failure callback. Held cancellation exists only inside effects.
  Shutdown is a broadcast, then a bounded join. (3.1, 3.5)
- **Intent records:** `cleanup_owed` is written before the reap starts and
  cleared on confirmation. **Timers are events.** **Reply-future invariants**
  are stated. **Registry rules:** get-or-create and retirement. (3.1-3.4)
- **Missing flows** are added (implicit resume, handoff, runtime transfer, cold
  drain, CodeSpace and container ownership, remote ACP, native transport,
  `RECOVERING_CANCEL`), and the read-time status inputs are listed. (3.2, 3.7)
- **The index API** is a data-only `Txn`. The cleanup ledger is included. A
  runtime loop assertion replaces the static contract test. SQLite is deferred
  indefinitely. (3.6)
- **Migration** is a strangler: serialize first, then convert family by family,
  with no selector by default. (4)
- **S6a-2:** a narrower publication hold is recommended for decision, not acted
  on. (5)
- Observability, scale, the test-migration budget and Windows notes are added.
  (4, 7)

The first review of revision 2 found three problems, all of them corrected in
revision 3:

- **Interrupt now clears the queue.** Revision 2's Interrupt rows didn't clear
  the durable queue, but its settlement delivered the next queued prompt, so
  interrupting one prompt could immediately run the next queued one. That
  contradicts today's behaviour and `test_interrupt_clears_queue`. Every
  Interrupt that cancels or drops a prompt, including in `ADMITTED`, now clears
  the queue in its persist step, before any cancel is written. Stop still keeps
  the queue. Each command's queue behaviour is tested separately. (3.3, 3.8, 6)
- **A written or unknown prompt settles through `INTERRUPTING`.** An Interrupt
  in `ADMITTED` with `write_started` true or unknown now goes to `INTERRUPTING`,
  not `IDLE`. That state holds admission closed until both the cancel write and
  the interrupted turn have finished, so a late cancel can't hit a newly
  admitted prompt. Only a prompt that was definitely never written returns to
  `IDLE`. This is the same class as S6a-1 round 19, where a cancellation that
  skipped its fence during a transitional state let a cancelled prompt be sent.
  (3.2, 3.4, 3.5, 3.8, 6)
- **Separate entrypoints from owner-local calls.** Revision 2 said R3b leaves
  the handlers unchanged while the owner refuses commands from its own task. But
  implicit resume and the handoff source call `resume_session()` on their own
  session, so those flows would have been refused, or would have deadlocked
  without the guard. R3b now splits each per-session method into an external
  entrypoint and an owner-local `_handle_*` body, and same-session nested calls
  use the body inside the current step. The self-send guard is keyed on the
  running step. R0 characterizes every nested call site before R3b wires
  anything in. (3.3, 4, 6, 8)

Implementing R0 changed the characterization plan in two ways:

- **A pinned call-site inventory.** Instead of only running the nested flows, a
  test scans the package for calls between per-session methods and compares
  them with a classified list. R3b cannot then miss a same-session call that
  would wait behind its own inbox.
- **S6a-1 findings are not restated.** Each finding already has the regression
  that landed with its fix. R0 adds the checkpoint mechanism, and a later slice
  places a checkpoint where it needs to restate one.

Implementing R1 changed 3.6 in four ways:

- **Named operations instead of a generic `Txn`.** Each job names one of the
  store's existing compare-and-set methods with plain arguments, so the
  writer runs data, never code, without a new transaction language.
- **One writer per event loop, not per process.** A process-wide lock per
  store serializes two loops' writers and every synchronous caller before the
  file lease, which still excludes other processes.
- **The on-loop check warns in production and raises only in strict mode.**
  The test suite runs strict, so a new on-loop caller fails in CI, while
  existing call sites are listed until their family slices convert them.
- **The lock bound starts at submission.** With every loop's transactions on
  one serial writer, a job's wait in the queue would otherwise come before its
  lock timeout even started, and a held cancellation would keep a caller's
  deadline from bounding it. A job now carries its submission time: it is
  refused once its bound has passed, waits only for what remains, and is
  withdrawn if its caller is cancelled before it starts.

Implementing R3a changed 3.1, 3.3, 3.5 and 7 in these ways:

- **Steps are pluggable.** The owner runs a step function for each message,
  with hooks for "at rest" and for describing its state, and a message is a
  kind plus an opaque payload. R3b's step runs the routed method's body.
  `decide()`, the persist and commit stages, the state enum and typed payloads
  arrive with R4 and the family slices.
- **Failure is a callback.** An owner that exits through an exception calls
  `on_failure` inside its own task, then closes. Marking the session `FAILED`
  is the callback's job, which R3b supplies. An owner cancelled before its
  first step is closed by its task's done-callback. An effect outcome that
  can't become an event fails a live owner at once, even while a step runs:
  that step's reply fails with "owner failed" and the step is cancelled. After
  the owner has exited, or behind an earlier such failure, it is logged. A
  `CancelledError` raised by a synchronous callback (the converter, `at_rest`,
  `describe`, `on_failure`, `on_exit`) is that callback's own, never the
  owner's cancellation: a converter or `at_rest` raising one fails the owner as
  any other error would, and the other three are logged like their other
  errors.
- **No replacement beside a cancelled step.** An owner that exits while a step
  runs (failed, or cancelled) fails that step's reply at once and cancels the
  step, but leaves the registry only when the step has finished its cleanup.
  Until then the registry refuses the session's commands and events with the
  owner's exit reason, the snapshot still shows the step, and registry
  shutdown joins it within its one bound, including a cleanup that starts
  while shutdown waits (it rechecks after each completion).
- **Cancelled steps.** A cancelled command step settles its reply as
  cancelled, and the owner carries on. A cancelled event step fails the owner,
  because an event has no caller to report to.
- **Context.** Each owner runs in an empty context, so it inherits nothing from
  the caller that created it (a held launch lock, hydration). Each step runs in
  a copy carrying the step mark. `detached_context` clears that mark, so
  effects and detached tasks are outside the running step.
- **The self-send guard covers commands only.** A step may post an event to its
  own owner, because nothing waits for an event's reply.
- **A sweeping command can't be withdrawn.** Once Stop, End or Shutdown has
  swept the queue, cancelling its caller doesn't undo the sweep, so the command
  still runs.
- **After Shutdown** the owner refuses every later command with "shutting
  down" and exits once its effects have finished. The registry creates no new
  owner.
- **Preemption is a region.** A Start, Submit, Resync or Resume step marks the
  part that may be cancelled with `owner.preemptible()`. A Stop, End or
  Shutdown queued while the region runs cancels it, once: a step is never
  cancelled twice, by a later sweeping command, the owner's own cancellation
  or the owner's exit, so cleanup the first cancellation started inside the
  region finishes before the next step (or before a replacement owner). A
  cancellation already underway in the step's own task, such as its own
  `asyncio.timeout()` or `deadline_scope()` expiring, counts as that one
  cancellation: the owner issues none, and the step is treated as preempted. One queued before the region is
  entered makes it refuse to start. Either way the command is refused
  with "stopping". A step that outlives the cancellation (Python 3.11's
  `asyncio.wait_for` can absorb one) enters no further region, and its reply
  is still "stopping" if it then returns normally. Other command
  kinds, and code outside a region, are never cancelled.
- **The write check** (`owner_write_check`) admits a write from the running
  step, a task the step created, or the owner's effects. After the owner
  exits, it still admits the step the owner cancelled and that step's tasks
  until the step ends, so the step's cleanup can write and then release its
  resources; the registry starts no replacement owner until then. An exited
  owner's effects are refused, because nothing fences a replacement owner
  from them. Such a step also enters no further preemptible region. R3a
  provides the check, and R3b installs it in place of R2's loop-thread check.
- **The oldest unsettled reply** includes the running step's command, so a
  step wedged with nothing queued behind it still shows its age. (7)
- **Deferred to R3b:** logging a step that reaches its bound while the inbox
  holds a command from the task it's waiting on (3.3). R3b does this.

Implementing R3b changed 3.3, 4, 6 and 10 in these ways:

- **A decorator instead of `_handle_*` bodies.** `@routed(kind)` wraps each
  per-session entrypoint: start, submit (and the admission half of
  submit-or-queue), interrupt, stop, end-if-idle, end, resync, resume and
  handoff. A call sends a command whose payload is the method's body and
  awaits the reply; the step runs the body in a copy of the caller's context.
  The body runs inline instead, as part of the caller, when the caller is
  already that session's step, which covers implicit resume and the handoff
  source's own resume and stop without a second method per operation. It also
  runs inline when the caller holds the session's lifecycle or turn-start lock:
  that caller is an entrypoint not routed yet (a heartbeat or recovery pass),
  and a step queued behind it would wait for a lock it holds. `start_session`
  is keyed by the id it will register (`creation_session_id`, or a fresh one
  passed to the body).
- **A forwarded cancellation instead of a shield.** A caller cancelled while
  its command runs cancels the step, through the owner's cancel-once guard,
  and waits for the step's cleanup, as if it had run the body itself. The
  caller's `CancelledError` keeps the cause the cleanup chained to it. A step
  that absorbs the cancellation and returns still delivers its result, unless
  a sweep preempted it. A caller cancelled before its command starts
  withdraws it, as in 3.3.
- **Refusals keep the routes' status codes.** A command a Stop or End
  superseded or preempted fails with `OperationStopped`, a
  `TeardownRacedError`, so routes still answer 409. A refused Submit keeps the
  wording clients parse as a proven refusal ("Session X is stopping, not
  idle"). A command sent after shutdown began fails with
  `DaemonDrainingError`. A Submit or resume that a Stop preempts while it
  launches now fails with `OperationStopped` at once, where it used to wait
  for the launch and then fail with `ColdRecoveryStoppedError` (10.3).
- **A Stop is recorded when it is sent.** The Stop's refusals (unknown
  session, active background tasks, the exact and automatic-reap checks) and
  an explicit stop's durable stop request (`request_cold_recovery_stop`,
  which disables background recovery) run in the caller, before the Stop waits for its turn;
  only its teardown is a step (`route()`). A Stop queued behind a step that
  can't be preempted, such as a Start still allocating its workspace, is
  therefore already recorded: recovery admission refuses as before routing,
  and a bridge that exits while the Stop waits leaves the operator's stop on
  record rather than a session a successor bridge would recover. The Start's
  first launch region after the allocation then refuses, and its reaped
  process leaves the session stopped with its workspace allocated and no ACP
  session. Neither a resume nor a recreate is admitted from that state (the
  allocation fence can't prove no native launch began), where before routing
  the Start finished and the Stop stopped a resumable session. A new start
  is needed. Busy and
  unknown-session refusals stay immediate. A Stop refused by shutdown
  (`DaemonDrainingError`) after it was sent has already recorded its stop
  request, which is the operator's intent. An exact stop's 10 s deadline
  also bounds its wait for an earlier step, as it bounded the wait for that
  step's locks before: one still queued at the deadline is withdrawn and
  refused with `native_stop_lifecycle_busy`, with nothing recorded. Once its
  step starts, the deadline bounds only its lock waits, as before.
- **A gone session ends a queued Stop or End.** A Stop or End whose session an
  earlier command removed, or replaced with a new entry, before its step ran
  returns without effect, as the unrouted methods did when their identity
  recheck under the session lock failed.
- **Handoff is swept.** A Handoff queued behind a Stop or End is superseded.
  A Stop that arrives while the handoff's successor is spawning waits for it
  (the spawn is not a region), so the successor is left live and the Stop
  stops it.
- **The drain kick follows the admission step.** Submit-or-queue's admission
  (queueing the row, or sending the prompt) is one Submit step, and the kick
  that drains the queue, with its resume, runs after that step as a separate
  command, not inside it. A Stop that refuses the kick's resume can't undo the
  queued row.
- **Submit-or-queue goes behind a Stop.** A prompt submitted with
  submit-or-queue while a Stop or End is running or queued, or whose admission
  one refuses, is queued as a separate Submit step after it, which records the
  row and leaves delivery to the heartbeat. It never resumes the session the
  Stop stopped. A plain `submit_prompt` sent behind a Stop waits for it and
  then auto-resumes the session, as a Submit sent after a Stop did before.
- **End-if-idle is its own command kind** (`END_IF_IDLE`). It isn't swept and
  sweeps nothing, so a queued Start or Submit runs before it and keeps the
  session busy.
- **An Interrupt runs beside a launch.** A Start, Submit, Resync, Resume or
  Handoff step can hold the session for a whole launch, including an implicit
  resume. An Interrupt sent while such a step runs, with nothing queued behind
  it, runs its body at once beside the step, as before routing, instead of
  waiting out the launch. Its teardown fence refuses the admission under way,
  so that prompt is refused unwritten (or queued, for submit-or-queue), the
  queue is kept, and the launch continues: the LAUNCHING row of 3.8 as it
  behaves today. With a command queued behind the step, the Interrupt queues
  in order, so it never overtakes a Submit it may target. The bypass ends
  when R6 makes the launch an effect and the Interrupt a step.
- **An End of a remote ACP session runs beside its reconnect.** A remote ACP
  session never owns a Session Host launch, and its reconnect holds the
  session across the old client's shutdown, which a Stop or End can't
  preempt. As before routing (`end_lock_scope`), an End sent while that
  reconnect runs, with nothing queued behind it, runs at once beside it; the
  reconnect then fails as ended or superseded and starts nothing. Other
  targets' Ends queue (or preempt a region) as usual.
- **Regions.** Each preemptible launch await in a routed body is wrapped in
  `preempting()`: the hosting policy reads, the recovery admission, the
  hosted-turn probes, and the connector calls of start and resume. Nothing
  else awaits between a connector's return and the end of its region, so a
  preemption lands either inside the connector, whose cleanup is S6a-1's held
  rollback, or after it. A coroutine refused before it ran is closed.
- **`deadline_scope()`, never `asyncio.wait_for`, inside a region.** On
  Python 3.11, `asyncio.wait_for` runs its awaitable as a child task. If its
  timeout has already cancelled that child, and a Stop then cancels the step
  while the child is still cleaning up, the step ends and the child keeps
  cleaning up beside the next step: the owner can't see a cancellation pending
  on a child. Every await bounded inside a region in the routed handlers uses
  `bounded()` (`deadline_scope()` in the current task). A source-scan test
  fails if a routed module calls `asyncio.wait_for`. Library code the regions
  reach (transport probes, CodeSpace and container transports, the endpoints)
  still uses `wait_for`; it keeps no session state across its own timeout, so
  a child it leaves cleaning up doesn't touch the session.
- **Turn tasks are effects.** A turn task started by a step, or by one of the
  owner's effects, runs as an effect of the owner in a detached context, so
  the owner doesn't retire while the turn runs and the write check admits the
  turn's writes. It no longer inherits the step's launch locks.
- **The expired-wait log.** The interrupt and stop steps' bounded waits on the
  turn task log a warning when the bound expires while the turn task has a
  command queued behind the step (3.3). Those waits stay bounded; turning the
  turn task's same-session calls into posts is left to the family slices.
- **The write check observes.** Heartbeat, startup reattach, cold recovery
  and the commands run beside a step still write session state outside any
  owner. The bridge therefore installs
  the owner write check in observe mode: R2's loop-thread check still decides,
  and each write the owner check would flag is logged once per reason and
  call site at debug level, to list the writers the family slices convert.
  The check also admits the tasks an effect created and the steps of other
  owners a step waits on.
- **Shutdown.** After the drain, the daemon shuts every owner down within
  10 s and logs any still running, before the index writer and the roster
  cache stop.
- **`on_failure` logs.** An owner failure is an owner bug. The callback logs
  it and doesn't mark the session `FAILED`, so the session's existing recovery
  still applies.

## 10. Decisions on the open questions

1. **`ADOPTED_TURN` stays a separate state** rather than `TURN` with an
   `adopted` attribute, so "unknown counts as live" stays explicit in the table.
2. **Merging `queued_recovery` and `pending_stop` into one owner obligation
   record is deferred** until after R8, so storage doesn't change during the
   migration.
3. **R3b preempts the admission wait**, the simpler option, and implements it
   (9). R0's
   characterization found nothing that depends on letting a Submit that is
   already past admission finish first. A Stop that arrives while a Submit's
   implicit resume is launching records a durable stop request, fences
   admission and waits for the launch today. When the launch returns, the
   resume's recovery admission sees the request and refuses the Submit
   (`ColdRecoveryStoppedError`). The prompt is never sent, and the Stop then
   wins and leaves the session `STOPPED`. Preempting gives callers the same
   outcome without the wait, and relies on the launch's cancellation-safe
   cleanup.
