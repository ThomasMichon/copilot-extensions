---
name: finalizing-worktrees
description: >
  Closes a worktree's completed objective and resource responsibilities through
  its managed owner. Use for finalize worktree, finish a worktree, sign off,
  close out an owned checkout, or verify logical finalization versus physical
  removal. Not a blanket cleanup or deletion instruction.
---

# Finalizing worktrees

Use the selected installation's exact command from the session catalog.
Read the [worktree guide](../worktree/SKILL.md), especially Two-Phase Sign-Off
and outbound obligations, before invoking its completion flow.
The [closeout distinction](../worktree/references/closeout-and-reclamation.md)
owns logical finalization, retained resources and compatibility limits.

Verify the parent objective, required publication/merge gates, artifact
dispositions and child responsibilities. Distinguish **agent-bound** worktrees
(which carry a head session: `bound-here` or `handed-off`, whether root or
hybrid child with an upstream `owner_ref`) from **owned/driven (headless)**
checkouts (companions and cross-repo children with no own head session; see
[Agent-bound vs. owned/driven worktrees](../../docs/worktree-lifecycle.md#agent-bound-vs-owneddriven-worktrees)).
Settle owned/driven children and paired companions bottom-up before finalizing
an agent-bound parent, and verify that closure reaches `FINAL` rather than
stopping at tracking `status: finalized` while claims or follow-ups still block
it. Do not substitute a completed phase or a clean Git tree for completion.
Report logical finality, retained history and actual checkout removal
separately; never reconstruct finalization by hand.

**No-handoff close-out:** when the assigned work is complete and only close-out
remains, finish the full close-out sequence directly in this session — settle
child claims recursively (`claims show` / `claims sweep`), land or resolve any
remaining WIP, reconcile the owning effort/tracker, and run `finalize` to a
clean pass. Never trigger a context handoff solely to close out an
already-completed worktree.
