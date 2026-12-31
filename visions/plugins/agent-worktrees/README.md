# agent-worktrees — Worktree Lifetime & Agency State — Vision

- **Subject:** **agent-worktrees** as the canonical authority for repository
  registration, isolated Git worktrees, outbound resource claims, session
  binding/handoff lineage, and clean source-control finalization.
- **Scope:** branch (worktree-lifetime authority; child of [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-31
- **Reality docs:** [`plugins/agent-worktrees/`](../../../plugins/agent-worktrees/) ·
  [`docs/INVARIANTS.md`](../../../docs/INVARIANTS.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

`agent-worktrees` makes each Git worktree a durable, accountable unit of agency.
Anchor checkouts stay clean on their default branch; every task runs in an
isolated worktree with a stable codename ID, explicit head-session custody, a
transactional ledger of outbound claims (PRs, child worktrees, containers,
Codespaces, scripted `wt job` artifacts), and a finalization gate that retires
the worktree only once code is merged (or explicitly abandoned) and obligations
are settled.

## Concepts & Components

### Canonical repository & worktree registry (`[DATA]` / `[PROC]` / `[TTY]`)

- **`repos` & `related`:** Single machine-local map (`repos.yaml` / `projects.yaml`)
  resolving logical repository names to anchor paths and contribution profiles
  ([*identity-resolves-by-name-not-path*](../../plugin-services/README.md#identity-resolves-by-name-not-path)).
- **Clean CLI planes:** Non-interactive `[DATA]` queries (`list`, `status`,
  `claims`, `repos`) and `[PROC]` lifecycle verbs (`create`, `finalize`, `sync`,
  `handoff`, `job`) never block on `[TTY]` UIs, support `--dry-run` and `--json` /
  `--format jsonl`, and surface `MIGRATION_MAP` re-learning hints when verbs move.
- **`<repo>` project binstubs:** Ergonomic `PATH`-first entrypoints routing
  `<repo> <verb>` and `<repo> <sibling-slug>` while refusing accidental bare TUI
  launches inside active agent sessions (`COPILOT_AGENT_SESSION_ID`).

### Replay-safe workspace allocation

Worktree creation (`create --key <idempotency-key>`) is atomic and idempotent:
retrying an interrupted allocation returns the same worktree and records an
outbound claim on the caller (`$CE_PARENT_CLAIM_REF`) rather than leaking
duplicate checkouts.

### Origin-coordinated remote allocation

Allocating a worktree on a remote SSH host, container, or Codespace coordinates
branch/codename identity and parent-claim attribution with the initiating
worktree so cross-venue work remains traceable and finalizable from one ledger.

### Outbound claims, `wt job`, & finalization gate

`finalize` verifies clean working trees, merged/closed PR obligations, and
settled child claims before removing a worktree. `wt job run/status/collect`
wraps multi-step outer scripts so arbitrary batch artifacts attach to the parent
worktree's claim ledger automatically.

Unsettled outbound PRs and PRs attached to child worktrees are obligations.
They remain visible through claims and drive claims reconciliation independently
of the parent worktree's lifecycle.

### Derived status

Status describes the worktree itself. `WIP` is branch work without an open PR;
`PR` means the worktree's own branch has been published to a still-open pull
request, even if the checkout has more local edits. When that PR lands, the usual
merged and finalized states apply. A closed, unmerged PR does not count as open.
The classified list, Picker and mux status agree on this meaning.

Operational worktree state is stored in a single SQLite-WAL database (`start-fresh-then-recover`
from Git worktrees and Copilot `session-state`), eliminating multi-file lock
contention while keeping [*process-count-scales-with-services-not-sessions*](../../plugin-services/README.md#process-count-scales-with-services-not-sessions).

### Fast bounded launch, exact-head resume, and async DB notification

Worktree launch and exact-head `--resume` must reach live native Copilot
readiness within seconds without blocking on synchronous admit callbacks,
status-monitor boot/RPC waits, full host process-table scans, or fleet-wide
mux inventory sweeps:

- **O(1) local custody on the critical path:** Pre-spawn checks serialize
  participating launches through local kernel locks (worktree head-writer
  fence followed by per-session lease), verify retained-head identity and
  bounded exact `session-state` liveness, and claim staged launch seeds via
  local atomic compare-and-set without waiting on resident daemons. Exclusion
  holds until native ownership is verified, definitive non-execution occurs, or
  a durable fail-closed in-flight marker records uncertainty.
- **Off-path idempotent wrapper-notifier updates:** Database projections,
  pane-lifecycle registrations, and activity logs run asynchronously via the
  CLI-wrapper API with monotonic ordering (terminal pane exit wins even when
  observed before a delayed start notification) and observable failure records.
  Neither a pane nor a launch receipt certifies a healthy launch on its own.
- **No inherited environment contract:** Launch metadata, startup manifests,
  and wrapper-notifier inputs cross process boundaries through explicit CLI
  arguments or one-shot files rather than ambient environment variables.

## Non-Goals / Boundaries

- **No downstream obligation in status:** An outbound or child PR changes
  claims visibility and can block finalization, but never changes the
  worktree's own status.
- **Not a PR forge engine:** Pull-request operations converge into
  [`agent-pull-requests`](../agent-pull-requests/README.md), with `agent-worktrees`
  retaining only PR claim gates and thin forwarding aliases (`docs/COMPATIBILITY.md`).
- **Not a session transport:** Launching and messaging live Copilot processes
  belongs to [`agent-remote-driver`](../agent-remote-driver/README.md) and
  [`agent-bridge`](../agent-bridge/README.md).
- **Keep anchor checkouts clean in normal operation:** Ordinary agent work uses
  isolated worktrees and fast-forwards anchors only on clean default branches,
  while preserving manual break-glass editing and emergency merges directly in
  an anchor when the toolkit is stopped (`docs/INVARIANTS.md` § 6).

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Installer & Configurator](../../installer/README.md) · [Picker](../../picker/README.md) · [Session Hosting](../../session-hosting/README.md)
- Child visions: [Pull requests](pull-requests/README.md) · [Worktree data](worktree-data/README.md) · [Checkout hydration](checkout-hydration/README.md) · [Continuous reclamation](continuous-reclamation/README.md) · [Local marketplace source redirection](local-marketplace-redirection/README.md)
- Related visions: [agent-bridge](../agent-bridge/README.md) · [agent-remote-driver](../agent-remote-driver/README.md) · [context-handoff](../context-handoff/README.md)
