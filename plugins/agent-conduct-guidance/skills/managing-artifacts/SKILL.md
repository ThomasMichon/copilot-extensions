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

1. **Follow space organization preferences.** When creating, renaming, or
   organizing files into or within a space, follow the organization preferences
   pertaining to or provided by that space. Identify who needs the result, in
   which sessions and on which machines, and resolve preferences in order
   before falling back to a generic default: (a) an explicit request
   destination; (b) organization preferences provided directly by the target
   space itself (for example, `<OneDrive>/Apps/Copilot/OneDrive.md` with
   optional frontmatter, or a library's `ORGANIZATION.MD`) or pointed to by the
   bound knowledge repository's `AGENTS.md`; (c)
   `<knowledge-worktree>/.copilot-extensions/artifact-storage.json` for target
   preference or layout when no space-level organization profile governs
   placement. When a supported `agent-worktrees` runtime and local owning
   worktree ledger are available, query that policy inertly via
   `agent-worktrees resource-producer output-resolve --json` with verified
   `owner_roots`; in standalone sessions without native Worktrees integration,
   read the applicable `.copilot-extensions/artifact-storage.json` document
   directly. Do not invent a parallel folder convention that conflicts with an
   authoritative space profile. Never duplicate into a second home for
   convenience or put private state in a shared harness.
2. Confirm account, authorized provider, content scope and retention.
   Register custody through the existing owner; disclose missing enforcement
   rather than inventing a claim or path. For **rich-content shareable
   artifacts** (reports, dashboards, evaluations, briefings, or mockups),
   prefer a **single self-contained HTML file compatible with
   `<iframe sandbox="allow-scripts">`** — all CSS, JS, SVG, and media inline;
   zero external network/CDN requests; zero `localStorage`, `sessionStorage`,
   `document.cookie`, `history.pushState`/`replaceState`, popups, or top-level
   navigation; no live fetches from sidecar JSON files unless the destination
   space's preferences explicitly allow them; and a static-readable fallback
   when scripts do not execute. Markdown fits basic note-taking, and JSON fits
   raw structured data.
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
