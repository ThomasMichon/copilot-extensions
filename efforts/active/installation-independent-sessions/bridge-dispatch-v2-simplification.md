# Conceptual v2 Simplification: Copilot Driver, `agent-bridge`, and `agent-dispatch`

Back to the [canonical effort](README.md).

- **Status:** Active design note (supersedes remaining unimplemented slices of [far-side-session-host-v2.md](far-side-session-host-v2.md) and [session-owner.md](session-owner.md))
- **Governing visions:** [`visions/plugins/agent-remote-driver/README.md`](../../../visions/plugins/agent-remote-driver/README.md), [`visions/plugins/agent-bridge/README.md`](../../../visions/plugins/agent-bridge/README.md), [`visions/plugins/agent-dispatch/README.md`](../../../visions/plugins/agent-dispatch/README.md), [`visions/session-hosting/README.md`](../../../visions/session-hosting/README.md)
- **Governing invariant:** *Distributed operations rely on deduplication keys and duplicate tolerance, not cross-network atomicity* (`docs/patterns/README.md`)

## 1. Why simplify now

Iterative waves of custody, fencing, and distributed positive-proof additions produced large, overlapping internal state machines across both coordination plugins:

| Component | Checked-in Python source | Docs | Role |
|---|---:|---:|---|
| **`agent-remote-driver` (`libs/copilot-driver-core` + plugin)** | 66 files / ~13.5k LOC | — | Minimal execution substrate: mux, SessionHost/ACP broker, target registration files |
| **`agent-bridge`** | 575 files / 148.7k LOC | 38 files (13.6k) | Coordination daemon, CLI, HTTP API; ~58k LOC across 211 files in session lifecycle, hosting, and custody |
| **`agent-dispatch`** | 517 files / 150.2k LOC | 42 files (12.9k) | Task queue, coordinator, supervisor, registrar; `queue*` (24.8k), `supervisor*` (13.5k), `coordinator*` (8.7k) |

Five structural problems make adding or changing behavior brittle:

1. **Duplicate proof/custody stacks on both sides of the bridge/dispatch boundary.** `agent-dispatch` built startup fencing, spawn reservations, pool publication custody, relinquishment closeout, and acquisition receipts while `agent-bridge` built parallel acquisition, creation, retained settlement, native send settlement, launch fences, and 8 separate prompt `POST` endpoints in `routes/prompts.py`.
2. **Parallel execution paths inside `agent-bridge`.** Process-owned ACP execution and detached Session Host execution still run separate launch, liveness, stop, and recovery code paths, alongside far-side v1 vs. v2 compatibility stacks.
3. **Shared mutable state across a 15-mixin `SessionManager`.** `routes/` only consumes ~22 methods on `SessionManager` (with minor direct reads of `_sessions` and `db`), yet 15 mixins mutate shared session state under overlapping locks across 92+ session/host modules.
4. **Scattered registration-file rediscovery.** Launch, registration parsing, host index, transport connectivity, and reconnect policy are spread across 42 `session_host/` files instead of one unified reconciler loop.
5. **Protocol history baked into SQLite schemas.** Both `agent-bridge` (`db_schema.py`, 972 LOC) and `agent-dispatch` (`queue_schema_migrations.py`) carry dozens of custody, fence, and receipt tables accumulated across iterations.

## 2. Four-way ownership boundary (zero duplication)

All changes fit **strictly inside the existing app, slot, CLI, HTTP, and MCP moulds**. No new app name or installation slot is introduced; external callers and skills continue invoking `agent-bridge` and `agent-dispatch` unchanged.

1. **Copilot Driver (`agent-remote-driver` / `libs/copilot-driver-core` — standalone service & redistributable):**
   - Owns all target-side execution mechanics: **mux** (headed interactive wrapping), **SessionHost/ACP** (common ACP-compatible broker endpoint for headed and headless sessions), durable target **registration files**, and process survival across caller or SSH disconnects.
   - Deployed/hoisted onto local machines, containers, CodeSpaces, or SSH targets without requiring `agent-bridge` or `agent-worktrees` on the target.
2. **`agent-bridge` (coordination client & daemon — keeps existing app/slot/CLI/HTTP mould):**
   - Deploys/hoists the Copilot Driver onto targets as needed and communicates with its SessionHost/ACP endpoint over local or tunneled transports (Local, Container, CodeSpace, Mesh SSH).
   - Owns session coordination, `(session_id, dedup_key)` operation idempotency, cursor-stable event replay, and live registration-file rediscovery + reconnect.
   - Does **not** own a parallel process-owned Copilot launcher, mux wrapper, or remote proof-of-death census.
3. **`agent-worktrees` (ground layer):**
   - Owns worktree/workspace allocation, durable claims, and removal safety.
4. **`agent-dispatch` (delegation layer — keeps existing app/slot/CLI/HTTP/MCP mould):**
   - Owns SQLite tasks (active-work deduplication on `(repo, dedup_key)` kept distinct from request idempotency so recurring tasks can reuse a key after completion), local atomic claims/leases, event history, and card/steer inboxes.
   - Calls `agent-bridge` with the task's stable `dedup_key` and delegates workspace safety/cleanup to `agent-worktrees`, rather than duplicating session liveness probes or workspace custody.

## 3. Conceptual internal v2: `agent-bridge`

Lives inside `plugins/agent-bridge/src/agent_bridge/core_v2/` behind the existing ~22-method `SessionManager` seam and existing HTTP/CLI surface:

- **Minimal durable tables:**
  - `sessions`: bridge session ID, target/venue, current Driver registration reference, desired state, observed state, timestamps.
  - `v2_operations`: unique `(session_id, dedup_key)`, command kind, payload hash, status (`pending` / `succeeded` / `failed`), serialized result, timestamps. Retries with the same key return the prior or in-progress outcome; a different payload on an existing key is rejected.
  - `events`: existing append-only cursor-indexed event log for replay.
- **Core modules (~3–5k LOC total target):**
  1. `operations.py`: atomic SQLite `OperationStore` for caller-supplied `dedup_key` idempotency and duplicate-request convergence.
  2. `transports.py`: one narrow `VenueTransport` interface (`list_registrations`, `ensure_driver_and_launch`, `open_tunnel`, `stop`) implemented for Local, Container, CodeSpace (preserving no-wake policy for stopped CodeSpaces), and Mesh SSH.
  3. `reconciler.py`: single `RegistrationReconciler` loop. When SSH drops or the bridge restarts, the target's Driver SessionHost keeps running; the reconciler reads target registration files via `VenueTransport.list_registrations()`, refreshes the reachable endpoint, reopens the tunnel if permitted, and reattaches to SessionHost/ACP with the `last_acked` cursor.
  4. `actor.py`: one per-session `SessionActor` with four states (`IDLE`, `RUNNING`, `DISCONNECTED`, `STOPPED`) driving SessionHost/ACP, serializing distinct prompts FIFO, deduplicating matching keys, and keeping `stop` / `end` / `reattach` idempotent.
  5. `facade.py`: adapts the ~22-method `SessionManager` interface onto `core_v2`, while legacy redundant endpoints (such as the extra `routes/prompts.py` send/receipt/settlement variants) become thin compatibility adapters over the single keyed command/read model.

## 4. Conceptual internal v2: `agent-dispatch`

Follows once `agent-bridge` exposes keyed idempotent session operations and registration-file rediscovery, staying inside `agent-dispatch`'s existing CLI/HTTP/MCP mould:

- **Minimal SQLite core:** `tasks(id, repo, dedup_key, status, payload, result, target, owner, lease_until)` with active-work deduplication (releasing `dedup_key` after terminal/unverified completion for recurring tasks, separate from bounded request-idempotency records and compatible with retained histories that already contain reused keys), `task_events`, `task_inbox` (card/steer), and `task_attachments(task_id, bridge_session_id, worktree_id)`.
- **Minimal coordinator + supervisor (~5–9k LOC core target):** local atomic SQLite claim/status transitions; supervisor polls eligible tasks, calls `agent-bridge` with the task's stable `dedup_key`, stores the returned bridge/worktree references, and reconciles via `agent-bridge` and `agent-worktrees`.
- **Deletion candidates after cutover:** startup fencing (`supervisor_startup_fence`, `spawn_reservation_machine`), duplicate bridge settlement/receipts (`bridge_native_settlement`, `acquisition_receipts`), duplicate workspace relinquishment closeout, and forwarding-only micro-modules.

## 5. Phased implementation order

1. **V2-1 (`agent-bridge`):** Add `core_v2/operations.py` (`v2_operations` table + `OperationStore`) with focused unit tests for matching-key replay, concurrent duplicates, and payload-mismatch rejection.
2. **V2-2 (`agent-bridge`):** Add `core_v2/transports.py` + `core_v2/reconciler.py` (single registration-file rediscovery and reconnect loop over Copilot Driver SessionHost/ACP across Local, Container, CodeSpace, and Mesh SSH).
3. **V2-3 (`agent-bridge`):** Add `core_v2/actor.py` + `facade.py` behind the existing `SessionManager` seam, converging process-owned and SessionHost paths onto Copilot Driver SessionHost/ACP.
4. **V2-4 (`agent-bridge`):** Live end-to-end verification (real SSH drop + registration-file rediscovery + reconnect + bridge restart) and flip the internal launch default to `core_v2`, while keeping read/attach/stop/rollback handling for existing v1/process-owned sessions and durable records intact per `session-contract-survives-default-changes`.
5. **V2-5 (`agent-bridge` retirement):** Only after the upgrade/rollback window closes and legacy-state migration/drain validation passes, delete the legacy custody, fence, far-side v1, and process-owned handlers and obsolete schema validators.
6. **V2-6 (`agent-dispatch`):** Simplify coordinator/supervisor internals onto `agent-bridge`'s keyed idempotent API and `agent-worktrees` cleanup authority (preserving recurring-task key release and retained histories), then retire redundant dispatch fencing/custody modules.

## 6. Validation Plan

- **Idempotency & duplicate tolerance:** focused unit tests proving duplicate and concurrent `create`/`ensure`, `submit`, and `stop` calls carrying the same `dedup_key` converge on one outcome, conflicting payloads for an existing key fail explicitly, and distinct concurrent prompts queue FIFO.
- **Recurring-task key reuse & retained history migration (`agent-dispatch`):** automated tests confirming live-work deduplication stays distinct from request idempotency, completed/unverified tasks release `dedup_key` for recurring runs, and existing SQLite databases with historical reused keys migrate without rejecting rows.
- **SSH drop & bridge restart survival (live + automated):** automated subprocess/transport tests plus a live integration run where a Copilot Driver SessionHost is launched on a remote target, the SSH connection is severed mid-session (and separately the bridge daemon is restarted), and `agent-bridge` rediscovers the running SessionHost from target registration files, reconnects with `last_acked`, and continues managing the session without duplicating or killing it.
- **Legacy-session preservation & rollback (`agent-bridge`):** automated upgrade/rollback tests proving existing v1 and process-owned sessions and their durable records remain readable, stoppable, and recoverable across the default flip and supported rollback before any legacy handler is retired.
- **Venue policy preservation:** automated tests confirming stopped CodeSpaces are not woken merely by passive reconciliation, and local kill paths retain PID-identity checks.
- **Interface compatibility:** existing `agent-bridge` and `agent-dispatch` CLI/HTTP/MCP contract suites remain green throughout cutover without requiring any caller or skill to change app names, slots, or command invocations.
