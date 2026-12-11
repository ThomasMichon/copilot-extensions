---
name: cleaning-worktrees
description: >
  Plans and executes an explicitly scoped cleanup pass through the owning
  repository's supported lifecycle. Use for clean stale worktrees, reclaim disk
  space, inspect finalized-retained checkouts, clean claimed child worktrees,
  or investigate a checkout whose retained data blocks removal. Preserves live
  owners, unlanded work and retained history.
---

# Cleaning worktrees

Use the selected installation's exact command from the session catalog.
Read the [worktree guide](../worktree/SKILL.md), Cleanup Procedure, and the
[cleanup guidebook](../worktree/references/cleanup-details.md) before effects.
The [closeout distinction](../worktree/references/closeout-and-reclamation.md)
owns retained resources and cross-repository cleanup reporting.

Select and preview the scope; reconcile source, live use, artifact/history
disposition and actual repository ownership. Distinguish **agent-bound**
worktrees (those with a head session: `reciprocal_relation.binding.state` is
`bound-here` or `handed-off`) from **owned/driven (headless)** checkouts
(companions or child checkouts with no head session, controlled indirectly via
`owner_ref` / `controllers`; see
[Agent-bound vs. owned/driven worktrees](../../docs/worktree-lifecycle.md#agent-bound-vs-owneddriven-worktrees)).
Check the closure descriptor (`closure.closure.final` for fresh proof,
`closure.display.label` for durable closeout display, and `cleanup_bucket`)
rather than trusting tracking `status: finalized` alone, because lingering
claims or open follow-ups keep a finalized record out of `FINAL`. A cached
`FINAL` display label never substitutes for the owning cleanup operation's
fresh removal checks. Include known
finalized-retained children rather than equating an empty active-obligation
view with an empty disk footprint. Apply only supported, authorized cleanup and
verify each outcome. Never force-release a claim, infer disposability from
`.gitignore`, or delete a managed checkout outside its owning lifecycle.

For paired harness/knowledge checkouts, read the
[joint cleanup procedure](../../docs/worktree-lifecycle.md#remove-a-pair-in-one-admitted-cleanup-pass).
Finalize retains the pair; independent cleanup calls cannot replace joint
admission of both members with confirmed harness inactivity.
