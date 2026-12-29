# agent-dispatch — Vision

- **Subject:** The **durable task and role-orchestration queue** of the agent
  fabric — coordinating queued, claimed, and scheduled agent work across
  worktrees, machines, and containers under one shared identity.
- **Scope:** branch (per-plugin vision under [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-29
- **Reality docs:** [`docs/architecture.md`](../../../docs/architecture.md) ·
  [`plugins/agent-dispatch/`](../../../plugins/agent-dispatch/) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

`agent-dispatch` abolishes race conditions when multiple agents pull from a
shared backlog under one forge identity. Producers enqueue typed tasks with
deduplication keys and capability selectors; workers or supervisor loops
atomically claim, lease, suspend/resume on external gates (such as CI or PR
review), and complete tasks in a single-writer SQLite-WAL store within the
[*user-owned-coordination-boundary*](../../plugin-services/README.md#user-owned-coordination-boundary).

## Concepts & Components

### Lean SQLite-WAL task lifecycle (`[DATA]` & `[PROC]`)

Tasks progress through explicit states (`queued`, `leased`, `running`,
`suspended`, `awaiting_steer`, `completed`, `failed`, `abandoned`) with
heartbeat-backed leases and caller idempotency keys (`--key`). `[DATA]` queries
(`list`, `show`, `events`, `--format jsonl`) read WAL snapshots without blocking
writers; `[PROC]` mutations (`enqueue`, `claim`, `complete`, `yield`, `release`,
`abandon`) support `--dry-run` and `MIGRATION_MAP` real-time CLI re-learning.

### Execution workspace continuity

Claimed tasks bind to an [`agent-worktrees`](../agent-worktrees/README.md)
workspace ([*identity-resolves-by-name-not-path*](../../plugin-services/README.md#identity-resolves-by-name-not-path))
and embody sessions via [`agent-bridge`](../agent-bridge/README.md), preserving
the worktree across suspend/resume cycles (e.g., waiting for PR checks or
conflict resolution) without holding an idle LLM session open
([*process-count-scales-with-services-not-sessions*](../../plugin-services/README.md#process-count-scales-with-services-not-sessions)).

#### Two-pass runtime and guidance refresh

Long-running workers may need a fresh Copilot CLI version or rolled-forward
worktree guidance mid-task without losing task state or inventing a new task
lifecycle status. Refresh reuses **`suspended`** as the pause-for-update state
with an **`update`** wait condition, keeping refresh progress in a durable
request bound to the exact task attempt and active attachment while preserving
exclusive-key ownership across the pause:

1. **Pass 1 (Cooperative):** `agent-dispatch` delivers an idempotent nudge
   asking the live worker to checkpoint cleanly, explicitly acknowledge a
   capability-gated pause-for-update transition, and go idle. Once quiescent,
   the supervisor retires the Bridge child process (confirming retirement before
   any workspace mutation), delegates workspace sync and plugin/instruction
   preparation to `agent-worktrees` (holding cleanly on dirty, ahead/diverged,
   detached, or busy workspaces rather than discarding Git work), and
   atomically clears the update wait condition, enqueues one resume message,
   and re-queues the task so standard capacity-gated resume launches a fresh
   process on the retained conversation.
2. **Pass 2 (Forced fallback):** When Pass 1 cannot complete (for example,
   guidance corruption prevents the worker from executing the cooperative
   nudge), an explicitly authorized forced pass persists stop intent first,
   force-parks the exact child launch once launch-fenced retirement is
   confirmed (retaining the resumable Bridge session rather than destroying
   it), handles workspace sync or explicitly authorized commit-preserving
   rebase without silent work loss, and resumes with a steer-override message
   after verifying fresh child startup and prepared guidance.

### Logical machines and local execution authority

Self-contained container and remote environments register explicit supervisor
execution boundaries without implying implicit coordinator-to-coordinator federation.

### Standing charters and linked consultations

Sustained reactive and scheduled roles (such as PR reviewers, CI fixers, or
corpus reconcilers) run as declarative `agent-dispatch` role pools rather than
bespoke per-role daemons, absorbing static markdown charters over time
(`docs/COMPATIBILITY.md`) and supporting bounded specialist consultations
([reviewer vision](reviewer/README.md#portfolio-consultation)).

### OS-authenticated local control boundary & non-env capability passing

Local same-user control operations (such as emitter relevance reconciliation and
local `control-readiness` checks) authenticate through a dedicated, mutually
OS-authenticated local IPC channel rather than propagating control tokens or
token-fetching commands through process environment variables:

- **Linux / POSIX:** an `AF_UNIX` stream socket inside a `0700` user-owned
  directory (`0600` socket) with kernel `SO_PEERCRED` verification on both ends.
- **Windows:** an owner-only DACL Named Pipe (`PIPE_REJECT_REMOTE_CLIENTS`) with
  client impersonation-token SID and process-token SID verification on both ends.

Loopback TCP alone does not prove same-user identity. TCP, cross-user, remote,
and shared/federated endpoints stay explicitly bearer-authenticated, task-scoped
workers never gain control authority, and every control route continues to
enforce its specific operation authorization (such as registered, enabled
emitter scope). Where a non-local boundary still requires a capability, callers
pass a protected file (`--control-token-file`), STDIO pipe
(`--control-token-stdin`), or direct vault reference
(`--control-token-vault-ref`) -- never raw credentials in logs or inter-process
environment variables.

## Non-Goals / Boundaries

- **No inter-process environment variables for config, auth, or state:**
  Environment variables are restricted to debug control, test hooks, and
  optional debug overrides; supervisors, launchers, and emitters do not pass
  control tokens or `AGENT_DISPATCH_CONTROL_TOKEN_COMMAND` across process
  boundaries.
- **No ad-hoc workflow DSL in the queue:** Deterministic multi-step pipelines
  belong in ordinary scripts invoking `[DATA]`/`[PROC]` CLIs under `wt job`,
  using `agent-dispatch` only where durable async queuing or worker pooling is needed.
- **No duplicate PR or worktree ledgers:** PR state lives in
  [`agent-pull-requests`](../agent-pull-requests/README.md) and workspace
  claims live in [`agent-worktrees`](../agent-worktrees/README.md).

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Agentic Factory](../../agent-fabric/agentic-factory/README.md#standing-portfolio-oversight) · [Plugin Service Model](../../plugin-services/README.md) · [Machine Fleet](../../machine-fleet/README.md)
- Child visions: [Reviewer](reviewer/README.md) · [Task outputs & review](task-outputs-and-review/README.md) · [Tasks pane UX](tasks-pane-ux/README.md) · [Repository issue loop](repository-issue-loop/README.md)
- Related visions: [agent-bridge](../agent-bridge/README.md) · [agent-ssh](../agent-ssh/README.md) · [agent-logger](../agent-logger/README.md)
