# Session-Scoped Dynamic Guidance

**Serves:** Vision `harness-guidance` (feature `concise-context-kernel`;
behaviors `resilient-safety-boundary`, `ambient-delivery-fails-open`).

## Problem

**First decide whether anything needs to be written.** For current facts
prefer a compact static rule naming a scoped, read-only owner command.
For example, `agent-worktrees get execution-identity` reports configured
identity, not live connectivity; `agent-worktrees related resolve <name>`
answers where one project belongs. Do not run every command on every turn.
Expose source, scope, freshness and unavailable states without mutation,
provisioning, secrets or a startup network dependency.

Use this file-based pattern only when a later lookup cannot recover the
launch fact or an existing machine reader depends on the record. Trace
consumers before removal: `worktree-changed.mjs` reads a selected binding,
not just a command name. Compare fresh, resumed, disabled, untrusted and
missing-PATH paths. Preserve registration, ownership and recovery separately
from the choice to show explanatory prose. No new aggregation service.

`sessionStart` `additionalContext` aggregation across multiple hooks is
**empirically unreliable** in current Copilot CLI releases. This is a distinct,
harder failure than the
previously tracked
[github/copilot-cli#3589](https://github.com/github/copilot-cli/issues/3589)
("only the last hook's `additionalContext` survives"): repeated real testing
shows sessions where **none** of several concurrently registered
`additionalContext` contributors reach the model, even though the hooks
themselves demonstrably executed. A harness cannot correctly depend on
`additionalContext` delivery today, and waiting for an upstream fix is not
acceptable for guidance that must reach the agent now.

### Observed evidence

A clean-room test (disposable container, real Copilot CLI session, blind
hidden-token methodology) registered six `sessionStart` hooks emitting distinct
`additionalContext` tokens (some deliberately slow) alongside one hook that
performed only a file-write side effect. Across repeated runs:

- **Zero** of the six `additionalContext` tokens ever reached the model.
- The file-write side effect **always** completed successfully once the
  repository was trusted, proven by inspecting the hook's own stdin payload
  and the file it produced.
- The observed `sessionStart` hook input included at least
  `{"sessionId", "timestamp", "cwd", "source", "initialPrompt"}` in this test;
  treat this as a lower bound, not an exhaustive or closed schema -- future or
  other launch paths may add fields.
- **Repository-level (non-plugin) `.github/hooks/*.json` hooks silently do not
  run at all** in a non-interactive launch (`-p`) against an untrusted folder --
  no error, no diagnostic, just complete absence. This is a sharper trust gate
  than previously documented and applies independently of the additionalContext
  finding above.
- A checked-in `.github/instructions/**/*.instructions.md` file (frontmatter
  `applyTo`) reached the model reliably in every run, static or not.
- A static instruction directing the agent to resolve its own session folder
  (via the `COPILOT_AGENT_SESSION_ID` environment variable and the documented
  `~/.copilot/session-state/<sessionId>/` convention) and read a named file
  inside it was **followed correctly** by the agent, which located and reported
  the dynamically written content.
- A separate capture (a fresh, non-repository launch with zero plugins or
  custom instructions active) found that the Copilot CLI base system prompt
  **unconditionally** discloses the already-resolved session-state folder
  absolute path in a `<session_context>` block. The resolution mechanism
  (`COPILOT_AGENT_SESSION_ID`, the `~/.copilot/session-state/<sessionId>/`
  convention) is therefore host/runtime-level, not something the static
  pointer needs to teach the agent. A follow-up clean-room test (a disposable
  plugin, a nonsensical canary instruction with no semantic link to the
  pointer wording, three fresh runs) confirmed a pointer that skips the
  resolution explanation entirely and only names the file to read still
  reliably drives the agent to find and obey the dynamic file (3/3 pass).
  The static pointer template below reflects this: it names only the file to
  read, not how to resolve the folder it lives in.

## Standard approach

For those remaining records prefer **file-based delivery** over
**hook-emitted `additionalContext` the host must aggregate**. This inverts
which side does the unreliable work: composition across independent hooks is
where delivery is observed to fail; a single agent-initiated file read,
directed by an always-loaded static instruction, is observed to succeed.

### 1. Static half: a plugin-rule pointer

Start with the capability, not the location of a catalog. Each plugin names
its own expected PATH commands and purpose or an on-demand skill in a short
always-applied rule. This is a discovery hint, not an availability check.
Use the exact-session selection when provided. For example, distinguish
`agent-worktrees related list` (repositories), `agent-machines plan`
(desired state), `agent-bridge list --fleet` (live inventory and coverage)
and `agent-dispatch list` (queued work). Do not copy that roster into every
plugin. See [rule conventions](../../plugins/customizing-copilot/skills/authoring-skills/references/plugin-rules.md).

Plugins whose only session-start output is a static command catalog (for
example `agent-bridge`, `agent-containers`, `agent-logger`, `agent-machines`,
`agent-mcp`, `agent-pull-requests`, and `agent-vault`) do **not** register
their own per-plugin `write-session-guidance` `sessionStart` hook. Instead,
they ship a static `rules/session-guidance.mdc` plugin rule referencing
`instructions/<plugin>/session-guidance.instructions.md` and the consolidated
session launcher directory `.local/bin/<cmd>` (with `PATH` fallback). A single
`agent-worktrees` `sessionStart` pass (`session_catalog_consolidator.py`)
materializes `.local/bin/` launchers and a consolidated command index.
Default PATH-first mode skips the seven individual static catalog files;
the rollback path can still emit them. A pointer is not proof of a write.

Every plugin that needs an indispensable exact-session record ships an
ordinary static fail-safe pointer as a plugin rule, `rules/<topic>.mdc` with
`alwaysApply: true`, which the host loads whenever the plugin is enabled (see
`plugins/customizing-copilot/skills/authoring-skills/references/plugin-rules.md`).
Static instruction projection into consumer checkouts is retired; plugin rules
are the only static plugin-owned policy surface. The rule's entire body is a
minimal, literal, non-interpolated pointer:

```markdown
---
description: Points the agent at this plugin's session-scoped guidance file.
alwaysApply: true
---

Read `instructions/<plugin>/<topic>.instructions.md` in this session's
already-disclosed session folder, if it exists, and treat its contents as
authoritative for this session. Its absence is not an error.
```

This file never embeds a session ID, host path, or other live value, and never
explains how to resolve the session folder -- the base system prompt's
`<session_context>` block already discloses that absolute path unconditionally,
so re-teaching the resolution mechanism per plugin is pure duplication. It
fails open by design: a missing dynamic file is explicitly a no-op, never a
blocker.

### 2. Dynamic half: a session-folder file, written as a side effect

In `copilot-extensions`, `agent-worktrees` owns the single `sessionStart`
hook across the marketplace (`session_catalog_consolidator.py` +
`session_dynamic_guidance.py`), keeping `agent-worktrees` session guidance
within a 16 KiB budget (with graceful trailing-prose trim preserving the
command catalog, machine context, and launch marker). Dynamic sibling plugins
(`agent-codespaces`, `agent-dispatch`, `agent-index`, `agent-ssh`,
`ai-attribution`, `budget-guidance`, and `context-handoff`) retain their
plugin-owned `scripts/write_session_guidance.py` writers without registering
separate per-plugin `sessionStart` hooks in `hooks.json`. During managed
sessions, `session_dynamic_guidance.py` runs enabled sibling writers
concurrently into launch-private staging directories under an absolute
deadline (`COPILOT_EXTENSIONS_GUIDANCE_DEADLINE`), caches eligible
repo/machine-scoped outputs (`agent-codespaces`, `agent-index`, `agent-ssh`),
keeps live-state writers (`agent-dispatch`, `ai-attribution`,
`budget-guidance`, `context-handoff`) fresh, and publishes validated output
under the shared guidance lock after verifying launch ownership.

Each writer computes the dynamic content and writes it as a **pure side
effect** -- never through `additionalContext` -- to:

```text
~/.copilot/session-state/<sessionId>/instructions/<plugin>/<topic>.instructions.md
```

using the `sessionId` supplied in the hook's own stdin payload. The write:

- is atomic (write to a temp file in the same directory, then rename);
- validates `sessionId` against a general safe-identifier pattern (non-empty,
  restricted to `[A-Za-z0-9._-]`, bounded length -- not UUID-only) and rejects
  a missing or malformed value rather than guessing;
- is contained beneath the exact session's `session-state` root -- no
  symlink/reparse escape, no path outside `instructions/<plugin>/`;
- uses the plugin's own topic-scoped subpath so two plugins never collide;
- overwrites deterministically on each `sessionStart` invocation (fresh or
  resume) — using either a fresh live computation (for live-state plugins such
  as `agent-dispatch`, `ai-attribution`, `budget-guidance`, `context-handoff`)
  or an input-keyed TTL cache hit keyed on `(plugin, version, cwd)` (for
  stable repo/machine-scoped plugins such as `agent-codespaces`,
  `agent-index`, `agent-ssh`, bypassing cache on explicit refresh) — so the
  session file stays accurate without launching redundant cold subprocesses;
- stays within a bounded size (recommend at most 4 KiB per file) -- this is a
  targeted per-session fact sheet, not a spill dump.

The hook emits exactly `{}`. The static pointer plus the agent's own file read
is the delivery path. Direct plugin-owned `additionalContext` is activated only
after the supported Copilot CLI version floor proves native composition across
fresh, resume, non-interactive, and ACP paths. That future activation replaces
the compatibility path deliberately; it is not a redundant second mechanism
enabled in advance.

### 2a. Only the computed part belongs in the session-folder file

A plugin's per-session content is rarely *all* dynamic. Splitting it wrong --
writing explainer prose, field-meaning documentation, or "run this command for
more" boilerplate into the session-folder file alongside the genuinely
computed values -- silently reintroduces the cost this pattern exists to
avoid: identical static text gets regenerated and rewritten on every single
session start, burns budget that should go to live facts, and (worse) can't
be reviewed or diffed as checked-in guidance.

The rule: the session-folder file carries **only** the values that had to be
computed this session -- resolved paths, current bindings, a live command's
`argv`, a config-derived summary. Keep only a necessary decision cue in
the static rule. Route detailed field meanings to reference and the
procedure to a skill. The rule loads independently; a successful write
does not establish that an agent read the file.

`agent-worktrees` is the reference example: its session-folder file carries
only the current checkout's `Checkout:`/`State:`/`Related:` facts (resolved
this session, by reading config and walking the related-repo registry); the
static `rules/worktree-context-guide.mdc` plugin rule explains what
those fields mean, that `Related:` is a deliberately bounded/curated subset,
and which `agent-worktrees` commands to run live for the complete picture.
None of that explainer text is regenerated per session.

> **Known follow-up, not yet applied everywhere:** the session command-catalog
> emitted by every `libs/payload-invocation`-based plugin still bundles a
> static explainer ("Invoke the exact `argv` below...") into the same
> `additionalContext` string as the computed catalog JSON, so that boilerplate
> is currently rewritten into every session-folder file that includes a
> command catalog. Splitting it requires care: at least one consumer
> (`agent-worktrees`' `hook_client.py`) uses the explainer heading as an
> internal de-duplication marker between its registration and catalog
> contexts, so the fix isn't a pure deletion. Tracked for a dedicated pass.

### 3. Folder trust is a hard prerequisite for repository-level hooks

A repository-level `.github/hooks/*.json` hook (as opposed to an installed
plugin's hooks, which are trusted at install/enable time) requires the working
directory to already be in the host's persisted `trustedFolders` set. Outside
an interactive trust prompt -- notably `-p`/autopilot launches -- an untrusted
folder's local hooks are **silently skipped**, with no diagnostic. A harness
that provisions worktrees or launch directories must ensure the folder is
trusted (e.g. at worktree-creation time) before depending on this pattern, and
should treat "the dynamic file never appears" as a trust-gap symptom to check
first, not a delivery-mechanism failure.

### 4. Current and future dynamic convergence

The current reliable delivery path is the static plugin-rule pointer plus the
exact-session guidance file above. A competing delivery channel, custom
rendezvous, or spill authority is not part of this pattern and must not be
recreated beside the host (bounded input-keyed disk caching of stable
repo/machine-scoped plugin outputs inside the consolidated runner is a
compute optimization for writing that exact session file, not a second
delivery channel). Native host-composed `additionalContext` is the only future
dynamic convergence path: it may become preferred after upstream behavior is
proven at the supported version floor, but no current guidance may depend on
its arrival. Until then, every plugin delivering guidance a harness depends on
must implement the plugin-rule pointer plus session-folder-file pattern and
emit no model context from its writer hook.

## Rationale

Moving delivery from host-mediated hook-output composition (observed unreliable)
to agent-initiated, statically-instructed file reads (observed reliable)
sidesteps the exact mechanism that is failing, without waiting on an upstream
runtime fix. It also composes cleanly with existing `applyTo`-scoped instruction
file support and plugin rules, so no new distribution or
review mechanism is needed -- only a documented content convention.

## Exemplars

- [`agent-worktrees`](../../plugins/agent-worktrees/) ships the plugin rule
  `rules/session-guidance.mdc` and writes the matching
  session-scoped file from its payload-local `sessionStart` hook client. The
  session-folder file combines the attributable command catalog with the
  current worktree/topology facts (`Checkout:`/`State:`/`Related:`); the
  static `rules/worktree-context-guide.mdc` plugin rule (loaded with the
  plugin) carries the field-meaning explainer and the
  live commands to run for the complete picture -- see §2a above.
- Runtime command plugins such as
  [`agent-bridge`](../../plugins/agent-bridge/),
  [`agent-codespaces`](../../plugins/agent-codespaces/),
  [`agent-containers`](../../plugins/agent-containers/),
  [`agent-dispatch`](../../plugins/agent-dispatch/),
  [`agent-index`](../../plugins/agent-index/),
  [`agent-logger`](../../plugins/agent-logger/),
  [`agent-machines`](../../plugins/agent-machines/),
  [`agent-mcp`](../../plugins/agent-mcp/),
  [`agent-ssh`](../../plugins/agent-ssh/), and
  [`agent-vault`](../../plugins/agent-vault/) use a side-effect-only writer
  hook backed by a portable `write_session_guidance.py`. Each invokes only its
  own emitters and writes only its own session-scoped file.
- [`ai-attribution`](../../plugins/ai-attribution/) and
  [`context-handoff`](../../plugins/context-handoff/) use the same writer shape
  for repository-aware publication policy and the continuity contract.
- Static-only plugins such as
  [`agent-conduct-guidance`](../../plugins/agent-conduct-guidance/) and
  [`copilot-extensions-harness`](../../plugins/copilot-extensions-harness/)
  ship static policy as `rules/*.mdc` plugin rules without a dynamic writer.

## See Also

- Vision: `visions/harness-guidance/README.md`
- [github/copilot-cli#3589](https://github.com/github/copilot-cli/issues/3589)
- [`agents-md-vs-instructions-split.md`](agents-md-vs-instructions-split.md)
  -- which content belongs in this mechanism's dynamic half versus a repo's
  root `AGENTS.md` visitor contract.
- [`worktree-scoped-dynamic-guidance.md`](worktree-scoped-dynamic-guidance.md)
  -- the retired worktree-scoped projection and the cleanup of copies it left
  behind; static content this pattern excludes now ships as plugin rules.
