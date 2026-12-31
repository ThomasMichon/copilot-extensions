# Agent-Bridge CLI Command Reference

Invoke `agent-bridge` directly on `PATH` (`~/.local/bin`, with `.local/bin/` in the session folder available as a compatibility forwarder when `PATH` was not inherited).

Full command catalog for the `agent-bridge` CLI. See [SKILL.md](../SKILL.md)
for the overview, when to use the bridge vs internal sub-agents, and common
patterns. Client commands connect to the local agent-bridge HTTP API; the service
must be running (the `start` management operation). `version`, including its
contract-disclosure mode, and `config session-mode` are local and need no daemon.

## Contents
- Conversation Inventory & Discovery (`list`, `show`, `potential-targets`, `targets`)
- List Available Agents / Machines
- Observe One Exact Conversation (`read`, `wait`, `feed`)
- Send a Prompt to an Agent (sync / async, sessions, timeouts, `--key`, `--dry-run`)
- Create a Fresh Session / Detached CLI-mode session; browser view (`ui`)
- Session management (`sessions`, `status`, `attention`, `stop`, `resume`, `end`, `gc`)
- Service control & Config (adopt / show / validate / migrate / session-mode)

---
## CLI Commands

For `questions` and generation-qualified live `answer`, see the
[live question answer contract](../../../docs/live-question-answers.md).
Owned ACP answers and tool-permission decisions remain distinct.

For body-free `pending-queue` inspection and explicit original-offer
preparation, see [pending queue controls](../../../docs/pending-queue.md).
Unlike `attention`, this reads backend inbox stages; native SDK queue and
receiver-local notice coverage remain explicit unknowns.

The service must be running (the `start` management operation) for HTTP client
commands to work. Local version/contract disclosure does not contact it.

### Conversation Inventory & Discovery (`list`, `show`, `potential-targets`)

`list` and `show` are the canonical unified inventory commands across both CLI
and ACP conversations (replacing the retired `agent-bridge live-sessions`
listing and resolve commands):

```bash
# Active conversations across all projects on this host
agent-bridge list --active --all-projects --json

# Active conversations across the fleet (this host + configured remote hosts)
agent-bridge list --active --fleet --json

# Project-scoped roster (defaults to current directory's project)
agent-bridge --project <repo> list --json
agent-bridge list --project <repo> --status <state> --live --archived --json
agent-bridge list --host <host> --json
agent-bridge list --fleet --exclude-host <other-host> --json

# Inspect one exact conversation by session ID or worktree handle
agent-bridge show <target> --all-projects --json
agent-bridge show <target> --project <repo> --host <host> --json

# Cached placements, including sessionless workspaces (requires contract v1)
agent-bridge potential-targets --all-projects --json
```

`list`, `show`, and `potential-targets` accept `--project`/`-p`, `--all-projects`,
`--machine`, `--namespace`, and trailing `--json`. `list` and `show` accept
repeatable `--host`; `list` also supports `--active`, `--live`, `--status`,
`--fleet`, `--archived`, and `--exclude-host`.

### List Available Agents

```bash
agent-bridge agents
agent-bridge --json agents
agent-bridge --project <repo> agents
agent-bridge agents --all-projects
```

Shows all registered agents from the topology config (name, type, host,
spawnable status).

### List Machines

```bash
agent-bridge machines
agent-bridge --json machines
agent-bridge --project <repo> machines
agent-bridge machines --all-projects
```

`agents` and `machines` infer their project from CWD. Top-level `--project`
selects a different project; `--all-projects` shows the fleet-wide catalog. A
neutral CWD with no adopted project also falls back to the fleet-wide view.
For compatibility with machine consumers, bare `--json` listing is fleet-wide;
combine `--json` with explicit top-level `--project` for filtered structured
output.
Invalid topology profiles are reported on stderr after valid partial results and
make the command exit with status 2.

Shows all machines in the topology with SSH readiness and environment
details.

### Observe One Exact Conversation

Plain `read ID` and `wait ID` select an exact, project-scoped workspace,
native or managed identity. `--bridge` remains an explicit alias.
Without `--host`, selection stays local. One explicit configured host selects
only that host's inventory and pins its result owner and native conversation:

```bash
agent-bridge --json read <identity> --bridge --host <host> --tail 4
agent-bridge --json wait <identity> --bridge --host <host>
```

These are cursor-neutral reads, not sends or delivery receipts. They do not
start a daemon, resume a session or follow a successor. `wait` rechecks a
represented registration on the selected host after each snapshot before it
reports idle. The observer requires `bridge_inventory: 2` and, for another
host, `remote_native_result: 1`; the remote result owner must support native
identity. Unsupported peers refuse without local fallback. Explicit legacy
selection and specialized event-range and attention forms retain their existing
operations. Automated older-compatible observation callers can set
`AGENT_BRIDGE_LEGACY_OBSERVATION=1` in the child's environment; explicit
`--bridge` still wins.
See [exact observations](../../../docs/target-inventory.md#exact-local-conversation-observation)
for bounds, deadlines, refusal and rollback.

### Send a Prompt to an Agent

Plain `send ID PROMPT` selects an existing exact conversation in the caller's
project; it does not match profiles or start/resume a conversation.
The profile and implicit-startup examples below deliberately select
`--legacy-selector`. See [ordinary selector defaults](../../../docs/target-inventory.md#ordinary-selector-defaults-and-legacy-support)
for supported specialized forms and rollback. Never retry an uncertain exact
send through legacy selection.

Use `targets --json` to list the union of active Session Host/extension
registrations and discovered workspaces, including workspaces without a
Bridge row. `targets --refresh` refreshes workspace discovery; `sessions`
remains the legacy managed-session list. Source availability is retained in
the target response. Workspace-handle reads hydrate missing metadata without
starting a native conversation. Raw sends to a dormant managed target require
an explicit `resume <worktree-id>` first; they return `resume_required` rather
than silently resuming it. See
[metadata-only target lookup](../../../docs/retained-acquisition-writer.md#target-inventory-and-metadata-only-lookup)
for compatibility and held-owner outcomes.

```bash
# Reuse this caller's session for the agent (resumes it if stopped),
# or start one if none exists, then send a prompt (streams response)
agent-bridge send <agent-name> "your prompt here" --legacy-selector

# Send to a specific existing session
agent-bridge send <session-id> "follow-up prompt"

# Fire-and-forget (don't wait for response)
agent-bridge send <agent-name> "do this" --no-wait --legacy-selector

# Multi-line / quote-heavy prompt: read it from a file (or '-' for stdin) so it
# never transits the shell's argv (avoids PowerShell mangling a prompt at the
# first embedded double-quote). Mutually exclusive with the positional prompt.
agent-bridge send <agent-name> --prompt-file ./dispatch.md --legacy-selector
Get-Content ./dispatch.md | agent-bridge send <agent-name> --prompt-file - --legacy-selector

# Deliver INTO a live interactive session (human-attached), attributed and
# answerable -- routes to the message queue, not an ACP turn. The receiver
# replies with `agent-bridge send <reply-to> "..."`.
agent-bridge send <live-session-id> "message body" --legacy-selector
agent-bridge send <live-session-id> "msg" --from "reviewer@example-host" --reply-to <my-session-id> --legacy-selector
# Durable producers pass a stable key so retries return the original message id.
agent-bridge send <live-session-id> "wake" --no-wait --idempotency-key wake:example:1 --legacy-selector
```

`send --legacy-selector` auto-detects whether the target is an agent name, a bridge-owned session
ID, or a **live interactive session** (delivered as an attributed
`<agent-message>` envelope). See
[agent-messages.md](agent-messages.md) for the receive/reply convention.

For an exact ACP follow-up, the same command accepts
`--expected-native-session-id <native-id> --idempotency-key <operation-key>`.
Bridge owns the native admission and strict context-preserving resume; callers
do not supply startup invocation JSON. See the [native follow-up contract](../../../docs/delegation-contract.md#exact-native-follow-ups-through-ordinary-send)
for support discovery, retry receipts and the current busy/queue limits.
For a resumed Windows elevated session, the primary Bridge stores the
sub-daemon's shorter relay ID in `acp_session_id` rather than the inner Copilot
native UUID: use the default exact Bridge selector
(`agent-bridge --project <repo> send <bridge-id> --key <key> "<prompt>"`)
instead of `--legacy-selector --key` or fencing on the inner Copilot UUID; see
[elevated Windows sessions after resume](../../../docs/session-stop-and-resume.md#elevated-windows-sessions-after-resume).

An authorized original-key adjustment uses explicit `--settle-native-send`,
not ordinary sending or passive receipt observation. See
[native-send settlement](../../../docs/native-send-settlement.md) for running
support discovery, exact request retention and unknown-outcome recovery.

**Legacy typed outcomes.** `agent-bridge --json send ... --legacy-selector` prints exactly one JSON
document on stdout for every classified outcome (progress text goes to
stderr), always with an `outcome`.
Explicit settlement resolves with `accepted` or `not_admitted`; neither means
that a new prompt was sent.
Ordinary delivery (exit 0): `delivered` (an ACP prompt started a turn),
`queued` (a hosted `--queue` prompt behind a busy turn),
`admitted`, `sdk_accepted`, `consumed` (live inbox receipt evidence), and `duplicate` (an identical
`--idempotency-key` retry; `message_id` is the original's, nothing new
enqueued; a keyed live send to an older daemon, whose response has no
`duplicate` field, reports `accepted` with `duplicate: null`, since it can't
tell). Legacy live responses retain `queued`, `steered`, or `interrupted` as
requested modes, not observed delivery; `delivered: null` makes the absence of
receipt evidence explicit. See [agent-messages.md](agent-messages.md) for
receipt/readback semantics. Refused, as `{outcome, target, retryable, reason, error}` with a
distinct exit code: `refused_busy` (75: the target is running a turn),
`refused_unavailable` (69: `not_found`, `stale`, `superseded` or
`expected_mismatch`; `stale`/`superseded` are retryable after re-resolving),
`refused_conflict` (65: the idempotency key is bound to a different request),
and `refused_invalid` (2: an active `--wait-reply` timeout is not finite or
outside 0..600; no message is submitted). Without `--json` the same refusals
keep their text and exit codes.
Any other failure (an unexpected HTTP error, a daemon that can't be reached) is
not a classified outcome: it prints its error to stderr, leaves stdout empty and
exits 1, so classified payloads occur at exits 0, 2, 65, 69 or 75. Other parser
or usage errors may also exit 2 with only stderr and no classified payload.

When given an **agent name**, it never starts a *fresh* session on top of an
existing one: it reuses this caller's session for that agent — keyed by
`(agent, caller)`, where the caller is the current worktree
(`agent-worktrees get worktree-dir`, or `--caller`) — <!-- marketplace-isolation: allow agent-worktrees-management -->
and
**resumes it if stopped**. Only when this caller has no session for the agent
is a new one started. Output streams in real-time: response text, thought
blocks, and tool call summaries.

`--caller` overrides that affinity key for both named-agent session selection
and creation, as well as prompt delivery and its cursor. Ordinary `create`
also records the selected caller before launching the child. A usable caller
checkout can supply controller-local plugin selection through the existing
preparation rules; the key does not override qualified ownership or target-local
plugin choices. Omitting the flag retains current-worktree discovery.
Forced replacement validates sender preferences and remote ownership/capability
before ending the incumbent, then reuses those caller facts for creation.
A refused preflight or missing replacement agent leaves the incumbent intact.

> **There is no `send --new`.** It was removed because it silently reused a
> pre-existing (often stopped, stale) session instead of creating a fresh one.
> A stopped conversation is normally the one to resume, not a reason to create
> another. Use `create` for a new assignment with no incumbent, an explicit
> successor handoff, or last-resort replacement after supported recovery fails.

### Create a Fresh Session

Before replacing a retained conversation, follow
[stop and resume](../../../docs/session-stop-and-resume.md).
The command's ability to create a session does not authorize replacing an
existing head or deleting its history.

```bash
# Force a brand-new session for an agent (no reuse)
agent-bridge create <agent-name>

# ...and send a first prompt in one step
agent-bridge create <agent-name> "your first prompt"

# ...or read the first prompt from a file (or '-' for stdin) -- robust for
# multi-line / quote-heavy dispatch prompts (no argv mangling)
agent-bridge create <agent-name> --prompt-file ./dispatch.md --no-wait

# Orchestration seam: atomically capture the exact session this create owns
agent-bridge create <agent-name> --prompt-file ./dispatch.md \
  --session-id-file ./created-session-id

# Replay-safe native creation on an exact prepared provider-exec instance.
# Requires protocol 36; establishes native identity without a first prompt.
agent-bridge create <prepared-agent> \
  --creation-key <opaque-key> --provider-instance
```

`--session-id-file` is written immediately after the fresh session is created
and before the first prompt is streamed. Use it when a caller must bind later
status, model, or result reads to this exact create rather than selecting a
same-agent session from a broad listing.

Without `--creation-key`, `create` spawns a fresh session, bypassing caller reuse.
Keyed creation retains the original result; `--provider-instance` explicitly
selects the no-worktree provider contract and requires that key. It cannot carry
a creation prompt. See [session creation contracts](../../../docs/session-acquisition.md)
for pending, changed-facts and terminal refusal behavior.
For agents
that allow only **one session at a time** — CodeSpaces share a single
checkout — `create` **refuses** if a session already exists rather than
silently latching onto it. Continue the existing session instead of replacing
it: if it is stopped, `resume` it explicitly (`resume <session-id>
--legacy-selector --strict`, since a CodeSpace conversation has no workspace
owner for plain `resume`) and verify the retained native ID before you `send`. Ending it to free the CodeSpace
deletes its retained Bridge history; do that only under the separately
authorized last-resort replacement procedure in
[stop and resume](../../../docs/session-stop-and-resume.md).

For a **singleton repo** (one anchor checkout, no worktree isolation),
`create` is also a declared refusal: there is no second checkout to create.
Use `resume <repo-or-agent> --legacy-selector` to load the anchor's current head, or
`handoff <repo-or-agent>` to roll it forward deliberately.
Recognized singleton agent aliases are canonicalized to `<repo>@anchor`
before worktree-ID validation; the raw alias is not treated as a worktree ID.

The singleton registry lookup is a finite, 15-second command probe. Its
scrubbed child environment excludes the caller's Python/venv overrides.
Captured command descendants remain owned through pipe closure, so a Windows
shim's surviving children cannot extend a timed-out lookup indefinitely.
A query exception (including a timeout) emits a warning; nonzero exits and
malformed JSON are debug-logged. Each returns no singleton matches, retaining
the existing fail-open lookup behavior without stopping or restarting the bridge.

### Detached CLI-mode session on a CodeSpace, trusted container, or SSH target (observable, steerable)

`create <venue-target> --cli` delivers a real interactive Copilot CLI session
on the venue into **this** terminal. An orchestrating agent that must not hand
its terminal away adds `--detach`: the venue verb starts (or rejoins) the
session in the background, seeds it with the prompt, waits until it is
registered with this bridge, and prints a JSON handle. Supported venue targets
are `codespace:<name>`, trusted `container:<name>` (restricted containers
deliberately refuse CLI-mode session hosting), and `ssh:<name>` where `<name>`
is the SSH host alias that agent-ssh's `copilot` verb accepts.

```bash
agent-bridge create codespace:<name> --cli --detach \
  --prompt-file ./task.md --driver orchestrator
agent-bridge create container:<name> --cli --detach \
  --prompt-file ./task.md --driver orchestrator
agent-bridge create ssh:<name> --cli --detach \
  --prompt-file ./task.md --driver orchestrator
# -> {"ok": true, "session_id": "<sid>", "scope_id": "anchor-<repo>@<name>",
#     "commands": {"status": ..., "observe": ..., "nudge": ..., "attach": ..., "stop": ...}}
```

The session is an ordinary **live session** from then on -- observe and steer it
with bounded reads instead of streaming its transcript into your context:

```bash
agent-bridge show <sid> --all-projects --json                # unified inventory: status, hosting, control, active, activity_reason, disposition.activity, controller, route
agent-bridge list --active --all-projects --json             # active conversations on this host
agent-bridge list --active --fleet --json                    # active conversations across the fleet
agent-bridge result <sid> --json --max-items 5 --max-text-chars 2000 [--position <p>]
agent-bridge send <sid> "focus on the failing test first" --json  # immediate admission receipt
agent-bridge send <sid> "check the next test step" --steer --no-wait  # join the running turn at its next step
agent-bridge send <sid> "stop and handle this now" --interrupt --no-wait  # abort current turn first
```

Live-session `send` defaults to non-aborting steering and immediate receipt
return. Explicit `--delivery queue` defers consumption until the turn ends.
See [agent-messages.md](agent-messages.md) for the bounded `read --message-id`
and opt-in `--wait-reply` contract.

> **Warning:** interrupting a running turn also cancels the receiver's
> background sub-agents. When the receiver's main turn is idle (only background
> sub-agents running) there is nothing to interrupt: the message is sent
> immediately without an abort, and those sub-agents keep running.

The handle's `commands.attach` lets a human attach the real terminal (tmux),
and `commands.stop` is the verified stop (it deregisters the session and
releases its forwards); run them exactly as printed.

An abruptly killed CLI cannot deregister itself; a launcher that has verified
its session's process is gone removes the row with
`live-sessions deregister --session-id <sid>` (exact id, idempotent) instead of
leaving it to the stale-heartbeat reaper.

The underlying verb is the venue plugin's `copilot <name> --detach`
(`agent-codespaces`, `agent-containers`, or `agent-ssh`; all support
`--seed-file`, `--copilot-arg`, `--register-timeout`, and `--dry-run`, while
CodeSpaces also support `--effort` for the CodeSpace claim). Use it directly
when you need those extra flags -- `create --cli --detach` forwards only the
prompt and `--driver` (`create --effort` is the session's reasoning effort, not
a coordination effort). Each venue registers under a venue-qualified identity
(`<identity>@<venue-name>`), so several venues of one repo stay distinct.

### Browser view (`ui`)

```bash
agent-bridge ui              # start the daemon if needed; open /ui already signed in
agent-bridge ui --print-url  # print a one-time signed-in link instead
```

Sign-in uses a one-time login code (single use, 60 s) in the URL fragment,
which the page trades for the bearer token; the token itself never enters a
URL or browser history. The page is a task board: each card is a worktree
task, with its orchestrator session and the venue workers it supervises
(joined through `venue.supervisor_ref`), grouped as **Needs you**, **Working**,
**Monitoring PR**, **Done**, **Idle**, and **Earlier** (worktrees with no live
session, with their PR's live title and state). Opening a task shows a session
viewer that folds each stretch of tool calls into one collapsed line (expand
it for inputs and outputs) and a composer that steers, queues, or interrupts.
**New task** starts a Copilot session in a fresh Picker-visible worktree
(`create --origin user`, then `embody --seed`). A repository can declare how
tasks start in it in `.copilot-extensions/agent-bridge/task-modes.yaml` (for
example "one task" and "campaign"): the dialog offers those modes, and the
bridge builds the first message from the chosen mode's template (the page only
names a mode). A repository that is another's bound knowledge repo is not
offered, since its worktrees pair with tasks. An Earlier task shows what
happened: its last session's transcript, read-only, when a cold-store provider
(agent-logger) can supply it, plus the branch's own commits. It can be resumed
or renamed. Filter with `/` (title, repo, id, branch, or PR), move with
`j`/`k`, start a task with `n`.

### Choosing send vs create — check for an outstanding session first

Before dispatching work to an agent, **check whether it already has a
session and whether that session's state is relevant to the work**:

```bash
agent-bridge sessions          # is there a session for this agent/caller?
agent-bridge session-usage <session-id>   # how full is its context?
```

- **Relevant** (same effort or owner) → continue it. A running, idle session
  continues with `send`. `send` refuses a stopped conversation: first `resume`
  it through the supported resume path below (plain `resume` for a
  workspace-owned conversation; `--legacy-selector --strict` for one without a
  workspace owner), verify the returned native ID
  matches the retained one, then `send`. A session that was stopped
  *mid-turn* can return `Operation cancelled by user` + an empty `end_turn` on
  the **first** reattached turn (a stale host cancel draining, not a broken
  resume) — just `send` again and it continues. Context pressure is handled by
  same-owner context continuity, not by ending the session.
- **Unrelated work** → dispatch it to the agent or worktree that owns that
  work. Do not repurpose or delete another owner's retained session.
- **Known-bad state** → diagnose and resume per
  [stop and resume](../../../docs/session-stop-and-resume.md). A replacement
  is a last resort after resume cannot recover the session, or an explicit
  successor handoff; never routine `end` plus `create`.

Continuing the retained session is the safe default: `send` reuses a running
session and drains a stale cancel after one turn, and an explicit `resume`
reattaches a stopped one. Reach for `create` only when no retained session exists for the work,
or after the last-resort conditions above. See the *Resume on drop* section of
the skill for the cause.

### Session Management

```bash
# List all sessions (includes CONTEXT column showing usage %; supports --format table|json|jsonl)
agent-bridge sessions
agent-bridge sessions --status idle --format jsonl

# Stream structured turn events as NDJSON, JSON, or table
agent-bridge feed <session-id> [--after <id>] [--limit <n>] [--follow] [--format jsonl]

# Preview exact or legacy lifecycle/prompt plans without executing side effects
agent-bridge send <session-id> "prompt" --key <idempotency-key> --dry-run
agent-bridge create <agent-name> "prompt" --dry-run
agent-bridge stop <session-id> [--bridge] [--reap-host] --dry-run
agent-bridge end <session-id> [--bridge] [--if-idle] --dry-run

# Check context window usage for a session
agent-bridge session-usage <session-id>

# What sessions reported spending (premium requests, AIU; tokens once shut down),
# read from their own transcripts. Unreported reads "not reported", never 0; the
# total sums only the reports and says how many sessions they cover.
agent-bridge usage <session|agent> [<session|agent> ...] [--json]

# Compact one-screen status: state, in-flight tool + elapsed, and how far
# behind your delivery cursor is (head/acked) -- without dumping the feed.
agent-bridge status <session-id>
agent-bridge status <session-id> --steps 5   # also show the last 5 collapsed steps
# Exact full SessionInfo JSON (native/worktree/project/path and readiness facts).
# Unlike compact status, this reads the full identity without resuming it.
agent-bridge status <session-id> --full
# Optional requalification of that exact session's original keyed writer.
# Requires both the full-session form and negotiated daemon support.
agent-bridge status <session-id> --full --worktree-writer

# Wait for a running session's current turn
agent-bridge wait <session-id>

# What each session is parked on right now -- read once, never a wait (that's
# `wait --attention`). Works for bridge-managed sessions and registered
# interactive ones alike (a session id or a worktree handle; a handle answers
# for the session heading that worktree now). --json prints {schema: 1,
# sessions: [{ref, status: ok|not_found|unsupported|error, reason, availability,
# registry: bridge|live, session_id, worktree_id, fidelity: full|reduced,
# detail, since, position, error}]}, one per operand in order. reason is an
# attention reason (input_required, permission_required, policy_required,
# failed, unreachable, turn_complete, ...) or null when nothing is pending;
# availability unknown_after_restart marks a request this daemon generation
# can't answer. since (RFC 3339) and position name the event behind reason:
# position is the opaque attention position -- for a bridge-managed session the
# one `wait --attention --position` accepts, so the next boundary is one wait
# away; for a represented one only a comparison key -- and an unchanged
# position is the same boundary (compare positions only across reads of the
# same session or worktree). Both are null with no reason, without a recorded
# boundary event (e.g. a terminal status with no recorded transition), and for
# a represented session after a bridge restart (availability
# unknown_after_restart); a represented boundary learned from a history replay
# keeps since but has a null position. A daemon older than HTTP protocol 42
# omits both keys. A daemon older than HTTP protocol 29 reports every session
# unsupported (no request is sent).
agent-bridge --json attention <session|worktree> [<session|worktree> ...]

# Stop a session activation (preserves the conversation for resume).
# Verify process exit separately: some hosting paths detach a retained host.
# This does not conclude the durable session or finalize its worktree.
agent-bridge stop <session-id>

# Cooperative stop: queue a wind-down notice (never interrupting a running
# turn), wait up to 60s for the agent to act on it and settle, then stop it
# either way. A notice still queued at the deadline is withdrawn so it can't
# surface on a later resume. --force skips the notice (and kills background
# sub-agent tasks); repeating a stop on a stopped/gone session is a no-op.
# --json prints {session_id, outcome: stopped|already_stopped|refused_busy|
# refused_unsupported|unconfirmed, acknowledged, notice, phases: [{phase, at}]},
# phases drawn from requested -> acknowledged -> provider_stopped -> confirmed;
# refused_busy (a background task, no --force) exits 75, refused_unsupported
# (--grace against a daemon older than HTTP protocol 25) exits 69, unconfirmed
# exits 1. The notice never resumes a session a concurrent stop just stopped.
agent-bridge --json stop <session-id> --grace 60

# Resume one exact, project-scoped workspace conversation.
# The target may be a native/managed session ID or a worktree handle.
# A stopped worktree resumes its owner's exact native head, including a CLI
# conversation with no retained bridge record. Default: headless ACP.
# --cli chooses a headed/muxed CLI without changing conversation identity.
# A live conflicting holder, unknown head, pending handoff or failed native
# load refuses. Stop the incumbent explicitly; cold resume never kills it or
# creates replacement history, including when --force was supplied.
agent-bridge resume <native-or-managed-id|worktree-handle>
agent-bridge resume <worktree-handle> --cli

# Retained strict form: use the original exact native-head owner.
agent-bridge --json resume --worktree-id <worktree-id> --strict
# Common selector: require exactly one managed worktree ID.
agent-bridge --json resume --worktree-id <worktree-id> --cli

# Explicit alias for the default exact selection.
agent-bridge --json --project <repo> resume <native-or-managed-id> --bridge
agent-bridge --json resume --worktree-id <worktree-id> --bridge --cli

# Retain original session, singleton-repo and agent/profile matching.
agent-bridge resume <session-id|repo-or-agent> --legacy-selector
```

Plain resume uses the common exact inventory selector and one identity-pinned
workspace resume. It requires the executing daemon's `bridge_inventory: 2`
and `worktree_exact_resume: 1` capabilities. The executing CLI separately
advertises `exact-bridge-workspace-resume` and `bridge-workspace-resume-default`
in `agent-bridge.resume/v1`.
Selection supports `--all-projects`, `--machine` and `--namespace` through the
local serving daemon, not a remote `--host`. Without `--cli`, the existing ACP
mode remains selected; cached hosting does not authorize takeover.
Standalone conversations lacking a workspace owner refuse. A singleton's
known conversation can resume, but an empty singleton cannot initialize.
The exact mode rejects writer/recovery inputs and `--force`/`--reclaim` before
input or discovery. It never ensures the service, falls back to a profile,
or retries a refused or unknown operation. `--legacy-selector`, the invocation
environment `AGENT_BRIDGE_LEGACY_RESUME=1`, and the specialized contracts below
retain their original selectors. Explicit `--bridge` wins over the environment.
Existing `--strict` and `--require-agent-hosting` forms also keep their original
selection when no selector flag is supplied, so older Dispatch processes remain
compatible. Explicit `--bridge` supports either option without weakening its fence.
See
[exact workspace resume](../../../docs/target-inventory.md#exact-workspace-resume)
for identity checks and rollback.

For an original keyed creation with a retained writer requirement,
`resume <exact-session-id> --strict --worktree-writer-file <path>` carries the
same strict JSON requirement (`-` reads stdin). This opt-in form refuses CLI,
reclaim and worktree-selector combinations before discovery, and never falls
back from a missing exact session. The executing `agent-bridge.resume/v1`
descriptor advertises `keyed-worktree-writer`; each HTTP attempt separately
requires `retained_workspace_creation_writer_resume: 1`. See the
[retained writer contract](../../../docs/retained-acquisition-writer.md).

`--worktree-id` and the positional target are mutually exclusive. The exact
selector accepts one owner-record ID, not a path or `<repo>@anchor` key; invalid
or empty input exits 2 before client discovery. It sends only the worktree
resume request, retaining `--strict`, `--force`/`--reclaim`, `--cli` and existing
hosting admission. It never probes an owned-session alias, substitutes a singleton,
creates replacement history or retries a failed POST. A 404/409/426 is not a
reason to switch targets or weaken strictness.

With global `--json`, resume preserves the server's complete session response,
including its actual session/native identity, project/path, state and liveness
metadata. The CLI adds its `verb` and, for singleton aliases, `requested_target`;
the positional form retains its existing missing-field fallbacks. Exact selection
instead requires the returned worktree, selected mode and nonblank native/session
identities to agree: ACP uses matching ACP/durable IDs, while CLI also returns
that native ID as its session ID. Missing or inconsistent identity exits 1 with
`resume_response_unconfirmed`; a lost response reports `resume_outcome_unknown`.
Either request may have started: no failure establishes absence or authorizes
replacement, cleanup or another POST. The CLI does not synthesize project/path,
native identity, allocation provenance or readiness.
Returned null, false and zero values are preserved, not converted into readiness.
Legacy positional routing and human-readable output retain their meaning.

The client requires HTTP protocol 40 and uses
`POST /api/v1/worktrees/{id}/resume/{mode}` (`mode`: `acp` or `cli`). The mode-qualified route is
absent on older daemons, so even a downgrade after capability negotiation
cannot select an old daemon's fresh-conversation fallback. The original
unqualified HTTP route also applies native-preserving ACP resume; older
clients retain its request/response shape, not unsafe replacement semantics.
Native resume returns the durable
conversation ID and selected mode; a CLI whose process is live but not yet
represented reports `starting`, not invented idle readiness. Uncertain owner
launches retain their process and exact native fence for reconciliation.
Known-ID owner lookup uses the exact record RPC without waiting for roster
publication. After a verified exact-head mux launch, either the owner's live
session observation or the exact session's fresh Bridge registration confirms
execution. An advisory display flag cannot veto that registered runtime;
foreign executions and a changed native head still refuse.
Retained local Session Host liveness is reconciled before trusting client
readiness in either mode. Confirmed CLI success releases only its matching
reservation, allowing immediate recovery after exit; an uncertain outcome
keeps its reservation and launch fence.
An owner-observed CLI that is not represented in the requesting daemon is
read-only there; its owning bridge and mux remain the control/attachment
boundary. ACP native launch also requires the paired Worktrees owner's
[native admission capability](../../../../agent-worktrees/README.md#native-resume-admission);
an older owner refuses rather than launching without its fence.
Preflight requires exact `native_admission_version: 1`; the launch also carries
`--require-native-admission`, so an owner downgrade between preflight and
execution cannot silently select an older unfenced command.
Owner-fenced recovery is scoped to native-worktree resume and imported native
series; ordinary provider and singleton session resumes retain their existing
transport. Imported origin affinity survives a frontend restart and does not
authorize automatic conversation recreation.

Singleton anchors are not managed worktrees: their existing ACP-only first
initialization remains available when no conversation has ever been recorded.
`strict` refuses that initialization. Known singleton history always loads its
exact native conversation without a fresh fallback; CLI mode is unsupported.

```bash
# Retire the current session and continue in a fresh successor in place.
agent-bridge handoff <session-id|worktree-handle|repo-or-agent>

# Destructively delete the retained Bridge session and events; not a process stop.
# Use only the separately authorized last-resort replacement procedure.
agent-bridge end <session-id>

# Garbage-collect aged terminal/disconnected sessions + compact the DB.
# Runs automatically (startup + periodic sweep); this forces it on demand.
agent-bridge gc
```

### Service Control

Use the `service` subcommands to control the long-running daemon. `start`
and `stop` delegate to the platform service manager (Windows scheduled task
/ Linux systemd user unit) that the installer registered, so they control
the **same** instance that auto-starts at logon -- and fall back to a
detached spawn if no service manager is registered. `restart` is different:
it never touches the platform service manager at all -- it invokes the same
app-level ZDD cutover `deploy` uses, spawning a new daemon generation and
handing off to it, leaving the platform-managed process replaced by that
successor.

```bash
agent-bridge service start      # start the daemon (no-op if already running) -- marketplace-isolation: allow service-management
agent-bridge service start --direct  # installer use: skip systemd/the scheduled task, start through the job-surviving detached launch (never inside the caller's Job); non-zero exit if that is impossible or it never becomes healthy -- marketplace-isolation: allow service-management
agent-bridge service stop       # stop the daemon (kills the worker + releases the port) -- marketplace-isolation: allow service-management
agent-bridge service restart    # zero-downtime cutover to a fresh daemon generation (same code path as `deploy`: spawn passive -> health-gate -> flip -> drain -> retire) -- marketplace-isolation: allow service-management
agent-bridge service status     # running state + bound port + PID -- marketplace-isolation: allow service-management
```

The POSIX installer's direct-PID/orphan `stop` path requires `ss` to inspect
TCP listeners. An absent relay listener is a successful inspection; a missing
or failing inspection tool returns nonzero without printing stop success.
The daemon may already have received its stop signal when that later check
fails, so a nonzero result alone does not establish that it is still running.

> **Never bypass `service restart` with the platform service manager
> directly** -- `systemctl --user restart agent-bridge.service` on Linux, or
> ending and rerunning the Windows scheduled task (`schtasks /End` then
> `/Run` -- the task is registered `-MultipleInstances IgnoreNew`, so a bare
> `schtasks /Run` while it's already active is simply ignored, not a
> restart) -- that path is a raw stop-then-start with no health gate and no
> coordinated cutover: existing sessions may still reattach after (the
> shutdown path detaches for background recovery, and `KillMode=process` on
> Linux lets a Session Host outlive the frontend), but callers see an
> uncoordinated gap instead of `service restart`/`deploy`'s health-gated,
> zero-downtime handoff.

> **Note:** the payload-local `stop <session-id>` operation stops a *session*,
> not the service. For the daemon, use the literal management command
> `agent-bridge service stop`. <!-- marketplace-isolation: allow service-management -->

> **Windows headless (run whether logged on or not):** by default the Windows
> daemon runs from an *at-logon* scheduled task, so it only runs while a user is
> interactively signed in. For an always-on machine reached over SSH/RDP with no
> persistent session, (re)install with `install.ps1 install -NonInteractive`
> (or `AGENT_BRIDGE_NONINTERACTIVE=1`) to register a **boot-triggered S4U** task
> instead. A working headless registration is preserved across updates. If a
> requested start remains at `267011` (`SCHED_S_TASK_HAS_NOT_RUN`), the likely
> cause is an S4U token-acquisition failure; an update without the explicit
> non-interactive opt-in recovers to the default interactive `AtLogOn` task.
> See the `agent-worktrees:copilot-extensions-setup` skill.

The literal management command `agent-bridge start` (no `service`) runs the <!-- marketplace-isolation: allow service-management -->
server in the **foreground**.
It
is the entry point the service manager invokes, and is useful for debugging.
By default the daemon binds an **OS-assigned ephemeral** loopback port and
advertises it via the routing table (`active.json`); add `--port` / `--bind`
only to pin a fixed port (e.g. for debugging).

```bash
# Foreground (debugging) -- blocks the terminal
agent-bridge start # marketplace-isolation: allow service-management
agent-bridge start --port 9280 --bind 127.0.0.1 # pin a fixed port (default is dynamic) -- marketplace-isolation: allow service-management

# Health check (also shows the bound URL and serving vs selected identity)
agent-bridge status
# Health JSON enriched with CLI-owned `serving_identity`; preserves every `/health` field.
agent-bridge --json status
# Passive health JSON (does not ensure/start the daemon; emits one JSON document).
agent-bridge --json service status

# Version
agent-bridge version

# Purely local executing-CLI contract support, separate from daemon HTTP support.
agent-bridge version --contracts-json
```

`version` keeps its plain `agent-bridge <package-version>` output, even with
global `--json`. Only `version --contracts-json` emits the version-one
`agent-bridge.cli-contracts` declaration, which includes:

```json
{"schema":"agent-bridge.cli-contracts","version":1,"contracts":{"agent-bridge.resume":{"version":1,"capabilities":["exact-worktree-target"]},"agent-bridge.create":{"version":1,"capabilities":["keyed-worktree-writer"]},"agent-bridge.status":{"version":1,"capabilities":["health-json","exact-session-worktree-writer","retained-native-recovery","exact-session-absence","serving-identity"]}}}
```

Select this metadata from the same executable/runtime used for resume, not a
newer payload, a package-version comparison or the resident daemon. It declares
local selector support, not native admission or daemon compatibility; the
existing HTTP capability checks remain mandatory. Discovery allocates nothing
and is not a mandatory per-resume subprocess.

This is provider-first additive support. Existing positional callers remain
supported without migration or deprecation. An older CLI may reject
`--contracts-json` or `--worktree-id` as unknown syntax before dispatch; absent,
invalid or unrecognized contract metadata means unknown exact-selector support.
Callers requiring exact selection must obtain positive support from their
selected CLI or report the unsupported requirement, including after rollback.
They must not silently use positional routing or replay an effectful failure
with older syntax. No ordinary automated caller is migrated by this expansion.

The status contract declares CLI transport only. Passive read and inspection
verbs (`status`, `inspect`, `service status`, `list`, `show`,
`potential-targets`, `sessions`, `targets`, `agents` without `--stream`,
`agent-show`, `machines`, `live-sessions` read modes, `peek`, `presence`,
`usage`, `session-usage`, `read`, `wait`, `result`, `feed`, `attention`,
`pending-queue` without `--reconcile`, and `remote status`/`live-session`/
`events`) do not auto-start or self-provision a daemon by default. When the
service or runtime is absent, they fail fast with structured unavailable status
(`{"status": "unavailable", "reason": "not_running|not_provisioned|unreachable|runtime_not_provisioned", "service": "agent-bridge", "ensured": false, ...}`
under `--json`, or `[UNAVAILABLE]` on stderr in text mode) and exit 1. Pass
`--ensure` to opt in to starting the daemon on a passive read, or `--no-ensure`
to suppress implicit startup on an active verb; `AGENT_BRIDGE_NO_ENSURE=1`
remains supported as a hard no-start override. `--json status` preserves every
field of the daemon `/health` response verbatim and attaches a CLI-owned
`serving_identity` (`schema: "agent-bridge.serving-identity"`, `version: 1`)
block without mutating `/health` on the wire; a successful read is not a
readiness permit. `--json service status` (and `service status --json`) emits
the same single JSON document passively.

**`serving_identity` fields (`status --json` and `status` text):**

- `verdict`: `"match"` (live serving build matches a verified usable installed
  selected slot with no routed active slot mismatch), `"mismatch"` (confirmed
  discrepancy between serving and the installed selected slot or routed active
  slot), or `"unknown"` (missing, unusable, non-local, or incomparable evidence).
  CLI and HTTP protocol skew are reported independently under `comparisons.client`
  and `comparisons.protocol` without overriding the deployment verdict.
- `reasons`: list of machine-readable codes (empty on `"match"`), e.g.
  `serving_older_than_selected`, `serving_source_build_differs_from_selected`,
  `serving_differs_from_routed_active_slot`,
  `serving_passive_differs_from_routed_active_slot`,
  `selected_slot_unavailable`, `selected_slot_unavailable_non_local`,
  `selected_slot_unusable`, `serving_profile_unconfirmed`,
  `serving_version_missing`.
- `serving`, `selected`, `client`: each reports `version`, `package_version`,
  and descriptive `build_label` (`source_profile`, `source`, `profile`,
  `repair`, `unqualified`, or `unknown`). `build_label` is metadata only and is
  never treated as deployment proof: an installed `source_profile` slot serving
  that exact build yields `"match"`, while a `source_profile` daemon whose
  installed selection is unavailable yields `"unknown"`.
- `comparisons`: independent `selected`, `routed_active`, `client`, and
  `protocol` verdicts so an incomparable CLI or non-local host never obscures
  proven facts.
- `relaunch_selection`: read-only summary of installed slot selection
  (`current-version`, `.install-complete.json`, `install-success.json`,
  interpreter) and, on Windows `install-footprint=new`, the authoritative
  `HKCU\...\Run\copilot-extensions-agent-bridge` entry (pointing to
  `worktree-manager footprint convergence --inspect-windows-autostart --json`
  for full Task Scheduler and canonical script verification).
- `adoption`: distinct adoption verdict (`current`, `deferred`, `forwarded`, or
  `unknown`) carrying `install_valid`, `reason`, and a non-forcing
  `owner_action`, so a valid install with a still-serving predecessor is
  reported as `deferred` rather than a failed install. For offline/inactive or
  full probe evidence without starting the daemon, run
  `agent-bridge deploy --reconcile-serving --probe-serving --probe-adoption --json`.
- `return_path`: `null` on `"match"` / `"unknown"`; on `"mismatch"`, points to
  the documented owner path without executing it — `agent-bridge service restart`
  only when the executing CLI matches the local selected slot, or
  `worktree-manager update` (plus `worktree-manager runtime-source reset` first
  when returning from an overridden source policy to the default marketplace
  catalog).

In fleet listings (`agent-bridge list --fleet`), peers that answer with
`unsupported_operation` / `unsupported_version` or lack required capabilities
(`bridge_inventory_v2`, or `bridge_activity` under `--active`) carry an explicit
`peer_mismatch` block under `sources.hosts.<host>` (distinct from
`unreachable_hosts`) and emit a per-peer `[WARN]` line on stderr.

`status <exact-session-id> --full --worktree-writer` uses the existing negotiated
[original keyed-writer inspection](../../../docs/retained-acquisition-writer.md#ordinary-keyed-creation).
Missing daemon support, an ignored query or an unconfirmed original owner fails
without retrying an unpinned session read. Without the option, full and compact
session reads keep their previous behavior. Select positive support from the
executing CLI before requiring these forms; an older CLI's human health line
or absent declaration is not JSON evidence. No old form is retired.

### Remote Venue Parity Acceptance

`parity` creates an isolated bridge session, runs a redacted quality/auth probe,
stops and resumes the session, verifies ACP continuity plus a live resumed
child, completes another turn, and ends the session. (An explicit idle stop may
reap and recreate the child; same-child PID is reserved for the frontend-loss
recovery scenario.) Target identity and
expected workspace/capability are always caller-supplied; no product repo or
credential endpoint is hardcoded.

```bash
# Baseline cwd + repo-local capability + same-child reattach
agent-bridge parity container:example-1 \
  --expect-workspace /workspaces/example-web \
  --expect-capability example-local-skill

# Add credential-consumer checks. Values are captured privately; JSON contains
# booleans only, never tokens or helper output.
agent-bridge parity container:example-1 \
  --expect-workspace /workspaces/example-web \
  --auth \
  --ado-url https://example.visualstudio.com/Project/_git/repo \
  --azure-scope https://storage.azure.com/.default \
  --json

# Narrow no-regression smoke against an explicitly chosen idle CodeSpace.
agent-bridge parity codespace:example-codespace \
  --expect-workspace /workspaces/example-web \
  --expect-capability example-local-skill
```

The command refuses any one-session venue that already has a bridge session
rather than taking it over. Use a dedicated target with no existing session.
`--keep-session` is diagnostic break glass; normal runs always clean up in
`finally` (and retained sessions keep their redacted probe event log).

### Graceful Redeploy (routing table + drain + installer-driven cutover)

A redeploy no longer has to hard-kill live work. Clients resolve the daemon
through a **routing table** (`~/.agent-bridge/active.json`) instead of the <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
static config port: `BridgeClient.from_config()` reads the table first and falls
back to `config.yaml` when it is absent (so the table is inert until a daemon
publishes it). This lets a new daemon come up on a fresh port, the table flip to
it, and the old daemon retire -- with no client ever dialing a dead port.

```bash
# Stop accepting new sessions/turns and wait for in-flight work to settle
# (the busy oracle: streaming turns + active background sub-agents). Bounded by
# --timeout; --force proceeds anyway at timeout. Exit 0 = clean, 2 = still busy.
# Teardown (stop/end) stays permitted while draining (#1755). Set/clear is
# logged; /health exposes a drain{} block; a watchdog auto-releases a stuck
# drain after ~15min so an aborted cutover self-heals (#1757).
agent-bridge drain --timeout 300 # marketplace-isolation: allow deployment-management
agent-bridge undrain # release the gate (rollback) -- marketplace-isolation: allow deployment-management

# Active/passive cutover is an INTERNAL installer seam -- NOT an operator
# command. Do NOT run the bridge deploy seam to ship a build. The canonical
# deploy path is the normal plugin update flow: refresh the payload
# (`copilot plugin update agent-bridge`) and let the plugin's installer reconcile
# cut the daemon over (`scripts/install.sh update`, via the host's plugin-update
# integration or the sessionStart hook). Keep `plugin.json` / `pyproject.toml`
# versions in lockstep (the marketplace keys off `plugin.json`). `deploy` remains
# exposed only for installer internals and recovery:
agent-bridge deploy --recover # heal a prior aborted cutover, then exit -- marketplace-isolation: allow deployment-management
agent-bridge deploy --reconcile-writer [--dry-run|-n] [--json] # owner-led reconciliation of retained stateful cutover.json (verify single writer, retire never-promoted passive, clean exited launch receipts, clear breadcrumb) -- marketplace-isolation: allow deployment-management
```

The installer `update` path performs graceful cutover automatically when a live
daemon is running and the new slot differs from the active slot. This selected
cutover uses the ordinary lifecycle owner's recovery path, without implicit
shell force or strict predecessor admission, then confirms current local serving
readiness. Failure does not fall back to shell drain/stop/start or report update
completion. `AGENT_BRIDGE_ZERO_DOWNTIME`
is accepted for compatibility but is no longer an opt-in switch.

```bash
install.ps1 update    # Windows, from the plugin payload
install.sh update     # Linux/WSL, from the plugin payload
```

> A passive instance (`agent-bridge start --passive`) <!-- marketplace-isolation: allow deployment-management -->
> does not self-publish the
> routing table or bind the credential relay (ephemeral) -- the deploy orchestrator
> flips the table after a health check and calls `/api/v1/relay/adopt` once the
> old daemon releases the relay port. The port-keyed singleton lock lets the
> active and passive daemons coexist on one config dir during the overlap.
> A passive instance also loads no sessions until the routing table names it
> active and the old daemon has exited; until then session requests get a
> retryable 503 `sessions_loading` (`Retry-After: 1`), which `BridgeClient` and
> `acp-connect` retry for up to 300 s, and its `/health` reports
> `sessions_loaded: false` with a `sessions_load_reason`.



```bash
# Run as an ACP agent on stdio (for chat UIs / upstream ACP clients)
agent-bridge agent --agent my-agent # marketplace-isolation: allow provider-startup
```

Presents agent-bridge as an ACP-compatible agent. Upstream ACP clients
connect via stdio and the bridge routes prompts to the named downstream
agent. Used by chat interfaces that speak ACP natively.

### Elevated Agents (Windows)

Some local agents must run **elevated** (admin) -- e.g. an enlistment-based
`base_repo` agent that needs admin plus a build environment. Such a project is
flagged once, at adoption time:

```bash
agent-worktrees register <Project> --base-repo --elevated # marketplace-isolation: allow agent-worktrees-management
```

After that, select the existing profile by its bare name with explicit legacy
selection:

```bash
agent-bridge send <Project> "do the elevated work" --legacy-selector
```

The (non-elevated) primary daemon cannot spawn an elevated Copilot directly, so
for a flagged agent it transparently:

1. **auto-ensures an elevated sub-daemon** -- a second agent-bridge on an
   **OS-assigned ephemeral** loopback port (discovered via its own
   `<config>/elevated/active.json` routing table; dotfiles #694), run elevated
   via a persistent `/RL HIGHEST` scheduled task, isolated under
   `<config>/elevated/`; and
2. **relays** the session to it over ACP-over-WebSocket (the internal
   `acp-connect ws://127.0.0.1:<port>/acp/<Project>` operation, where `<port>` is the
   discovered elevated port). Because the whole sub-daemon
   is elevated, the agent it spawns is elevated too.

This only triggers on Windows when the primary is **not already elevated**; an
already-elevated daemon (and the sub-daemon itself) spawns the agent locally, so
there is no recursion.

**Headless after first use.** The scheduled task is consented **once** (a single
UAC prompt the first time it is registered); every cold start afterwards runs it
with `schtasks /run` -- **no UAC**. The sub-daemon also **auto-shuts-down** after
~10 min with no active sessions (so it does not linger), and the persistent task
restarts it headlessly on the next request. Manage it directly when needed:

```bash
agent-bridge elevated start # marketplace-isolation: allow elevated-management
agent-bridge elevated status # marketplace-isolation: allow elevated-management
agent-bridge elevated stop # marketplace-isolation: allow elevated-management
agent-bridge elevated stop --deregister # marketplace-isolation: allow elevated-management
```

> **Security (v1):** the sub-daemon is loopback-only and bearer-token gated, but
> the token is in a user-readable file, so any same-user process could drive the
> elevated agent. Acceptable on a single-user dev box; hardening is tracked
> separately.

### Config Management

These commands modify **user-level bridge state**, not repository content.
First edit and publish topology through the repository's normal worktree and
contribution flow; then adopt from the canonical checkout to project that
published state into `~/.agent-bridge/config.yaml`. <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->

```bash
# Show current config
agent-bridge config show
agent-bridge --json config show

# Add/update a topology profile for a repo
agent-bridge config adopt --repo /path/to/repo --profile my-profile

# Remove a topology profile
agent-bridge config remove my-profile

# Validate or migrate config (checks file paths, topology completeness, schema)
agent-bridge config validate
agent-bridge config migrate

# Read or set offline new-session mode preference (acp / cli)
agent-bridge config session-mode --json
```

Explicit `--machines-yaml` and `--agents-config` arguments remain exact even
when `--repo` itself is canonicalized to the anchor. If such a path names a
temporary worktree, removing that worktree strands the profile; `config
validate` reports the missing file. Before re-adopting from canonical source
paths, back up the profile stanza in `~/.agent-bridge/config.yaml`, including <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
`default_copilot_args` and `default_env`; adoption replaces the profile and
those spawn defaults must be restored afterward.

For first-time setup, see the `agent-worktrees:copilot-extensions-setup` skill. For
detailed topology configuration, see `plugins/agent-bridge/docs/machine-config.md`.
