---
name: resolving-state-home
description: |-
  Resolve the user's writable state/knowledge repo from a stateless harness and
  enforce the paired-worktree boundary. Use for personal state, rootless writes,
  knowledge-repo setup/repair, or questions about where state belongs.
  Trigger phrases include:
  - "resolve the knowledge repo"
  - "where does this live"
  - "write to the state repo"
  - "knowledge worktree"
---

# Resolving the state home

Use `agent-worktrees` for the queries below. Honor the exact selected
command when the session supplies a binding.

`agent-worktrees` owns the state split natively. A stateless harness contains
shared capability; its bound knowledge repo contains personal state. Never
hardcode either checkout and never fall back to writing state in the harness.

## Route transient notes before resolving knowledge binding

Separate durable personal knowledge from **user deliverables**. A report
the user wants to open elsewhere belongs at the configured output destination,
not automatically in knowledge Git. See `agent-conduct-guidance:managing-artifacts`
when available and the [output contract](../../docs/artifact-output.md).
Only stage selected output in permitted session storage; never treat the
session as the final destination or copy it wholesale.

Keep transient working notes, prompt copies, and one-off assignment briefs out of
repositories and knowledge worktrees altogether: place them in native session
state (`session_artifacts` / session `files/`, when its retention and sharing
policy permits the content) or in a timestamped scratch folder outside any
checkout (`using-scratch-space`), without requiring knowledge-repo binding or
setup. Leave framework-owned handoff briefs under their owning framework's
location and retention lifecycle.

## Resolve binding and writable workspace

Follow these steps when the write is durable personal state that belongs in
the knowledge repository:

1. Run `state-root --json`.
   - `bound: false` with an empty `repo` means no knowledge repo is configured.
     Stop the dependent write. For authorized setup use `binding-knowledge`
     if available; otherwise report the missing binding. Do not auto-enable
     a plugin or create a repository to complete an unrelated request.
   - `bound: false` with a non-empty `repo` means the binding is configured but
     unresolved. Do not write. Repair registration through its owner only
     when assigned.
   - Check `source`, not only `bound`. A non-stateless project's
     `launch_repo` result is not an external knowledge binding; follow that
     project's own state policy. For an external binding, verify the
     selected repository and its registration. The anchor is read-only,
     not the task workspace.
2. Run `get worktree-dir`. An empty result means the current project checkout is
   an anchor/bare checkout; do not edit it.
3. Run `state-root --pair --json`.
   - When `paired: true`, use the `sibling.path` whose role is `knowledge`.
   - For a confirmed unpaired worktree with a valid binding, use a dedicated
     knowledge worktree if policy allows (`-p <knowledge-name> create --json`).
     Exit 3 alone is ambiguous: distinguish a known unpaired worktree from
     an anchor, conflicting pair, unresolved binding or unknown role.

## Route writes

| Change | Destination |
|--------|-------------|
| Shared harness instructions, topology, skills, agents, plugins, docs | harness worktree |
| Personal efforts, durable notes (timestamped folder or effort `docs/`/`journal/`), weekly updates, personal visions, portable preferences and personal plugins | bound knowledge worktree (commit/PR via repo flow; never loose untracked `notes/`) |
| Logs, execution records and checkpoints | configured logging or continuity owner; never assume the current checkout |
| Finished reports, mockups and exports | selected user-output provider; verify delivery separately from staging |
| Product code/configuration | resolved product repo |

For a rootless personal note, use the bound knowledge home. If the audience
or durability requirement is unclear, establish it before publishing.

For another repo, run `related resolve <name>` and honor its management class,
locus, and delegate. A target may be local, on another machine, in a CodeSpace,
or in a container; do not clone or reach across machines to bypass its declared
route.

## Worktree lifetime

One coherent task owns one worktree. Commit and land through that repo's
configured direct/PR flow. Keep blocked or unfinished worktrees with accurate
status and follow-up state. Run `finalize` only after the work is upstream and no
live session owns the worktree. Never delete a managed worktree by hand.
