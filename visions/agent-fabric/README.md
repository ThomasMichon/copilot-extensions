# Agent Fabric — Vision

- **Subject:** The **agent fabric** — the layered architecture that turns isolated
  Copilot sessions into one coordinated, observable multi-agent system across
  worktrees, SSH machines, containers, and GitHub Codespaces.
- **Scope:** branch (links per-plugin and capability child visions)
- **Status:** Active
- **Last revised:** 2027-01-01
- **Reality docs:** [`docs/architecture.md`](../../docs/architecture.md) ·
  [`docs/harness-runbook.md`](../../docs/harness-runbook.md) ·
  [`docs/INVARIANTS.md`](../../docs/INVARIANTS.md)

## Purpose & Intent

**copilot-extensions exists to extend the reach of Copilot.** A capable
agent should discover what it can reach, choose how to work and verify
the outcome without learning an operator's entire setup first. Minimize
the guidance needed to use a capability, not the capability itself.

Each capability is an independent layer (*derive, don't duplicate*): lower layers
work passively with zero required daemons, and higher layers compose over lower
layers' authoritative state without maintaining shadow copies.

## Concepts & Components

### Five dimensions of reach

| Reach | Outcome an agent should be able to obtain |
|---|---|
| Multi-repo | Find the owning project, follow its contribution rules and deliver across repositories without clobbering shared checkouts. |
| Multi-machine | Distinguish a known machine from a reachable execution venue, use its authorized identity and verify the result there. |
| Multi-agent | Find a live collaborator or assign durable work, preserve ownership through interruption and reconcile the result without duplicate effects. |
| Multi-harness | Reuse capabilities from independently configured harnesses without leaking policy, credentials or private state between them. |
| Multi-surface | Observe, steer and resume the same work through supported interactive and headless surfaces without creating a second owner. |

These dimensions compose. Different harnesses may use the same surface;
different surfaces may present the same harness. Neither changes the
authority of a session or requires an account per agent.

### Native replacement without lost reach

Adopt native primitives where they help. The Agent Host Protocol (AHP)
can supply a [hosting backend](../session-hosting/README.md); reaching a
session alone does not replace the work around it. Until Copilot makes
full replacements for **every** concept readily usable through its built-in
capabilities, the suite must continue to supply the missing reach. Apply
the [replacement test](../native-convergence/README.md#replacement-test)
to each proposed retirement, including combinations across boundaries.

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
- **[`agent-modules`](../plugins/agent-modules/README.md) (Module Development):**
  Bounded agents implement pure modules from explicit contracts. Independent
  simulations judge behavior before an application binds real capabilities.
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
