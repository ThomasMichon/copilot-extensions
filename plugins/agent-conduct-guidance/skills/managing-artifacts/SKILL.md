---
name: managing-artifacts
description: >
  Choose storage, stage and deliver a report or mockup, publish knowledge,
  or reconcile artifact custody and cleanup.
  Trigger phrases include: - 'OneDrive artifact' - 'save this report' - 'stage a deliverable' - 'artifact cleanup'
---

# Managing artifacts

Read the [artifact lifecycle guide](../../docs/artifact-lifecycle.md) for the
current task. It is the single guide for classification, configurable defaults,
custody/disposition, user-delivery receipts and finalization versus cleanup.

1. Identify who needs the result, in which sessions and on which machines.
   Resolve the owner's effective preferences before using a generic default.
   Honor supported explicit destinations. Never duplicate into a second home
   for convenience or put private state in a shared harness.
2. Confirm account, authorized provider, content scope and retention.
   Register custody through the existing owner; disclose missing enforcement
   rather than inventing a claim or path.
3. For user output, [stage, deliver and verify](../../docs/artifact-lifecycle.md#stage-deliver-verify).
   For a configured local OneDrive sync folder, copy the finished file
   normally without overwriting, then verify the destination. Choose this
   route before native allocation. The sync client handles upload; local
   readback does not confirm cloud sync.
4. Keep physical cleanup separate from logical completion. Existing scope and
   owner/retention/live-use checks still govern any removal.

For disposable working files, read the [scratch procedure](../using-scratch-space/SKILL.md).
For a selected native user-output producer, follow its
[capability, destination and verified-handover contract](https://github.com/ThomasMichon/copilot-extensions/blob/main/plugins/agent-worktrees/docs/artifact-output.md);
missing support is not permission to fall back to scratch or generic release.
This skill does not install a runtime, enable collection, migrate existing files
or authorize deletion.
