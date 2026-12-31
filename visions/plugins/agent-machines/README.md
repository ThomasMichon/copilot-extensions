# Machine State and Maintenance (`agent-machines`) - Vision

- **Subject:** Declarative machine-state reconciliation, footprint and
  config-evolution doctoring, and the carrier-backed per-machine mechanical
  maintenance queue
- **Scope:** leaf (plugin vision; sibling of [Machine Fleet](../../machine-fleet/README.md))
- **Status:** Active
- **Last revised:** 2026-12-16
- **Reality docs:** [`plugins/agent-machines/README.md`](../../../plugins/agent-machines/README.md) ·
  [`plugins/agent-machines/docs/architecture.md`](../../../plugins/agent-machines/docs/architecture.md) ·
  [`docs/footprint-migration.md`](../../../docs/footprint-migration.md)

## Purpose & Intent

A user's fleet of machines should converge cleanly to declared state, recover
gracefully as footprint and configuration conventions evolve, and accept
mechanical host repairs from fleet agents without forcing the operator to
copy-paste ad-hoc scripts across terminals. `agent-machines` owns declarative
machine-state reconciliation, report-first footprint/config doctoring, and a
simple per-machine maintenance queue carried over an optional
[user-state carrier](../../user-state-carriers/README.md).

Mechanical maintenance handles host-local operations — diagnostics, one-time
repairs, worktree doctoring, footprint cleanup, and local config fixes — while
source-control orchestration (commits, pull requests, and review loops) remains
with repository agents and sweeps.

## Concepts & Components

- **Requirement packages:** Declarative, repository-owned machine-state
  definitions reconciled onto the local host through `restore-machinestate`.
- **Footprint & config-evolution doctor:** A versioned, idempotent rule engine
  that inspects both local-machine footprints and registered harness-repository
  configurations, classifying each finding by its repair authority (`safe-auto`,
  `pr-codemod`, or `operator-ceremony` / queued maintenance).
- **Per-machine maintenance queue:** A carrier-backed, per-machine folder of
  self-contained mechanical task bundles (scripts, supporting files, and an
  integrity manifest committed last) paired with write-once outcome receipts.
- **Pluggable sync carrier:** Any explicitly configured synchronization folder
  (such as OneDrive on desktop fleets, or another user-owned sync carrier) that
  replicates pending bundles and completed receipts without becoming an
  autonomous execution trigger or control plane.
- **Authorized runner (`maintain`):** A single obvious machine command
  (`agent-machines maintain` or `<repo> machines maintain`) that verifies
  queued bundles, executes approved items, records durable receipts, and clears
  completed tasks from the pending queue.

## Features

### declarative-machine-state-reconciliation

Discover declared machine-state requirement packages from adopted repositories
and reconcile machine-global settings and opted-in host modules reproducibly,
with read-only preview (`plan` / `validate`) separate from confirmed mutation.

### footprint-and-config-evolution-doctor

Provide one report-first doctor contract that reconciles multiple evolutions of
config and installation paths across two distinct planes:

- **Local-machine footprint plane:** Detect split or legacy registries, retired
  fatal environment or port pins, stale or disabled legacy OS service/autostart
  registrations, broken cross-app command doors, and unpopulated new-root
  protected caches alongside legacy caches. Apply only safe mechanical repairs
  automatically when requested; surface credential ceremonies and destructive
  cleanups explicitly rather than silently copying encrypted caches or
  triggering unattended unlocks.
- **Harness-repository configuration plane:** Detect deprecated configuration
  paths, retired keys, legacy runtime path references, and stale contract pins
  across registered repositories so maintainer agents can auto-detect drift,
  apply deterministic codemods in isolated worktrees, validate, and land fixes
  through ordinary reviewed pull requests.

### per-machine-mechanical-maintenance-queue

Allow agents anywhere in a fleet to author and enqueue self-contained
mechanical maintenance tasks for a target machine (diagnostics, one-time
repairs, worktree doctoring, local config modernization) on an optional
synchronized carrier such as OneDrive:

- Each queued task is a write-once bundle whose integrity manifest (hashing the
  entrypoint and supporting files, with target machine, platform, elevation
  requirement, optional precondition, and expiry) is written last so half-synced
  bundles are never executed.
- Running `maintain` on the target machine serializes execution locally,
  validates bundle integrity, checks for an existing terminal receipt or
  in-progress/interrupted local state (reconciling unknown outcomes rather than
  blindly replaying), executes approved tasks, records a write-once outcome
  receipt (exit status, bounded log, and optional structured result data), and
  clears the bundle from the pending queue only after receipt confirmation.
- Authoring agents later inspect receipts to confirm execution, success, or
  failure without manual copy-paste round trips.

### authorized-execution-and-console-reliability

Agents must not be mandated to reject an operator's request to run maintenance:
when an operator has granted authority for the maintenance action, an agent may
invoke `maintain` directly within that authorization. At the same time,
guidance and UX make clear that **the operator running `maintain` directly in
an interactive console is the most reliable path** whenever UAC elevation
prompts, interactive authentication/vault ceremonies, or other console-bound
interactions are involved.

## Behaviors

- **Inert until explicitly invoked:** Synchronized maintenance bundles never
  execute automatically on file arrival or in an unconsented background loop.
- **Conflict-free replication & serialized local execution:** Bundles and
  receipts are write-once artifacts authored by distinct owners (producer writes
  bundle; target machine writes receipt and clears pending), preventing
  sync-conflict duplicates; target-local serialization and interrupted-outcome
  reconciliation prevent concurrent or partial invocations from blindly
  replaying a repair.
- **Secrets stay out of the queue:** Queued scripts, supporting files, logs,
  and receipts never store credentials or tokens; tasks requiring credential
  access invoke interactive ceremonies directly on the host.
- **Clear separation from Git/PR workflows:** Mechanical maintenance scripts do
  not orchestrate git commits or pull requests; repository-level repairs remain
  the responsibility of maintainer agents and reviewed PR sweeps.
- **No mandatory cloud provider:** Local-only use, direct declarative
  reconciliation, and non-OneDrive sync roots remain first-class choices.

## Non-Goals / Boundaries

- Not an autonomous remote-command channel, distributed lock/lease, or
  replacement for `agent-dispatch` task coordination.
- Not a Git commit or pull-request orchestrator for repository changes.
- Not permission for silent credential migration, unattended vault unlocks, or
  unconsented OS elevation.

## See Also

- [User-state carriers](../../user-state-carriers/README.md)
- [Machine Fleet](../../machine-fleet/README.md)
- [Installer & Configurator](../../installer/README.md) ·
  [Application footprints](../../installer/application-footprints/README.md)
- [Vault Service](../../vault/README.md)
- [Suite invariants](../../../docs/INVARIANTS.md)
