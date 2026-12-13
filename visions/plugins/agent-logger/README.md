# agent-logger — Vision

- **Subject:** Portable **session collation, usage accounting, and chronicling** —
  turning raw Copilot session transcripts into bounded digests, takeover
  briefings, and structured Markdown session logs.
- **Scope:** branch (consumer riding [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`plugins/agent-logger/docs/architecture.md`](../../../plugins/agent-logger/docs/architecture.md) ·
  [`plugins/agent-logger/docs/deployment-topologies.md`](../../../plugins/agent-logger/docs/deployment-topologies.md) ·
  [`plugins/agent-logger/docs/manifest-contract.md`](../../../plugins/agent-logger/docs/manifest-contract.md)

## Purpose & Intent

Raw Copilot session state grows too large for another agent to read inline.
`agent-logger` deterministically collates transcripts, tool calls, token/model
usage, and checkpoints into compact `[DATA]` digests (`collate-session`,
`read-session-digest`, `ramp-up-session`) and manifest-driven Markdown chronicles
(`prepare-session-log`, `session-sync`) without embedding adopter-specific
personas in the portable engine.

## Concepts & Components

- **Bounded `[DATA]` digestion & ramp-up:** Extracts turn-level summaries and
  takeover briefings within strict byte budgets so successor or auditing agents
  never flood their context windows.
- **Manifest-driven log rendering:** Separates deterministic transcript slicing
  from LLM prose synthesis (`session-log-writer`), keeping the core voice-neutral
  while honoring optional repository-configured closing seams.
- **Incremental `session-sync` & cold storage:** Syncs and compacts completed
  session archives idempotently (`--dry-run`) to configured local or carrier
  destinations ([user-state-carriers](../../user-state-carriers/README.md)).

## Non-Goals / Boundaries

- **Not a coordination authority:** Consumes [`agent-dispatch`](../agent-dispatch/README.md)
  and [`agent-bridge`](../agent-bridge/README.md) for scheduled batch runs rather
  than running its own task queue.
- **No mutation of live session transcripts:** Reads Copilot `session-state`
  append-only.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Machine Heartbeats](../../telemetry/machine-heartbeats/README.md) · [Worktree Data](../agent-worktrees/worktree-data/README.md)
- Child vision: [Session Intelligence](session-intelligence/README.md)
