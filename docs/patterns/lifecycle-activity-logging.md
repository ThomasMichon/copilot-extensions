# Pattern: lifecycle-activity-logging

**Serves:** *Vision plugins/agent-worktrees* — the ground layer "owns the truth
about what worktrees exist, what each agent is doing, and whether a session is
live," including **the event log** and the **lifecycle hooks** that produce it.
**Exemplars:** `activity.py` (the persistent activity log), `launch-session.sh`
and `launch-session.ps1` (the launcher writers), the session register/deregister
hooks.

## Problem

A worktree session moves through many processes — binstub, picker, launcher,
multiplexer server, the Copilot process, session hooks, post-exit finalization,
and the background reaper. When something goes wrong for one worktree ("Ctrl+C
killed the pane," "the session never registered," "the launcher was reaped out
from under a live session"), an operator must **reconstruct that one launch flow
after the fact** across every process that touched it.

That is only possible if the lifecycle emits a **consistent, durable, joinable**
trail. Ad-hoc logging that differs per platform, per process, or per author does
not compose into a trace — the exact failure mode this pattern prevents (a real
regression once reaped live sessions on Windows, where the launcher wrote nothing
durable and the timeline had to be inferred by hand).

## Existing lifecycle tiers

Logging is split into two deliberately different tiers. Know which you are
writing to.

| Tier | File | Format | Scope | Retention | Survives reboot |
|------|------|--------|-------|-----------|-----------------|
| **A — activity log** | `~/.agent-worktrees/logs/activity.jsonl` (`cfg.install_dir()/logs/`) | one JSON object per line | machine-global, all worktrees | age-based, 7-day rolling window | **yes** |
| **B — setup log** | `<tmp>/worktree-setup-logs/setup-<pid>.log` | line-oriented text | one launcher process | count-based, newest 10 kept; also cleared on reboot | no |
| **C — handoff trace** | `~/.agent-worktrees/logs/handoff-traces/<project>/<worktree-id>.jsonl` (`handoff_trace.py`) | one JSON object per line | per-project, per-worktree | **unrotated** — kept until the worktree is reaped | **yes** |

- **Tier A is the durable record of record.** It carries **high-level** lifecycle
  events only (a worktree was created, a mux session attached, Copilot exited).
  It is the trail an operator queries days later with `agent-worktrees activity`.
- **Tier B is the verbose per-launch trace.** It carries the fine-grained
  step-by-step detail of a single launcher run (mux resolution, update-stage
  join, attach/detach reasons). It is intentionally ephemeral scratch, not a
  record of record.
- **Tier C is a narrow, unrotated fork of Tier A** for exactly one purpose: the
  13-stage handoff-cutover lifecycle (`efforts/active/handoff-cutover-lifecycle-journal/`).
  Tier A's 7-day rolling retention can rotate a stage-1 event out before a
  slow-to-audit handoff is ever re-traced, so every stage-mapped
  `activity.log_event()` call **also** best-effort writes to this per-worktree
  sink via `handoff_trace.append_event()`. It is not a general-purpose log —
  only handoff-lifecycle stages land here — and it is namespaced by project
  because a worktree id is only unique within one project.

Do not put verbose step spam in Tier A, and do not rely on Tier B for anything
after ~10 subsequent launches or a reboot.

## Retained command and launch traces

The [command execution trace contract](../../efforts/active/discoverable-command-errors/command-contract.md)
extends the diagnostic requirement beyond coarse lifecycle events and ephemeral
setup detail. Every supported invocation, especially a launch or resume
attempt, needs a later-agent-discoverable trail of reached stages, privacy-safe
causal diagnostics and the actually observed outcome. Its evidence cannot exist
only in Tier B or only for nonzero exits.

Compose the existing diagnostic writer, elapsed retention and read-only inventory
with the actual entry, setup/progress and process owners. Keep Tier A coarse and
Tier C cutover-only; link existing invocation/attempt/launch identities instead
of duplicating their authority or copying protected prompts. Producers shape
messages before retention; an unreviewed archive of raw shell commands, argv or
child output is not an acceptable shortcut.

The table above describes the existing lifecycle stores, not implementation of
that expanded trace contract. Source integration and native qualification remain
tracked by the owning effort. In particular, repository hosting admission still
governs Manager setup/trace-file creation; diagnostics cannot authorize a launch
or setup effect that the receiving owner refused.

## Standard approach

### 1. One writer API, arbitrary context

All Tier-A writes go through **`activity.log_event(event, *, worktree_id,
session_id, source, launch_id, **fields)`** (Python) or, from a shell launcher,
the **`agent-worktrees activity-log <event> --field k=v`** binstub that calls it.
Never hand-format a JSONL line. Extra context is passed as keyword fields (Python)
or repeatable `--field key=value` (shell); `None`-valued fields are dropped.

### 2. Logging never breaks the lifecycle (fail-silent)

A diagnostic write **must never** raise into the flow it observes. `log_event`
swallows every exception; shell writers run **detached and best-effort**
(`( … & )` / `Start-Process`), redirect their own output, and never gate the
launch on the log succeeding. A launcher that kills the terminal because its
logging call threw is a contradiction of this pattern.

### 3. Cross-platform parity (binding)

The Windows (`launch-session.ps1`) and POSIX (`launch-session.sh`) launchers emit
**the same Tier-A events at the same lifecycle points**. A mark that exists on one
platform but not the other is a parity defect — the durable trail must look the
same on every machine (per the [cross-platform-parity](cross-platform-parity.md)
invariant). New marks are added to **both** launchers in the same change.

### 4. Symmetric start/end marks

Every flow stage that can fail emits a **start** mark and a terminal
**end/result** mark, so a missing end mark is itself the signal that a stage hung
or the process died mid-stage. A stage that only logs its happy-path completion
cannot be distinguished from one that never ran.

**The exit code lives where the child does.** When Copilot runs inside a
multiplexer pane, the launcher cannot observe its exit status — the child is a
grandchild under the mux server, not a child of the launcher. The **pane
wrapper** (`pane-wrapper.sh` / `pane-wrapper.ps1`) is the one component that
does see it, so it emits the `pane_exited` mark carrying `exit_code` + `runtime`.
Both platforms ship a pane wrapper for exactly this parity; the launcher's
own `copilot_exited` still fires, but `pane_exited` is the authoritative
exit-code source on the mux paths (the no-mux direct path carries `exit_code` on
`copilot_exited` itself, since there the launcher *is* the parent).

### 5. Correlation by `launch_id`

`pid` is **not** a flow key — each stage runs in a different process. One launch
flow is tied together by a **`launch_id`**: a short unique token minted **once**
at launcher entry, exported (`WORKTREE_LAUNCH_ID`), threaded into the multiplexer
server's environment (so the pane and its hooks inherit it), and stamped on every
Tier-A record the flow produces (launcher marks, `session_started` /
`session_ended`, post-exit). `agent-worktrees activity --launch-id <id>` then
returns the whole flow deterministically, instead of guessing by
`worktree_id` + timestamp.

The **`launcher_started`** event additionally records the **Tier-B setup-log
path** (`setup_log=`), so a Tier-A anomaly links straight to its verbose Tier-B
trace — the one bridge between the two tiers.

### 6. The Tier-A event schema

Every record carries a fixed spine plus event-specific fields:

| Field | Meaning |
|-------|---------|
| `ts` | UTC ISO-8601, seconds precision |
| `event` | one of the documented event names |
| `worktree_id` | the worktree the event concerns |
| `session_id` | the Copilot session id, when known |
| `launch_id` | the launch-flow correlation id, when known |
| `pid` | the **logging** process's pid (diagnostic, not a flow key) |
| `host` | machine hostname (fleet disambiguation) |
| `source` | originating component: `python` or `launcher` |
| *extra* | event-specific: `branch`, `exit_code`, `mux`, `reason`, … |

Event names are **stable snake_case identifiers** and machine-parsed — keep them
ASCII (no glyphs). Add a new event name to the `activity.py` module docstring
when you introduce one.

### 7. Retention/cleanup is owned by the tier, not the caller

A caller never prunes. **Tier A** self-prunes via a debounced background worker,
not inline inside `log_event` (an inline rewrite of a multi-megabyte log can take
several seconds, and `log_event` is called from everywhere, including mid-
interaction from a live picker session -- running it synchronously there would
freeze the caller between keypresses): once the file grows past a size
threshold, `log_event` claims an atomic, time-bucketed debounce marker (at most
one dispatch per window, cross-process-safe) and hands the actual rewrite --
keeping only lines within the retention window, best-effort, unparseable lines
preserved -- to a detached `activity-prune-worker` subprocess, so the caller
never waits on it. The launcher boot-trace writers (PowerShell, bash) mirror the
same claim-and-dispatch protocol for the lines they append before Tier A's own
Python path runs. **Tier B** is pruned at launcher start (keep newest N by
mtime) and is additionally reboot-volatile by living under the OS temp dir.
Changing a retention policy is a change to the owning tier's module/launcher,
never a per-call concern.

## Rationale

Splitting durable-coarse from ephemeral-verbose keeps the always-queryable record
small and bounded while still capturing deep per-launch detail when it is fresh.
A single writer API with fail-silent semantics guarantees the observer can never
harm the observed flow. Parity + symmetric marks + a `launch_id` are what turn a
pile of events into a **reconstructable trace** — the whole point of lifecycle
logging is answering "what happened to *this* launch," and that requires the
events of one flow to be durable, uniform across platforms, and joinable by a key
that survives the process boundaries the flow crosses.

This pattern is consistent with the ground-layer vision's **bounded, incremental**
reading discipline: the activity log is a growing dataset read by
cursor/watermark (`--since`, `--launch-id`, `--lines`), never a continuous full
sweep.

## See Also

- Intent: [`visions/plugins/agent-worktrees/`](../../visions/plugins/agent-worktrees/README.md)
  — the ground-layer authority for session state, the event log, and lifecycle hooks.
- Hub: [`docs/patterns/`](README.md) · Parity: [cross-platform-parity](cross-platform-parity.md)
- Reality: the agent-worktrees plugin `docs/` and `activity.py` module docstring
  (the authoritative event-name list).
