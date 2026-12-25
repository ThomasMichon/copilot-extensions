# Worktree-Scoped Dynamic Guidance (retired)

**Serves:** Vision `harness-guidance` (feature `concise-context-kernel`;
behaviors `resilient-safety-boundary`, `ambient-delivery-fails-open`).

**Status:** Retired. Static instruction projection no longer exists.

## Problem

Plugins once declared static instruction templates that `agent-worktrees`
copied into each consumer checkout, under a Git-ignored generated
instructions namespace, at worktree creation, resume and session start.
Consumer repositories also kept checked-in selectors and reviewed copies of
the same bodies for launch paths without hooks. Each copy needed its own sync,
locks, budgets and recovery rules, and a stale or missing copy could hide
current policy.

## Standard approach

Use the smallest delivery path that the host already understands:

- **Static plugin-owned policy** ships as an always-applied plugin rule,
  `plugins/<plugin>/rules/<topic>.mdc` with `alwaysApply: true`. The host loads
  it with the plugin. No consumer copy, selector, lock or checked-in fallback
  exists. See
  `plugins/customizing-copilot/skills/authoring-skills/references/plugin-rules.md`.
- **Current facts** use a short static cue and a scoped owner CLI query.
  Only necessary launch records use
  [`session-scoped-dynamic-guidance.md`](session-scoped-dynamic-guidance.md):
  a plugin-rule pointer plus an exact-session file written by `sessionStart`.
- **Task-specific detail** stays in the owning skill and loads on demand.

### Removing leftover copies

`agent-worktrees` keeps one bounded cleanup for checkouts that an older
release prepared. At worktree creation, resume, session start and the
compatibility `--prepare-projections` launch flag, it:

1. removes untracked files below `.github/instructions/agent-worktrees-generated/`;
2. keeps tracked files and staged deletions, and never follows links;
3. prunes directories that become empty; and
4. removes the exact `/.github/instructions/agent-worktrees-generated/` line
   from the shared `info/exclude` file once no worktree still has the
   namespace, preserving every other byte.

The cleanup is idempotent, quiet and best-effort. A failure never blocks
creation, resume or session start. Checked-in copies that a consumer
repository committed itself are ordinary repository content; remove them
through that repository's normal review flow.

## Rationale

Plugin rules already give every enabled plugin an always-loaded, reviewable
static surface. A second copy of the same text in each checkout added sync
lag, extra startup work and more ways for guidance to be stale, without
adding policy. The dynamic exact-session writer remains for values that must
be computed per session.

## See Also

- Vision: `visions/harness-guidance/README.md`
- [`session-scoped-dynamic-guidance.md`](session-scoped-dynamic-guidance.md)