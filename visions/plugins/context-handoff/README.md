# context-handoff — Vision

- **Subject:** Continuation policy across Copilot context-window boundaries —
  preferring native in-session `new_context` resets first, and delegating
  cross-process baton storage and cutover to `agent-worktrees` and `agent-bridge`.
- **Scope:** leaf (child of [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`plugins/context-handoff/README.md`](../../../plugins/context-handoff/README.md) ·
  [`plugins/context-handoff/skills/context-handoff/SKILL.md`](../../../plugins/context-handoff/skills/context-handoff/SKILL.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

Context pressure must never truncate diligence or strand unfinished work.
`context-handoff` defines a two-tier continuation hierarchy:
1. **Same-owner native reset (preferred):** When native Copilot context tools
   (`session_artifacts` `checkpoint.md` + terminal `new_context`) are available,
   the live session checkpoints its goal, completion gates, standing authority,
   and next action, then resets its window in place with zero process churn.
2. **Cross-session baton transfer:** When work transfers to a new session,
   machine, or human pickup, a structured handoff baton records exact state and
   authority without auto-replaying unconfirmed side effects.

## Concepts & Components

- **Native-first continuity:** Avoids spawning replacement processes, panes, or
  tasks when the current session only needs fresh token headroom.
- **Convergence onto fabric primitives:** Durable baton custody converges into
  [`agent-worktrees`](../agent-worktrees/README.md) (`handoff` artifacts and
  head-session lineage) while live cutover rides [`agent-bridge`](../agent-bridge/README.md)
  and `agent-remote-driver`, keeping `context-handoff` a thin policy and UX wrapper
  (`docs/COMPATIBILITY.md`).
- **Authority & obligation preservation:** Handoffs carry verbatim operator
  goals, explicit approval bounds/holds, and unsettled claims—never inventing new
  permissions from summary prose.

## Non-Goals / Boundaries

- **Never kill panes or Sacred Processes directly:** Process retirement belongs
  strictly to the session host / worktree head-reconciliation contract (`docs/INVARIANTS.md`).
- **Never auto-consume stale batons silently:** Every cross-session baton is
  claimed once with explicit lineage recording.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Session Hosting](../../session-hosting/README.md) · [Picker](../../picker/README.md)
- Partner layers: [agent-worktrees](../agent-worktrees/README.md) · [agent-bridge](../agent-bridge/README.md)
