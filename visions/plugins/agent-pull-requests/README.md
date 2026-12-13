# agent-pull-requests — Vision

- **Subject:** **`agent-pull-requests` (`agent-pr`)** as the sole provider-neutral
  pull-request client and watch/review engine across GitHub, Gitea, and Azure DevOps.
- **Scope:** leaf (child of [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`plugins/agent-pull-requests/README.md`](../../../plugins/agent-pull-requests/README.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

Instead of duplicating PR creation, review inspection, thread resolution, and
merge/watch logic across `agent-worktrees` and per-forge scripts,
`agent-pull-requests` (`agent-pr`, also reachable as `<repo> pr`) provides one
provider-neutral `[DATA]` and `[PROC]` PR surface operable with or without a
local checkout.

## Concepts & Components

- **Single `pr <verb>` grammar across providers:**
  - `[DATA]` (`[READ]`): `status`, `diff`, `threads`, `checks`, `list`, `watch`
    (`--json` / `--format jsonl`).
  - `[PROC]` (`[MUTATE]`): `create`, `update`, `ready`, `nudge`, `reply`,
    `resolve-thread`, `merge`, `close` (all supporting `--dry-run` and `--key`
    idempotency keys).
- **In-tool mention & attribution safety:** Outbound titles, bodies, and inline
  replies sanitize unintended `@mentions` and enforce repository attribution
  rules inside `agent-pr` itself—eliminating brittle shell-AST `preToolUse`
  regex blockers (`docs/COMPATIBILITY.md`).
- **Coalesced watch & reviewer integration:** Shared polling/webhook observation
  wakes waiting authors (`pr watch`) and feeds [`agent-dispatch` reviewers](../agent-dispatch/reviewer/README.md)
  while honoring [compact comment provenance](../../harness-guidance/README.md#compact-forge-comment-provenance)
  and [startup recovery](../../installer/README.md#apps-start-and-recover-before-they-hand-off).

## Non-Goals / Boundaries

- **Worktree claim ledger stays in `agent-worktrees`:** `agent-pr` executes PR
  operations and reports terminal state (`merged`/`closed`), while
  [`agent-worktrees`](../agent-worktrees/pull-requests/README.md) owns the local
  worktree finalization obligation gate.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Machine Fleet](../../machine-fleet/README.md)
- Related visions: [agent-dispatch](../agent-dispatch/README.md) · [Reviewer](../agent-dispatch/reviewer/README.md) · [Worktree PR gate](../agent-worktrees/pull-requests/README.md)
