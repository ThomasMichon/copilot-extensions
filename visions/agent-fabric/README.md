# Agent Fabric — Vision

- **Subject:** The **agent fabric** — the layered architecture that turns isolated
  Copilot sessions into one coordinated, observable multi-agent system across
  worktrees, SSH machines, containers, and GitHub Codespaces.
- **Scope:** branch (links per-plugin and capability child visions)
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`docs/architecture.md`](../../docs/architecture.md) ·
  [`docs/harness-runbook.md`](../../docs/harness-runbook.md) ·
  [`docs/INVARIANTS.md`](../../docs/INVARIANTS.md)

## Purpose & Intent

A single Copilot session works one directory at a time. The **agent fabric**
lets many sessions across local worktrees, remote SSH hosts, containers, and
Codespaces be allocated, addressed, delegated tasks, handed off, and observed as
one coherent system—without minting separate accounts per agent or clobbering
shared checkouts.

Each capability is an independent layer (*derive, don't duplicate*): lower layers
work passively with zero required daemons, and higher layers compose over lower
layers' authoritative state without maintaining shadow copies.

## Concepts & Components

### Composable capability stack

- **[`agent-worktrees`](../plugins/agent-worktrees/README.md) (Workspace & Agency Ground Layer):**
  Canonical owner of repository registry (`repos.yaml`), isolated Git worktrees,
  outbound resource claims, session-to-worktree lineage, and finalization gates.
- **[`agent-remote-driver`](../plugins/agent-remote-driver/README.md) (Unified Session Host):**
  Hosts both headed CLI/mux sessions and headless ACP/SDK sessions as equal
  citizens (`live-sessions` is retired; `docs/COMPATIBILITY.md`).
- **[`agent-ssh`](../plugins/agent-ssh/README.md), [`agent-containers`](../plugins/agent-containers/README.md), [`agent-codespaces`](../plugins/agent-codespaces/README.md) (Venue Providers):**
  Provision and connect execution venues under the same session-host and
  credential-borrowing contract.
- **[`agent-bridge`](../plugins/agent-bridge/README.md) (Messaging & Session Control Plane):**
  Creates, discovers, messages, peeks, and resumes sessions uniformly across
  local and remote venues.
- **[`agent-dispatch`](../plugins/agent-dispatch/README.md) (Durable Task & Role Queue):**
  Single-writer SQLite-WAL task queue (`queued -> leased -> running -> completed|failed`)
  driving reactive and scheduled worker embodiments through `agent-bridge`.
- **[`agent-pull-requests`](../plugins/agent-pull-requests/README.md) (Provider-Neutral PR Engine):**
  Unified author, reviewer, and watch surface across GitHub, Gitea, and Azure DevOps.
- **Supporting consumers:** [`context-handoff`](../plugins/context-handoff/README.md)
  (baton continuity), [`agent-chat`](../plugins/agent-chat/README.md) (collaboration
  threads), and [`agent-logger`](../plugins/agent-logger/README.md) (session chronicling).

### Single current session per worktree

At most one head session actively drives a worktree at a time. Succession
(`bind-session` or `handoff`) transfers custody explicitly while preserving
unsettled outbound claims (`$CE_PARENT_CLAIM_REF`).

### Planned maintenance windows

Disruptive multiplexer replacements or host restarts announce advance notice via
`~/.copilot-extensions/maintenance.json`, allow cooperative checkpointing, and
recover from durable session/worktree state afterward.

### Externally observable

Every layer exposes fast `[DATA]` JSON/NDJSON inspection (`list`, `status`,
`events`) and structured [telemetry](../telemetry/README.md) so humans, outer
scripts, and [Picker](../picker/README.md) observe live truth without scraping
terminal panes.

## Non-Goals / Boundaries

- **No shadow state across layers:** `agent-bridge` and `agent-dispatch` resolve
  repositories and worktrees through `agent-worktrees` rather than duplicating
  registries.
- **No separate `live-sessions` stack:** Interactive mux sessions and headless
  ACP sessions share one driver and bridge model (`docs/COMPATIBILITY.md`).
- **Outer-loop scriptability:** Deterministic batch workflows belong in ordinary
  scripts composing `[DATA]` + `[PROC]` CLIs (`wt job`), not bespoke daemon engines.

## See Also

- [Visions index](../README.md) · [Plugin Service Model](../plugin-services/README.md) · [Suite invariants](../../docs/INVARIANTS.md)
- Child & companion visions: [Agentic Factory](agentic-factory/README.md) · [Machine Fleet](../machine-fleet/README.md) · [Session Hosting](../session-hosting/README.md) · [Remote Interactive Sessions](../remote-interactive-sessions/README.md) · [Venue Parity](../venue-parity/README.md) · [Venue Pivots UX](../venue-pivots-ux/README.md) · [Host Resource Providers](../host-resource-providers/README.md) · [Native Convergence](../native-convergence/README.md)
