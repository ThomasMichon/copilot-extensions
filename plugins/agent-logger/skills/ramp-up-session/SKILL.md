---
name: ramp-up-session
description: >
  Take over a dormant Copilot session from its on-disk state. Use this skill
  when a session cannot be resumed (a wedged CLI, a machine restart, an
  abandoned worktree) but its work should continue. It discovers the worktree's
  most recent session, collates its events.jsonl into a digest, and reconstructs
  where it left off so a fresh session can pick up the torch. By default it
  **delegates the context-expensive ramp-in to the `session-rampup` sub-agent**,
  which returns a compact takeover briefing so the dormant session's transcript
  never floods the main session.
  Trigger phrases include: - 'ramp up on <worktree>' - 'take over that session'
  - 'resume the dormant session' - 'pick up where the old session left off'
  - 'session takeover' - 'I can''t resume the session, continue its work'
---

# Session Ramp-Up

> **Before you start — payload-local readiness.**
> Use command ids `ramp-up-session` and `read-session-digest` from the
> agent-logger session command catalog. Invoke each exact `argv`; never search
> `PATH`, scan installed marketplaces, or invoke the legacy venv path. The first
> call provisions the shared runtime.
> If either catalog entry is absent or unavailable, fail closed and ask the
> operator to select this payload explicitly through the host's plugin
> management surface.

Resume the *work* of a session that can no longer be resumed the normal way.
Every Copilot session records its raw event stream at
`~/.copilot/session-state/<id>/events.jsonl`; this skill turns that stream into
a compact takeover brief and hands your current session the torch.

It reuses the segmenter engine wholesale — `ramp-up-session` and
`collate-session` share one events → Markdown digest engine
(`agent_logger.segmenter.digest`); ramp-up adds only worktree-scoped session
discovery and its takeover-brief charter. The collated digest is written
**ephemerally** (to `$TEMP/session-digest/<id>/`), never to the persistent
digest store.

## When to use

- The CLI is wedged / never reaches "ready", so `--resume` won't work.
- A machine restart killed a session mid-task.
- You want to continue a different worktree's abandoned session from a fresh
  one.
- A cleanup audit needs bounded evidence of whether a dormant objective
  actually completed, without resuming it.

## Audit-only use

A cleanup audit is **not a takeover**. State `mode: audit-only` in the delegate
prompt, explicitly permit the tool's ephemeral digest collation, and forbid
repository edits, claim/head mutations, cleanup, and continuing the original
work. Report-only describes those authority boundaries; it does not prohibit
the digest files this reader needs. If the caller prohibits all filesystem
writes, report that collation is unavailable rather than silently skipping the
objective check.

Request the subject, landed slice, canonical effort disposition, remaining
responsibility and owner, evidence citations, and `safe candidate` / `preserve`
/ `unknown`. An absent or stale effort binding is not evidence that no effort
exists: locate a cited effort's current or archived canonical document before
deciding an old completion note is still accurate. For sibling slices sharing
one controller, reuse its bounded objective evidence rather than collating
the same large session for every child. The coordinator still owns removal
approval and action-time safety checks.

## Preferred: delegate the ramp-in to a sub-agent

### Progress-audit callers

A supervising coordinator may reuse `agent-logger:session-rampup` with
`mode: progress-audit` for one bounded chronological history chunk, without
taking over a live or dormant session. Supply the exact session, root objective
and acceptance criteria, charter and original limits/holds, observation cutoff,
assigned range, read/output budget and catalog-resolved `digest_argv0`.
Supply `ramp_argv0` only if missing evidence needs collation and explicitly
permit that tool-owned ephemeral write. An unavailable reader is a coverage
gap, not authority to install or provision one.

That mode returns cited episodes, changed hypotheses/results, explicit waits,
coverage and unreviewed spans. It never sends nudges, mutates the target or
infers whole-lifetime efficiency from samples. The coordinator keeps synthesis
and intervention authority; this is not an automatic fleet-audit trigger.
The takeover steps below do not apply to that mode.

### Bounded live remote-session reads (`--live`)

To audit an **active** local or remote session incrementally without writing an
ephemeral digest directory or waking the session, invoke `ramp-up-session` in
live mode:

```bash
<ramp_argv0> --machine <host> --session <uuid> --live [--since <line:N|ISO>] [--max-chars <N>] --json
```

When `--machine` names another host, `--session` now delegates over SSH to that
host alongside `--live`, `--since`, and `--max-chars`. The returned JSON digest
is strictly bounded by `--max-chars` and includes recent turns/tool outcomes
since the cursor, any unresolved `ask_user` / elicitation prompt verbatim with
its schema options and defaults, extracted PR references, checkpoint delta, and
a `cursor` token (`line:<N>`) for incremental follow-up reads.

**Ramping in reads a potentially huge transcript. Do it in a sub-agent, not in
your own context.** A dormant session can carry hundreds of turns; pulling that
into the main session defeats the purpose (you'd flood the very context you're
trying to preserve). Delegate the expensive reading to the neutral
**`session-rampup`** agent, which absorbs the bulk and returns a **compact
takeover briefing** (target ≤ ~6k tokens). It is the context firewall.

### 1. Identify the dormant worktree

You just need the worktree's short **suffix** — the last segment of its name
(e.g. `fbc5` from `anomalous-potato-win-20260724-120542-fbc5`). A full path or `.`
(current directory) also work. If the worktree lives on **another machine**,
note that machine's name. If the operator hasn't said which worktree, ask.
Optionally note a **focus** (what the operator wants to resume).

### 2. Spawn the `session-rampup` agent (sync)

Delegate with the `task` tool, `agent_type: "agent-logger:session-rampup"`,
synchronously. Put the worktree suffix (and optional machine / session id /
focus) in the prompt, e.g.:

```
Ramp into the dormant session for worktree <SUFFIX> [on machine <NAME>].
[Optionally: session <UUID>.]
Focus: <what to resume, if the operator said>.
ramp_argv0: <agent-logger catalog "ramp-up-session" argv[0]>
digest_argv0: <agent-logger catalog "read-session-digest" argv[0]>
[effort_argv0: <agent-worktrees catalog argv[0]>, for a local worktree when available]
Return the bounded Ramp-Up Briefing.
```

Resolve both command ids from this session's agent-logger catalog before
spawning the agent. The agent invokes the supplied `ramp-up-session` path with
`<suffix> [--machine <name>]`, reads the digest surgically through the
supplied `read-session-digest` path, inspects the worktree's git state,
reconciles intent vs. reality, and returns only the briefing — no raw
transcript.

### 3. Take over or return the audit

In audit-only mode, return the evidence verdict and stop. Do not execute the
next actions or change any worktree/session state.

Read the returned briefing (it's small by design). If it identifies an active
effort, read that effort README first. Present a few-line situation
summary to the operator — what the session was doing, what landed, what remains
— then **continue the work** from where it stopped. For any detail the briefing
flags, call the catalog's `read-session-digest` entry yourself (see below)
rather than
re-reading the whole session. If the takeover needs a decision only the operator
can make, surface it; otherwise proceed.

## Effort-backed takeover is effort-first

For a local worktree, when agent-worktrees is available, resolve its exact
session-catalog `argv[0]`
and pass it to the sub-agent as `effort_argv0`. After the base worktree/session
metadata is known, the sub-agent runs:

```
<agent-worktrees catalog argv[0]> effort-focus show --json
```

from the resolved worktree. A valid open binding makes the cited effort README
the canonical objective, plan, journal, and completion gate. The dormant
session is then only evidence for the **immediate predecessor delta**:
uncommitted work, an in-flight command or review, material decisions not yet in
the journal, blockers, and required confirmations. Do not reconstruct or copy
the objective from transcript history when the effort already owns it.

If the effort plus git state and handoff delta are sufficient, do not read
deeper transcript segments. If the binding is absent, stale, closed, or
unavailable, retain the standalone ramp-up behavior and reconstruct the full
objective from checkpoints and the bounded transcript.

For a remote worktree, do not pass the caller's local `effort_argv0` through
SSH. Use standalone ramp-up unless the caller explicitly supplies a command
path resolved from the remote host's own session catalog.

## Doing it inline (small sessions, or no delegation)

Run the tool in **this** session only when the dormant session is small, or a
sub-agent isn't available. Otherwise prefer delegation above — a large
transcript read inline will flood this session's context.

### 1. Identify the dormant worktree

You need the worktree's short **suffix** (e.g. `fbc5`), a full path, or `.` for
the current directory. If it lives on another machine, note that machine's name.
If the operator hasn't said which worktree, ask.

### 2. List candidates (optional but recommended)

```
<agent-logger catalog "ramp-up-session" argv[0]> <suffix> --list
<agent-logger catalog "ramp-up-session" argv[0]> <suffix> --machine <name> --list
```

A bare suffix is hunted down in the local session store by matching worktree
directory names ending in `-<suffix>`. With `--machine <name>` naming another
host, the hunt is delegated over `ssh <name>` (a session's raw data lives on the
machine that produced it). That far-side SSH launch remains an explicit
out-of-session management boundary until installation context is carried over
remote execution; the local command still comes from this payload's catalog.
This enumerates the matching sessions, most recent first. Pick the one to take
over (usually the most recent).

### 3. Produce the takeover brief

Ramp up the most recent session (omit `--list`), or a specific one with
`--session <id>`:

```
<agent-logger catalog "ramp-up-session" argv[0]> <suffix>
<agent-logger catalog "ramp-up-session" argv[0]> <suffix> --machine <name>
<agent-logger catalog "ramp-up-session" argv[0]> <suffix> --session <id>
<agent-logger catalog "ramp-up-session" argv[0]> <suffix> --tail-turns 10
```

The brief contains:

- **Metadata** — session id, branch, working dir, head commit.
- **Checkpoints** — the CLI's own pre-compaction summaries (the strongest
  signal of accumulated work), when present.
- **Session stats** — turns, tool calls, failures, checkpoints.
- **Where it left off** — the last few turns verbatim (last user ask, the
  assistant's trailing actions, and any in-flight or failed tool calls).

Read the whole brief. It is your situational handoff.

### 4. Resolve active effort before going deeper

When the agent-worktrees command is available, run its catalog `argv[0]`
`effort-focus show --json` from the resolved worktree. Use the effort-backed
path only when `active_effort.active` is `true`. If it returns a valid
open binding, read the cited effort README and use it for the durable objective
and completion gate. Treat the session digest only as a source for immediate
activity that the effort journal and git state do not explain.

### 5. Go deeper if needed

The full transcript was collated ephemerally. Read more with the existing
digest reader (no deployment-specific paths, temp-store aware):

```
<agent-logger catalog "read-session-digest" argv[0]> <id> context
<agent-logger catalog "read-session-digest" argv[0]> <id> list
<agent-logger catalog "read-session-digest" argv[0]> <id> segment <N>
<agent-logger catalog "read-session-digest" argv[0]> <id> grep --pattern <regex>
```

Use `grep` to find the last decision, an error, a file path, or the task the
session was on.

### 6. Reconcile against the worktree's real state

The brief tells you what the session *intended*; the worktree tells you what
actually **landed**. Before continuing, inspect the worktree itself:

```
git -C <worktree-path> status
git -C <worktree-path> log --oneline -n 15
git -C <worktree-path> diff            # uncommitted work in flight
```

Match the tail's in-flight actions against committed vs. uncommitted state so
you don't redo finished work or drop unfinished work.

### 7. Pick up the torch

Summarize the situation back to the operator in a few lines — what the session
was doing, what has landed, and what remains — then **continue the work** from
where it stopped. If the takeover requires a decision only the operator can
make, surface it; otherwise proceed.

## Notes

- **Discovery matches the worktree root**, not a subdirectory. If no sessions
  are found, confirm you passed the worktree root (the path in the session's
  `workspace.yaml`).
- **Quip/sub-agent temp sessions are excluded** automatically.
- **Nothing is persisted** to the digest store; the digest under
  `$TEMP/session-digest/<id>/` is scratch and safe to delete.
- `--json` emits a machine-readable summary (session id, digest dir, counts)
  instead of the Markdown brief, for programmatic callers.
