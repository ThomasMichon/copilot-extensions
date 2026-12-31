# State-Machine Coordination (`agent-bridge` & `agent-dispatch` `core_v2`)

Prescriptive design pattern for the coordination state machines across
`plugins/agent-bridge/src/agent_bridge/core_v2/` and
`plugins/agent-dispatch/src/agent_dispatch/core_v2/`.

- **Serves visions:** [`visions/plugins/agent-bridge/README.md`](../../visions/plugins/agent-bridge/README.md) ·
  [`visions/plugins/agent-dispatch/README.md`](../../visions/plugins/agent-dispatch/README.md) ·
  [`visions/agent-fabric/README.md`](../../visions/agent-fabric/README.md)
- **Enforced by:** `tools/check-state-machine-boundaries.py` (wired into
  `tools/run-source-ast-guards.py` and verified on both PR CI and `dev -> main`
  promotion via `tools/promotion_unit_tests/test_state_machine_boundaries.py`).

---

## Problem

Coordination across a task queue (`agent-dispatch`), a session coordinator
(`agent-bridge`), and a target-side Copilot Driver (`SessionHost` / ACP) spans
independent processes and transports with no cross-boundary transaction. Ad-hoc
fixes that bolt flags, caches, or distributed "positive-proof" custody layers
onto each side inevitably produce split-brain failures:

- Equating foreground turn-idle (`status == "idle"`) with parkability kills
  sessions that still own active sub-agents, attached background shells, native
  schedules, status subscriptions, or unsettled adopted turns.
- Direct state mutations outside the single state owner skip transition guards,
  leave leases/inboxes out of sync, or clobber durable `RUNNING` state during
  startup reattach.
- Forced stops on speculative auto-suspend bypass atomic quiescence checks and
  destroy live work during a status-poll-to-stop race.
- Re-introducing retired custody/fencing layers (`spawn_reservation_machine`,
  `supervisor_startup_fence`, `bridge_native_settlement`, `acquisition_receipts`)
  recreates overlapping authority and permanent fail-closed lockouts.

---

## Standard Architecture

### 1. Three Independent Machines, Explicit Coupling

Each layer owns one durable state domain and communicates over explicit,
idempotent contracts rather than shared mutable internals:

1. **Bridge `SessionActor` (`plugins/agent-bridge/src/agent_bridge/core_v2/`):**
   - Single-owner four-state actor per logical session:
     `IDLE`, `RUNNING`, `DISCONNECTED`, `STOPPED`.
   - **Single-owner mutation rule:** only `actor.py` and `actor_lifecycle.py`
     assign `SessionActor._state`. Facades, routes, and compatibility bridges
     drive transitions through actor methods.
   - **Idempotency & ordering:** caller-supplied `(session_id, dedup_key)`
     converges duplicate/concurrent calls via `AsyncOperationCoordinator` and
     rejects payload mismatches; distinct prompts serialize FIFO; `stop`,
     `detach`, and `reattach` stay idempotent.
   - **Live rediscovery:** transport drops or daemon restarts transition to
     `DISCONNECTED` and recover through `RegistrationReconciler` reading durable
     target registration files and reattaching with `last_acked` — never remote
     proof-of-death censuses. Stopped CodeSpaces are never woken by passive
     reconciliation.

2. **Dispatch `TaskStoreV2` & `SupervisorV2` (`plugins/agent-dispatch/src/agent_dispatch/core_v2/`):**
   - Explicit SQLite lifecycle:
     `proposed`, `queued`, `claimed`, `started`, `suspended`, `submitted`,
     `completed`, `abandoned`, `dead_letter`.
   - **Single-owner status mutation rule:** only the `TaskStoreV2` store layer
     (`store.py`, `store_lifecycle.py`, `store_rounds.py`,
     `store_attachments.py`, `store_reclaim.py`, `dead_letter_recovery.py`,
     `bridge_sync.py`) issues SQL `UPDATE tasks SET ... status = ...`.
     Supervisors, lane runners, admission checks, and adapters transition task
     state exclusively through `TaskStoreV2` methods.
   - **Active-work dedup vs. request idempotency:** active-work deduplication
     on `(repo, dedup_key)` covers `ACTIVE_DEDUP_STATUSES` and releases upon
     terminal completion so recurring tasks reuse keys, kept strictly separate
     from bounded `request_id` idempotency.
   - **Pre-admission vs. post-admission separation:** `BridgePreAdmissionError`
     indicates Bridge rejected or never received creation before spawning and
     releases the task cleanly without recording a phantom attachment.
   - **Bounded self-healing:** newer siblings supersede older `dead_letter`
     tasks, and stalled relevance closeouts re-deliver within bounded attempts.

3. **Strict Cross-Plugin Boundary:**
   - `agent-dispatch/core_v2` communicates with `agent-bridge` exclusively over
     the `KeyedBridgeClient` HTTP contract (`bridge_adapter.py`) — never by
     importing `agent_bridge` Python internals.
   - `agent-bridge/core_v2` never imports `agent_dispatch` internals.
   - Neither `core_v2` package imports retired legacy custody/fencing modules.

---

### 2. Turn-Idle vs. Quiescence (`quiescent` / `busy_reasons`)

Foreground turn state (`status == "idle"`) means only that no foreground prompt
turn is currently executing. It is **never** sufficient to park or idle-reap a
session.

Bridge computes and exposes two orthogonal fields on session status:
- `status`: foreground turn state (`starting`, `running`, `idle`, `stopping`,
  `stopped`, `ended`, `failed`).
- `quiescent: bool` and `busy_reasons: list[str]`: `quiescent` is `True` **if
  and only if** `status == "idle"`, `stopping` is `False`, liveness is not
  `disconnected`, no foreground prompt is in flight, no out-of-turn
  continuation or pending tool call is active, and every async obligation class
  is absent:
  1. `reattach_pending` (pre-reattach startup fence before `reattach_session_hosts()` completes)
  2. `adopted_turn` (surviving Host not yet confirmed `turn_in_flight=False` with `turn_tracking_reliable=True`)
  3. `active_background_tasks` (in-process sub-agents)
  4. `active_background_shells` (attached async shells where `detach != true`)
  5. `active_schedules` (native recurring or self-paced scheduled prompts)
  6. `active_subscriptions` (durable Bridge status subscriptions watching peers)
  7. `pending_queue` (queued inbound prompts / managed messages / pending-receipt turns)
  8. `pending_interaction` (outstanding `ask_user` / permission waiters)
  9. `pending_tools` / `out_of_turn_continuation` / in-flight foreground prompt / `disconnected` liveness (active ACP tool calls, continuation turns, or disconnected session transport tracked by `evaluate_session_quiescence()`)

#### Startup Reattach & Non-Clobbering Durability

1. Before opening HTTP serving, Bridge marks persisted recoverable sessions
   `reattach_pending=True` (`quiescent=False`) until startup reattach either
   adopts the surviving Host into `adopted_turn=True` (with zero `idle` gap) or
   confirms the Host is absent.
2. Adopting a surviving Host never overwrites a durable `RUNNING` session row
   with `IDLE` while the adopted turn remains unsettled; durable state returns
   to `IDLE` only after explicit Host confirmation (`turn_in_flight=False` and
   `turn_tracking_reliable=True`) or an explicit stop/interrupt.

#### Conditional-Park Coupling (`SupervisorV2` <-> `Bridge`)

- `auto_suspend_on_idle` gates strictly on `status.is_quiescent_for_suspend`,
  never on `status == "idle"` alone.
- `HttpKeyedBridgeClient.park_session()` always issues a non-forced stop
  (`force=false&reap_host=true`, plus `&if_quiescent=true` when requested) —
  never `force=true`.
- Bridge enforces `if_quiescent=true` atomically under the session's turn lock,
  returning HTTP `409 Conflict` (`SessionBusyError`) if any turn or obligation
  became active after the poll.
- On `BridgeSessionBusyError` (`409`) during `idle_turn` parking or suspended
  attachment reconciliation, Dispatch restores the task to `STARTED`
  (`SELF_RECOVERING`) so live work is never stranded in `SUSPENDED`.

---

### 3. State-Gated Sends & Queued Resume-While-Stopping

- Sending a prompt to a `stopped` or `stopping` session is rejected explicitly
  (`BridgeSessionResumeRequiredError`) rather than silently spawning a duplicate
  session or dropping the prompt.
- Resuming a session while a stop is in flight queues deterministically behind
  stop settlement (`BridgeSessionResumePendingError`) rather than racing
  teardown or corrupting actor state.

---

## Verification & Structural Guards

| Check | Enforcement Point | What It Prevents |
|---|---|---|
| `tools/check-state-machine-boundaries.py` | Required PR CI (`run-source-ast-guards.py`) & `dev -> main` release gate (`tools/promotion_unit_tests/test_state_machine_boundaries.py`) | Illegal `._state` writes outside `SessionActor`, raw or dynamically assembled `UPDATE tasks SET` status mutations outside `TaskStoreV2`, `force=true` on `park_session`, missing or inverted `if_quiescent` / `BridgeSessionBusyError` -> `restore_suspended_to_started` handling on parking paths, cross-plugin internal imports, and retired custody/fencing back-imports |
| Behavioral `core_v2` test suites (`plugins/agent-bridge/tests/test_core_v2_*.py`, `plugins/agent-dispatch/tests/test_core_v2_*.py`, and any promotion-packet behavioral tests under `tools/promotion_unit_tests/`) | Plugin test runs and promotion unit packet (`validate-and-promote.yml` `source-units` for suites admitted to `tools/promotion_unit_tests/`) | Behavioral regressions in Bridge 4-state transitions, quiescence obligation classes, Dispatch lifecycle/dedup/reclaim/self-healing, and Bridge<->Dispatch coupling |
