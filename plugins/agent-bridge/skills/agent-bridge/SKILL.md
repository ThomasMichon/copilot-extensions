---
name: agent-bridge
description: >
  Persistent Agent-bridge control plane -- send prompts to persistent Copilot
  sessions
  over the local bridge service: local agents, SSH machines, CodeSpaces,
  containers, and live interactive sessions. Use this for live cross-boundary
  communication, not queued task-loop management or the Task tool.
  Trigger phrases include:
  - 'agent-bridge'
  - 'agent-bridge send'
  - 'agent-bridge create'
  - 'agent-bridge status'
  - 'remote agent'
  - 'local bridge agent'
  - 'send to agent'
  - 'bridge to'
  - 'cross-machine'
  - 'container agent'
  - 'external agent'
  - 'inter-agent'
  - 'relay to'
  - 'talk to <machine>'
  - 'send to <machine>'
---

# Agent-Bridge Control Plane

> **Before you start — use the payload-local session command.**
> The agent-bridge session command catalog supplies an exact `argv[0]` owned by
> this plugin payload. Replace `<agent-bridge catalog argv[0]>` in interactive
> bridge operations below with that path; never search `PATH` or substitute a
> same-named command from another payload. Commands explicitly labeled as
> management boundaries remain literal global-wrapper invocations. In
> PowerShell, invoke the catalog path as
> `& "<agent-bridge catalog argv[0]>" <args>`.
>
> Cold legacy first use observes the packaged installation driver's fixed
> `provision` action and works without agent-worktrees. Watch for
> `::agent-provisioning::` on stderr: its status path is driver-owned progress,
> not readiness or an ETA. Let it finish and surface exact failures rather
> than improvising a toolchain install; caller exit does not cancel the owner.
>
> If session-start hooks did not publish the catalog, enumerate installed
> payloads for this plugin and fail unless exactly one exists. Invoke that
> payload's `bin/agent-bridge` on POSIX or `bin\agent-bridge.cmd` on Windows
> directly; never stamp or choose a global wrapper just to recover an in-session
> command, and never choose the first match from multiple marketplaces.

The session-start catalog is intentionally a **static breadcrumb**, not a
topology snapshot. It maps the logical command to its owning payload and may
eventually name stable machine/repository pivots, but it never enumerates
worktrees, sessions, or other fast-changing state. Use
`<agent-bridge catalog argv[0]> list --active --fleet --json` to find active
conversations at the point of use.

## Unexpected behavior is a troubleshooting event, not repair authorization

An isolated disconnect caused by a network disruption or a daemon restart during
a plugin update is **expected**. Preserve and resume the **same** session. If its
state is unclear, use `<agent-bridge catalog argv[0]> peek <sid>` first; do not assume it is wedged
and do not clear, end, or replace it.

For genuinely **unexpected** bridge, provider, or session behavior -- a resume
that fails or does not settle promptly, a 409/500/503, repeated disconnects, an
apparently aborted turn, a relay/auth failure, or a session whose state does not
match the client result -- invoke and follow the
**`agent-bridge-troubleshooting` skill first**. It is the operational guidebook;
do not improvise recovery from this command overview.

A `carrier_unavailable` error, EOF or transport timeout does not establish that
the hosting Bridge is down or its session is absent. Report the failed boundary
and leave unobserved remote state unknown. A reconnectable transport is not
permission to resend a possibly accepted prompt; follow the troubleshooting
guide's acceptance and retry distinction.

The default response is **preserve and file**, not diagnose or repair:

1. Preserve the existing session and report/file the exact command, error, and
   already-visible state in the owning tracker. A client disconnect does not
   prove the remote turn stopped, and an isolated expected disconnect is not a
   bug by itself.
2. Unless the operator explicitly requested diagnosis or remediation, **stop
   there**.
3. When diagnosis is requested, use the guidebook's read-only sequence:
   `<agent-bridge catalog argv[0]> status <sid>`, a bounded
   `<agent-bridge catalog argv[0]> read <sid> --tail N`, then `peek` / persisted traces as
   applicable. Mutating steps still require explicit authorization.

Do **not** stop/end/recreate a session, start a replacement session, restart or
update the shared daemon, kill processes, stop/start a provider target, or edit
bridge state merely to clear an error. A daemon restart is not a session-repair
primitive and can affect unrelated work. Likewise, a CodeSpace resume/create
that takes multiple minutes is **abnormal evidence to diagnose**, not "known"
or expected latency to normalize.

## Agent-Bridge vs Internal Sub-Agents -- READ THIS FIRST

**agent-bridge is NOT the Task tool.** They solve completely different
problems:

| | agent-bridge | Task tool (sub-agents) |
|---|---|---|
| **What** | Communicates with persistent Copilot sessions outside this turn: local bridge agents, SSH machines, CodeSpaces, containers, or live interactive sessions | Spawns local background agents in **this session** |
| **How** | Exact conversation `send`, or explicit legacy profile/venue selection | `task` function call in your response |
| **Transport** | Local bridge service + local process / SSH / provider namespaces / live-session inbox | Local subprocess |
| **Scope** | Durable cross-session or cross-venue work | Same machine/session only |

**Rule:** When asked to "talk to", "send to", "relay to", or "communicate with"
a named bridge agent/venue, use the Bridge CLI, not the Task tool. For an
existing conversation, copy its ID or worktree handle from `list`. Use the
same `read` and `send` commands for CLI and ACP conversations:

```text
<agent-bridge catalog argv[0]> read ID --host HOST --all-projects
<agent-bridge catalog argv[0]> send ID "prompt" --host HOST --all-projects --no-wait
```

Omit `--host` for a local conversation. Omit `--all-projects` if the target
is in the current project. `--machine` filters results; it does not select
a transport. An accepted send with an unavailable result is not a failed send.

A `live:HOST:PROJECT:WORKTREE` address is for [peer messaging](references/agent-messages.md),
not inventory selection. Use `send` with that address and no `--host`,
`--all-projects`, `--machine` or `--bridge` flags. The address supplies the route.

For topology/profile/venue matching and its existing implicit startup,
use `send <agent-name> "prompt" --legacy-selector`. Never use the
Task tool for live cross-boundary communication -- it cannot
reach those bridge venues.

When the selected CLI's `version --contracts-json` declares
`agent-bridge.potential-targets` version 1, use
`<agent-bridge catalog argv[0]> potential-targets --json` for cached potential
placements in the current project, or add explicit `--all-projects`,
`--machine` and `--namespace` filters. This read does not ensure a daemon,
refresh providers, check credentials or allocate a conversation. Missing or
stale sources remain incomplete; unknown assignment never means free.
Every placement still needs its existing owner's current creation or resume
admission. Older daemons refuse this additive read without an active-discovery
fallback. If the CLI declaration is absent, this optional passive read is
unavailable; do not substitute active discovery.
See [potential placements](../../docs/target-inventory.md#potential-placements).
Use `list` or `show` for actual conversations. The existing `targets` command
keeps its mixed inventory and cold-discovery behavior.

Run `<agent-bridge catalog argv[0]> agents` to see the existing provider-discovery inventory. If
your deployment includes a deployment-specific adapter skill (e.g.
`multi-machine system-agent-bridge`), it will list the concrete machine and agent
names for your environment.

### Responsibility boundary

- Use a native Task sub-agent for bounded work inside the current session.
- Use agent-bridge when the caller must converse with, steer, wait on, or take
  over a live agent across a repository, worktree, machine, or venue boundary.
- Use **`agent-dispatch:agent-dispatch`** when the durable task record, atomic
  claim, retry/supervision state, or eight-state task lifecycle is the product.
  A dispatched worker may be embodied through agent-bridge, but the queue owns
  the task and agent-bridge owns only the live conversation transport.

These are transport and durable-state distinctions, not a policy on whether
arbitrary work should be delegated. For explicitly requested dedup-safe
open-ended task selection, use **`agent-dispatch:pick-and-claim`**.

### Relay Chain Pattern

When relaying a message through multiple machines (A -> B -> C), each
hop uses the payload-local `send` operation on **its own local bridge** to reach the
next machine. The chain is:

```
Machine A: <agent-bridge catalog argv[0]> send agent-on-B "relay this to C" --legacy-selector
Machine B: <agent-bridge catalog argv[0]> send agent-on-C "the message" --legacy-selector
```

Each machine's bridge manages its own outbound connections. Do NOT
create all sessions from one machine (that's a star, not a chain).

The bridge is the inter-agent communication service. It manages
persistent sessions with agents running on any configured machine
via local subprocess or SSH transport.

## Service Architecture

Each machine runs its own agent-bridge instance. By default it binds an
**OS-assigned ephemeral** loopback port and advertises the actual port via its
routing table (`active.json`), so nothing well-known is reserved and there is no
Windows/WSL port collision to design around (dotfiles #694); clients discover
the port (`<agent-bridge catalog argv[0]> status` prints it). The topology
is a mesh -- each instance manages outbound connections to other machines
via SSH. Sessions are persistent (SQLite-backed) and survive service
restarts.

Runs on **Windows** (scheduled task + PID file), **Linux/WSL** (systemd),
with macOS support planned.

**Installed as plugin:** Part of the `copilot-extensions` marketplace
plugin. Source code lives in the installed plugin directory at
`~/.copilot/installed-plugins/copilot-extensions/agent-bridge/`.

**Config lives at:** `~/.agent-bridge/config.yaml` (topology profiles <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
pointing to optional `machines.yaml`; the roster is derived from it when present.
Provider namespaces from `~/.agent-bridge/providers.d/` work without a topology.) <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->

### Repository edits vs configuration adoption

The payload-local `config adopt` operation is a **machine-local projection
command**. It reads
repository topology and writes the current user's `~/.agent-bridge/config.yaml`; <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
it never edits, publishes, or deploys repository files.

When topology or purpose-built agent definitions must change:

1. use `config show` to identify the actual `machines_yaml` / `agents_config`
   source paths;
2. edit that repository source in its normal isolated worktree;
3. publish and merge through that repository's contribution flow;
4. deploy or sync the canonical checkout on the target machine;
5. run `config adopt` only if the user-level projection needs to be created or
   refreshed, then restart the service when instructed.

Persistent profiles must point at a canonical checkout, not a disposable
worktree. In-repo topology auto-discovered from `--repo <linked-worktree>` is
canonicalized to the anchor. A stateless harness may instead inherit
`machines.yaml` from its bound knowledge/state root, and explicit
`--machines-yaml` / `--agents-config` paths always remain exact. Any of those
external paths can become invalid if it names a disposable worktree; `config
validate` reports the missing file.

Before repairing a profile with `config adopt`, back up its topology-profile
stanza in `~/.agent-bridge/config.yaml`, including `default_copilot_args` and <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
`default_env`: adoption replaces the named profile rather than merging those
spawn defaults. Re-adopt against canonical source paths, then restore any
recorded defaults.


## New-session mode preference

Before a **new** launch, consult the native owner instead of asking the operator
to choose ACP versus CLI. An explicit task mode wins. First confirm support
against the **selected runtime**, not the skill payload or package version:
`<agent-bridge catalog argv[0]> config session-mode --help` must advertise
`agent-bridge.session-mode/v1`. If an older runtime rejects this verb or reports
another contract, report unsupported preference capability and the need for an
authorized runtime update. Do not guess a mode, ask a routine mode question,
automatically update/restart, or replace a retained session. Previously supported
operations on existing sessions remain available. Once supported, read:

```bash
<agent-bridge catalog argv[0]> config session-mode --operator-repo "<absolute-config-repo-root>" --repo example --venue codespace --default acp --json
```

Omit `--operator-repo` when no operator configuration repository is configured.
Set on the operator's behalf only at an explicit destination. For machine-local
global/venue policy and readback:

```bash
<agent-bridge catalog argv[0]> config session-mode --machine-local --set acp --json
<agent-bridge catalog argv[0]> config session-mode --machine-local --venue codespace --set cli --json
<agent-bridge catalog argv[0]> config session-mode --venue codespace --json
```

For versioned policy, replace `--machine-local` with `--operator-repo
"<absolute-authorized-config-worktree-root>"`, resolved through that repository's
workspace owner; never guess or edit an anchor. Publish through its normal flow.

Missing optional files select ACP; unreadable or malformed present policy is an
error, not permission to ask a mode question or switch modes. `--default` is
only an adopter fallback: it never overrides an operator's global preference.
Do not offer a switch after inventory, CI, provisioning or launch failures;
follow the owning troubleshooting procedure. Safety and administrative approvals
are unchanged.

The resolver reads operator repository policy, then current checkout policy,
then the active service configuration, then the fallback. Within each owner:
repository+venue > repository default > venue > global. Repository names match
exactly and case-sensitively; venues are `codespace`, `container`, `ssh`, `local`.
It reports the effective mode and attributable file/scope. Canonical
`.copilot-extensions/agent-bridge/config.yaml` wins over legacy
`.agent-bridge/config.yaml`; explicit marketplace overlays retain their existing
precedence. See [session-mode configuration](references/session-mode.md).

Use the existing ACP launch for `acp`. For `cli` on CodeSpace, trusted-container
or SSH targets, use existing explicit `create <venue-target> --cli --detach`
when coordinating hands-off, not attached observation. For local CLI creation,
use the existing `agent-worktrees:worktree` / `copilot` launch owner, not a
fabricated Bridge `local:` CLI target.
CLI is session instantiation, not another transport or a requirement for a human
to watch it. Both modes retain Bridge/provider/SSH/authentication/claims.
The helper does not change `create`/`send` semantics: callers apply the result
only when instantiating a new session. Existing `send`/`resume` retain their mode,
identity and custody; never replace a session to apply a changed preference.

## CLI Commands

Use `list --json` for project-scoped conversation discovery and `show ID --json`
to inspect one exact workspace/native/managed identity from that projection.
`list`, `show` and `potential-targets` accept `--project REPO` (`-p`) before or
after the verb. To discover project names, run `list --all-projects --json` and
read each row's `project`, `machine` and `namespace` (the venue kind); text
output adds `project=` in cross-project views. An empty project-scoped `list`
prints a hint to drop `--project` and retry with `--all-projects` or `--fleet`
(`--fleet` is `list`-only).
Use `list --active --fleet --json` for active conversations across the declared
fleet. It requires the serving daemon's `bridge_activity: 1` and `bridge_fleet: 1`
capabilities. An explicit `--project` retains project scope; otherwise `--fleet`
spans projects. Keep required exclusions with `--exclude-host NAME`: excluded,
unreachable and unsupported venue sources remain explicit, never zero.
`active: null` is unknown, and an extension PID alone is not activity proof.
The new flags refuse unsupported peers rather than using legacy liveness.
Dormant anchors and removed-worktree history stay out of `list`; use
`list --archived --json` (local coordinator only, requires `bridge_archive: 1`)
to read finalized and archived owner records and their session metadata explicitly. Rows
carry `archived: true|false`; unknown liveness remains `live: null` and is not
classified as archived. Failed owner reads remain incomplete source evidence.
Both preserve source failures and never ensure the daemon, hydrate metadata or
start/resume a conversation. Use `--all-projects` deliberately for cross-project
lookup, and repeat `--host HOST` for selected remote Bridge hosts. Multiple
matches refuse rather than guess. Inspection is not lifecycle admission; plain
stop/end commands retain their existing selectors during this transition. `show` requires
`bridge_inventory: 2`; version 1 still supports `list` but cannot confirm that a
managed alias is absent. See the
[inventory contract](../../docs/target-inventory.md#exact-conversation-inspection).

Use `resume ID` to select a workspace conversation through that same
project scope and pin its native identity during resume. The serving daemon
must support `bridge_inventory: 2` and `worktree_exact_resume: 1`.
Hosting retains the existing explicit choice: ACP by default, `--cli` for the
native CLI/mux owner. The native owner refuses a changed head, pending handoff
or conflicting live holder. This caller never ensures a daemon,
initializes an empty singleton or falls back to another selector.
Use original writer/recovery inputs or takeover controls through their existing
contracts without `--bridge`; they cannot be combined. `--bridge` explicitly
selects the default exact mode; `--legacy-selector` selects the original
session, singleton or agent/profile contract. Standalone and remote
Bridge-host lifecycle selection need their own providers. See
[exact workspace resume](../../docs/target-inventory.md#exact-workspace-resume).

Existing strict and hosting-fenced resume forms keep their original selectors
by default, including calls from older or still-running producers. Add
`--bridge` explicitly to combine exact selection with `--strict` or
`--require-agent-hosting`; the hosting fence remains enforced.

Use `read ID` for one bounded, cursor-neutral result snapshot of an
exact local conversation, or `wait ID --json` to observe that same
conversation until idle, terminal state, identity change or command timeout.
These ordinary defaults require `bridge_inventory: 2` and
`result_native_identity: 1`, share `show`'s project scope and refuse
missing/ambiguous evidence without legacy fallback. They pin the native
conversation as well as its managed or registration ID.
Owned exact reads omit content whose native origin is unconfirmed and report
reduced fidelity; legacy reads retain their existing history.
Represented exact reads refuse aliased history whose native content origin is
unconfirmed. The wait deadline covers selection, capability checks, reads and
retry delays; a timeout does not confirm idle or message consumption.
Add `--host HOST` to select one configured host through `remote_native_result: 1`,
pinning its result owner and native ID. They never follow a successor, hydrate
metadata or resume a conversation. A wait result is observation, not
message-consumption evidence.
Explicit event/history, receipt, attention and `--no-follow` options retain
their existing operations. Use `--legacy-selector` for the previous ordinary
selector and delivery cursor. `--bridge` explicitly forces exact selection
and refuses incompatible specialized options. See the
[observation contract](../../docs/target-inventory.md#exact-local-conversation-observation).

Use `read SESSION --message-id N --json` to inspect one original admitted live
message and its receipt without moving a cursor or delivering it again.
`message_body` contains the bounded input, not a reply or proof of understanding.
The provider must advertise `live_message_inspection: 1`; older providers keep
the receipt and report the body as `unsupported_by_daemon`. Exact inspection
does not follow aliases to a later message. A miss reports
`not_found_for_exact_session`, not non-admission. Control bodies are withheld.
The body defaults to 4,000 characters; `--max-text-chars` also bounds it,
up to 20,000. Read the truncation metadata before treating the returned prefix
as complete. After the session's live registration is gone, the same command
reads only the retained receipt and body for that exact session
(`live_registration: not_found`) and exits 1 when neither remains.
See [message inspection](../../docs/delegation-contract.md#original-admitted-message-inspection).

Use `send ID "prompt"` to submit an ordinary prompt through the same
exact local selector. It never ensures, resumes or replaces a conversation.
The existing managed turn owner or registered inbox rechecks native identity
at admission; registered sends additionally require `live_exact_send: 1`.
This exact mode supports prompt files/stdin, JSON, `--no-wait` and an original
idempotency key, not alternate delivery, reply waits or lifecycle controls.
An unknown result retains the selected identity and original key; do not resend.
Use `--legacy-selector` for prior agent/profile matching and implicit resume.
Explicit specialized options retain their existing operation unless
`--bridge` forces exact selection. Never retry a refused or unknown exact send
automatically through a legacy selector.
See the [send contract](../../docs/target-inventory.md#exact-local-ordinary-prompt-submission)
for owner-specific receipts, refusal and rollback.

Automated callers that must preserve the prior observation operation across
CLI upgrades can set `AGENT_BRIDGE_LEGACY_OBSERVATION=1` only in the read/wait
child's environment. Older CLIs retain that operation without new syntax;
explicit `--bridge` overrides this compatibility default on the new CLI.
Do not use it as an automatic fallback after an exact operation fails.

Add `--host HOST` for one configured host. Managed sends require
`remote_native_prompt: 1`: JSON and `--no-wait` return admission, while default
text waits for the exact turn's bounded completed result, not an event stream.
Exact registered inboxes require `remote_exact_live_prompt: 1` and always return
admission only, including default text. They support `--sender`, not
`--reply-to`; no reply address is inferred. Their `accepted` outcome and message
ID do not prove consumption or completion. Feed expansion remains unavailable.
Retain the reported host, session, sender and invocation key after uncertainty;
inspect the original message and do not resend. See the
[explicit-host send contract](../../docs/target-inventory.md#exact-explicit-host-prompt-submission).

Conversation commands connect to the local agent-bridge HTTP API; the service must be
running (`agent-bridge start`). <!-- marketplace-isolation: allow service-management -->
`config session-mode` is offline and does not start or restart a service.
The essential one is **send**:

```bash
<agent-bridge catalog argv[0]> send <exact-workspace-or-conversation-id> "<prompt>"
<agent-bridge catalog argv[0]> send <agent-profile> "<prompt>" --legacy-selector
<agent-bridge catalog argv[0]> agents              # list cwd-project agents
<agent-bridge catalog argv[0]> machines            # list cwd-project machines + SSH readiness
<agent-bridge catalog argv[0]> --json agents       # --json is a TOP-LEVEL flag -- it must come
<agent-bridge catalog argv[0]> --json machines     # BEFORE the subcommand, not after it; `agents --json` fails
<agent-bridge catalog argv[0]> --project <repo> agents
<agent-bridge catalog argv[0]> agents --all-projects
```

Core service setup is standalone. Optional sibling providers compose through
their own manifests/CLIs; if `agent-codespaces` or `agent-containers` is absent,
the corresponding namespace is simply absent.

The full command reference -- `send` (sync/async, sessions, timeouts), agent
and machine listing, session management, config adopt/show, and service
control -- is in [references/cli-commands.md](references/cli-commands.md).

For first-time setup, see the `agent-worktrees:copilot-extensions-setup` skill; for topology
configuration, see `plugins/agent-bridge/docs/machine-config.md`.

## Common Patterns

### Quick Remote Agent Interaction

```bash
# Ask a remote agent to check something
<agent-bridge catalog argv[0]> send server-wsl "Check disk space on /data" --legacy-selector

# Ask another agent to run a command
<agent-bridge catalog argv[0]> send workstation-wsl "Run the test suite" --legacy-selector
```

### Multi-Turn Conversation

```bash
# Start a session
<agent-bridge catalog argv[0]> send dev-wsl "Set up a new project" --no-wait --legacy-selector

# Check sessions to get the ID
<agent-bridge catalog argv[0]> sessions --status running

# Send follow-up
<agent-bridge catalog argv[0]> send <session-id> "Now add the test framework"

# Stopping is not concluding: stop the process, keep the conversation resumable
<agent-bridge catalog argv[0]> stop <session-id>

# Conclude (`end`) only during that worktree's finalization or an explicit
# successor handoff; `end` deletes the retained Bridge session and events.
```

### Checking What's Running

Use `list` for the caller's project bridges, including dormant worktree
conversations, or `list --active --fleet --json` for active fleet discovery.
Select particular remote Bridges with repeatable `--host` instead of `--fleet`.
`live-sessions` listing is deprecated. Its registered-only JSON and control
operations remain compatible during the supported transition; the old
`--all-sources` adapter still uses the common projection. Do not count
registered rows or surviving extension processes as active Copilot sessions.
Check `complete`, `activity_complete` and per-host source evidence; a listed
conversation may have unavailable control or unknown activity.
These new reads never ensure a service. See
[conversation inventory](../../docs/target-inventory.md#conversation-inventory)
for the versioned envelope and supported rollback.

```bash
# See active conversations across declared sources
<agent-bridge catalog argv[0]> list --active --fleet --json
```

### Reading liveness -- `stalled` is usually deep thinking, NOT a wedge

`status`/`sessions` may show a `Liveness: stalled` (or a `[stalled]`-ish
"no output for a while") signal on a RUNNING session. **`stalled` means "no ACP
frame for `_STALL_AFTER_S` (5 min)", not "dead".** Modern models think silently
(no frame, no tool call) for **3-4 minutes** on a hard step -- live traces show
single reasoning turns of 191-223s. So a `stalled` session is *most often a
healthy deep-reasoning turn*, not a wedge.

- **Do NOT reflexively `end`+`create` (or `send` a fresh prompt) on `stalled`.**
  That is the "host got impatient and recreated a working session" anti-pattern.
- **First, give it time and re-check** -- a deep think resolves on its own; the
  daemon only *acts* on a stall after the far larger `live_stall_interrupt_after_s`
  (default 900s / 15 min), and even then it gracefully interrupts the turn
  (keeping the session), never respawns. A **reattached** still-thinking turn is
  likewise left alone until 900s (dotfiles#1276), so the bridge will not land it
  IDLE under you.
- Only treat it as a genuine wedge if it stays silent well past 900s, or the
  transport is actually gone (`disconnected` / `stopped` from connection loss --
  and even then, **`send` to reattach**, don't recreate; see below).

### Answering a dispatched agent's questions (elicitation backstop)

A dispatched agent can **reach for help** mid-turn via `ask_user` (a form
question). The bridge does **not** auto-answer -- it *parks* the turn and waits,
exactly as an interactive Copilot waits at its terminal. **You (the host) are
the human it reached for.** A parked question sits forever until you answer, so
watch for it and unblock it:

```bash
# `status` surfaces a parked question as an ASK: line with its fields + the
# exact command to answer:
<agent-bridge catalog argv[0]> status <sid>
#   ASK:     Which database engine should I use?
#            fields: db*=postgres|mysql|sqlite
#            answer: `<agent-bridge catalog argv[0]> answer <sid> --field <key>=<value> …`

# Answer it -- the agent's turn then continues:
<agent-bridge catalog argv[0]> answer <sid> --field db=postgres
# multiple fields: repeat --field; complex/typed values: --json '{"port": 5432}'
# not going to answer: --decline (agent proceeds without) or --cancel
```

- `--tool-call-id` is only needed when **several** questions are pending at once
  (status lists each id); with one parked question it defaults automatically.
- Answering is the RIGHT move -- prefer it over `end`+`create`. A parked
  `ask_user` is the agent asking for a decision, not a wedge; recreating the
  session throws away its in-progress work.

**Guidance for the remote/dispatched agent (fold into its prompt for
consequential work):** *"You are running dispatched via agent-bridge with a host
watching. When you hit a genuine decision point or are blocked on missing
info/permissions, use `ask_user` to reach for the host rather than guessing or
autopiloting down a risky path -- the host will answer. Do NOT use `ask_user` for
routine choices you can make yourself; reserve it for decisions that are
expensive to get wrong."*

### Context Window Monitoring

The `CONTEXT` column in the payload-local `sessions` output shows token usage as a
fraction with percentage (e.g., `110k/200k (55%)`). This measures context
capacity, not task progress. Startup instructions, retained conversation and
repeated experiments can fill a window without advancing the assigned outcome.

For detailed usage on a specific session:

```bash
<agent-bridge catalog argv[0]> session-usage <session-id>
```

This shows the full usage snapshot: context size/used/percentage, model,
turn count, and a visual bar.

The REST API equivalent is `GET /api/v1/sessions/{id}/usage`.

### Process stop, resume and context continuity

Before stopping or recovering a session, read
[stop and resume](../../docs/session-stop-and-resume.md).
"End the session" means stop the Copilot process, not delete the Bridge row or
conclude its durable conversation. Use graceful CLI/ACP exit first; force-stop
the exact process only when graceful operations fail and authority covers it.
Verify process exit separately from client disconnection or Bridge status.

Resume the same worktree head, or the last-known current conversation for an
anchor or arbitrary working directory. Retain the native ID and hosting mode.
Use [exact workspace resume](../../docs/target-inventory.md#exact-workspace-resume)
when supported; an unknown outcome is not permission to create a replacement.
Bridge `end` deletes retained Bridge state and is not the ordinary stop path.

For context pressure, first use the session's supported same-owner context
continuity. Let the remote owner checkpoint its objective, progress, approvals,
holds and live obligations. Do not prescribe a fixed percentage at which to
delete or replace its session.

Use the `context-handoff` skill for an explicit successor transfer or when
same-owner continuity is unavailable. Preserve the predecessor and continuation
until the lifecycle owner records the accepted successor and two-way lineage.
Do not use `end` plus `create` as a handoff shortcut. A new conversation is a
last resort, not routine context management; conclusion belongs to explicit
handoff or worktree finalization.

**Assess progress against the assignment:** identify the remaining acceptance
criterion, latest meaningful result and next expected evidence. A failed
experiment can make progress by eliminating a hypothesis; a completed child PR
does not necessarily complete its parent. Separate productive work from
unchanged repetition, required review, operator decisions and unavailable
infrastructure. Do not rank agents' progress or infer completion from context
percentage, token totals, session age or status-message frequency.

## Dispatching Long Autonomous Work (build / test / PR)

When you hand a multi-step, long-running job (build → test → commit → PR) to a
remote or CodeSpace agent, the robust pattern is **fire a complete prompt,
monitor cheaply, resume on drop** — because you cannot steer a session mid-turn
and long sessions can drop.

### 1. Deliver the prompt intact

A multi-line prompt passed **on the command line** can be mangled before the
agent ever sees it (silent non-compliance — the agent acts on a partial
instruction). Two failure modes on Windows:

- The `.cmd`/`.ps1` shim forwards args via `%*`/`$args`, which re-tokenizes a
  multi-line prompt.
- Even calling the venv module directly with a here-string, PowerShell's
  native-argument construction **breaks at the first embedded double-quote**
  (`"`) in the prompt: the quote closes the wrapping and the remainder
  word-splits into stray argv tokens (you get `unrecognized arguments: …`).

**Most robust — pass the prompt via `--prompt-file` so it never transits argv.**
Write the prompt to a file (or pipe it on stdin) and hand `send`/`create` a path;
`-` reads stdin. Quotes, newlines, em-dashes, backticks — all preserved verbatim:

```powershell
# From a file:
Set-Content -Path .\dispatch.md -Value $prompt -Encoding UTF8
& "<agent-bridge catalog argv[0]>" create --no-wait <agent> --prompt-file .\dispatch.md

# ...or straight from stdin:
$prompt | & "<agent-bridge catalog argv[0]>" create --no-wait <agent> --prompt-file -
```

Do not bypass the payload command with a legacy venv path for inline prompts.
Use `--prompt-file` with a file or stdin so payload ownership and argument
boundaries are both preserved.

### 2. You cannot steer a running session — front-load everything

- `send` to a **running** session is **rejected**; the only way to end a stuck
  turn is to kill its tool call, which wedges/collapses the session. So the
  *initial* prompt must be **complete and autonomous**: all rules, env caveats,
  and the finish line (commit / push / PR). Don't plan to "correct it later".
- Make the prompt **idempotent / resumable**: "inspect git state and any existing
  PR first and continue from there; don't redo finished steps."
- Tell the agent to **push early and often** (after build, after tests) so
  progress survives a drop, and to emit **structured progress markers** —
  `PROGRESS build=ok`, `PROGRESS tests=ok n=<count>`, `PROGRESS commit=<sha>`,
  `PROGRESS pr=<id>` — which the bridge captures (latest value per key) and
  surfaces in `<agent-bridge catalog argv[0]> status <sid>` under **Progress:**, so you get
  ground-truth milestones (did it build? push? open a PR?) without grepping the
  feed or shelling into the host.

### 3. Monitor cheaply — through the bridge, at phase boundaries

- Prefer `<agent-bridge catalog argv[0]> status <sid>` — one compact screen with the session
  state, the **in-flight tool + elapsed** (so you can tell a busy agent from a
  hung one), and your cursor lag (`behind` N events). It surfaces the
  tool-progress liveness that a plain `read` cannot see.
- To peek at recent output without disturbing the live cursor, use a
  cursor-neutral incremental read:
  `<agent-bridge catalog argv[0]> read <sid> --tail N` (last N
  events) or `--since <id>` (only-new after an id). These replace the old
  `--range A:B | tail` slice-the-whole-feed workaround.
- Do this at the *expected* phase boundaries (after setup, build ETA, test ETA) —
  **not** continuously, and **never** dump the whole feed into your context.
- Use `CONTEXT` % for capacity planning only. Use criterion-linked results and
  changed evidence for progress; unchanged polls are not new outcomes.
- **Get durable ground truth from the work's source of truth** (the git remote /
  PR API), **not by shelling into the agent's host.** SSHing a CodeSpace that has
  an active dispatch competes with the dispatch's own SSH/ControlMaster
  connection and can collapse the session — reserve host SSH for a *stopped*
  agent.

### 4. Resume on drop is routine, not exceptional

A **service (daemon) restart mid-dispatch is now survivable**: a streaming
`send`/`read`/`wait` detects the disconnect and **reconnects automatically**,
resuming from the caller's acked delivery cursor — it no longer hard-fails with
`Cannot connect`. On the bridge side, the session is rehydrated from SQLite
(an interrupted turn is marked as such), and the next `send --legacy-selector` to that session
**auto-resumes** the remote agent (`load_session` re-attaches to the persisted
ACP/Copilot session) before delivering the prompt.

Longer/other drops (especially CodeSpace) can still strand a session —
`gh cs ssh` tunnel lifetime, relay credential TTL, CodeSpace idle timeout. A
session the bridge marks `stopped` because it **lost the connection** to the
child is **not** gone: its session host keeps the child alive. **Resume it with
`send --legacy-selector`** — the bridge reattaches to the surviving child (adopts the same ACP
session id — no respawn) and delivers the prompt. Do **not** reflexively
`end`+`create` a connection-loss stop; that throws away a live, resumable child
and its in-flight work. If the state is unclear, run
`<agent-bridge catalog argv[0]> peek <sid>`;
then resume the same session and verify the resumed turn did real work.

**Stale-cancel on the first reattached turn.** If a session was `stop`ped (or
severed) *mid-turn*, that turn may have been cancelled with an ACP
`session/cancel` (an explicit stop, a stall-heal, or a redeploy). On reattach
the child can surface that **stale cancel** as the first turn's result —
`Operation cancelled by user` + an empty `end_turn` — even though your new prompt
was accepted. This is a **host/bridge-injected cancel draining**, not agent
misbehavior and not a categorical "stopped resume does no work". The cancel
drains after one turn, so the fix is still legacy continuation — **`send --legacy-selector` again**, and the
now-idle session continues normally:

```bash
<agent-bridge catalog argv[0]> send <sid> "<same idempotent prompt>" --legacy-selector   # first turn ate the stale cancel; this one runs
```

If it **keeps** cancelling, preserve the session and diagnose it with
`agent-bridge-troubleshooting`; stop and resume the same conversation per
[stop and resume](../../docs/session-stop-and-resume.md). A daemon restart that
shows an old session as "active" is evidence to diagnose, not a reason to end
it. Replacement (`end` then `create`) is a last resort only when the retained
conversation cannot be recovered, or for an explicit successor handoff, under
separate operator authorization -- never a routine fix.

> **Fixed in 0.4.0-dev206 — the idle-gap variant.** A distinct root cause used to
> produce this exact symptom *without any stop, reattach, or redeploy*: the first
> resend on a session that had simply **been idle longer than
> `live_stall_interrupt_after_s`** (default 900s) phantom-cancelled, and every
> resend re-cancelled until one happened to land. The live-stall watchdog
> (`reconcile_wedged_running`) measured the brand-new turn's silence from the
> *previous* turn's last frame — the whole idle gap — and interrupted it before
> it emitted anything. `submit_prompt` now resets the stall clock at turn start,
> so a fresh turn is measured from its own start. If you are on **dev206 or
> later**, a resend after a long idle gap just runs; the "send again" dance below
> is only for the genuine mid-turn reattach-drain case above.
> (test-chamber #4122 / #2817.)

> A **distinct** cause of the same `Operation cancelled by user` string is a
> permission/`ask_user` request the headless client can't get answered: the
> parked request resolves to `cancelled` at teardown. That path shows a
> permission/`ask_user` event *before* the cancel (the reattach case shows none)
> and is avoided by dispatching with `--allow-all`. End+create won't help it;
> re-dispatch with tools pre-authorized.

Because the prompt is idempotent and the agent pushed incrementally, the new
session continues from the remote with minimal rework.

## Delegating an Effort Slice (multi-agent coordination)

When an **effort** (see the `efforts:planning-efforts` skill) is worked by more than one
agent, agent-bridge is the dispatch layer and the **effort README's
`## Coordination` section** is the shared contract. The git mechanics are turn-key
helpers in the **`agent-worktrees:git-collaboration`** skill -- this section is
only the *choreography*; it adds no new mechanics.

> **A delegate is a real agent-bridge session, not a Copilot sub-agent.** Each
> delegate is a separate Copilot CLI session (local or SSH) with **its own
> worktree** that can `git commit` and ff-push. In-process sub-agents (the Task
> tool) share your context, have no branch of their own, and cannot take a slice.

Two topologies -- pick per how interdependent the slices are:

### A. Shared feature branch (interdependent slices)

The slices must integrate before any can merge, so they share one branch and the
**host owns the PR**.

1. **Host** publishes the shared branch from its worktree:
   `agent-worktrees git feature-branch <name> --push`. <!-- marketplace-isolation: allow agent-worktrees-management -->
2. **Host** dispatches each slice with a complete, idempotent prompt (per
   *Dispatching Long Autonomous Work* above) that tells the delegate to:
   - sync to the branch -- `agent-worktrees git feature-branch <name> --sync`; <!-- marketplace-isolation: allow agent-worktrees-management -->
   - do its assigned `## Coordination` section, committing on its worktree branch;
   - **write back its slice of the effort README**;
   - hand off -- `agent-worktrees git merge-to-feature <name>` (ff-pushes). <!-- marketplace-isolation: allow agent-worktrees-management -->
3. **Host** syncs forward as slices land (`git feature-branch <name> --sync`),
   journaling each dispatch + landing in the effort.
4. When coordination is done, **only the host** opens the PR(s) from the shared
   branch. Delegates never open or merge PRs, and never force-push it.

### B. Independent worktrees, per-slice PRs (well-componentized work)

When each slice leaves the default branch **green on its own**, skip the shared
branch: each delegate works in its **own** worktree and opens its **own** PR
(its repo's normal `create-pr` flow). The host watches remote PR state to
sequence follow-ups -- it sees the merge land and moves to the next task. Use
this only when the pieces are truly independent; otherwise use topology A.

### Either way

- Keep the effort README **ahead of the conversation** -- dispatches, landings,
  and blockers are journaled there so a fresh host (or a recovering one) resumes
  from the file. Batch effort edits (each costs a PR) per the `efforts:planning-efforts`
  in-flight discipline.
- Clean up dispatched worktrees afterward (see *Remote Worktree Lifecycle* below).

## Agent Names

The agent roster is **derived from topology** — `machines.yaml`'s
`control_plane.project` (one control-plane agent per machine × SSH environment,
e.g. `dev6` / `dev6-wsl` / `cloud1`) plus `<repo>@<machine>` agents from each
repo's `.agent-worktrees/related.yaml`, and the local project agents
auto-discovered from `projects.yaml`. (`acp-agents.json` is retired; an explicit
`agents_config` is still honored as a deprecated override.) Use
`<agent-bridge catalog argv[0]> agents` to list available agents.

Inside an adopted repo, the payload-local `agents` and `machines` operations show
that CWD project's catalog. Use top-level `--project <repo>` to address another
project without changing directories, or `--all-projects` for the full
deployment. Derived machine agents also advertise stable SSH aliases; alias
matching is case-insensitive, so presentation-oriented `display_name` casing is
not part of the addressing contract.

### Addressing: `<repo>@<venue>` (repo × venue)

An agent is a **(repo × venue)** pair — the repo dimension is orthogonal to the
venue (machine / codespace / container). Address them two ways:

- **Bare venue** — `dev6`, `<codespace>`: runs the venue's default repo (a
  machine's control-plane project; a CodeSpace's own workspace, e.g.
  `example-web`).
- **`<repo>@<venue>`** — bind an explicit repo to a venue:
  - `SPO.Core@dev6` → the SPO.Core binstub on dev6 (loopback; runs `<repo>`
    instead of the control-plane default).
  - `example-web@<codespace>` → the CodeSpace's own repo (same as bare).
  - `dotfiles@<example-web-codespace>` → **error**: launching a *different* repo's
    checkout on a CodeSpace is not yet supported (a CodeSpace hosts one repo).

Machine venues dispatch locally when they resolve to the current host/environment
(loopback detection), and over SSH when the target machine has `ssh.ready: true`
and a matching SSH environment.

### CodeSpace agents — friendly names

CodeSpaces are exposed by the `codespace:` namespace resolver (auto-discovered;
no registration). You can address one by its **raw** name or its **friendly**
(display) name — the name stored in effort specs — and the `codespace:` prefix
is **optional**:

```bash
<agent-bridge catalog argv[0]> send codespace:my-feature "..." --legacy-selector   # friendly, prefixed
<agent-bridge catalog argv[0]> send my-feature "..." --legacy-selector             # friendly, bare
```

The bridge resolves the friendly name to the underlying raw CodeSpace and keys
the one-session-per-CodeSpace guard by the raw name, so all three forms address
the same session. A **bare** name that matches more than one agent (across
namespaces) makes the bridge **balk** and enumerate the candidates with their
namespaces — qualify it (`codespace:<name>`) or use the exact name to
disambiguate.

## Remote Worktree Lifecycle

When agent-bridge spawns a session for an agent with `project` configured,
it creates a **new git worktree** on the target machine via
`agent-worktrees resolve --new`. <!-- marketplace-isolation: allow agent-worktrees-management -->
The payload-local `end` operation cleans up
the bridge session (subprocess, DB record) but does **not** finalize or
remove the spawned worktree. Without cleanup, these accumulate as orphaned
"unused" worktrees.

### Cleanup Responsibility

The **host agent** (the session that called the payload-local `send` operation) is
responsible for cleaning up worktrees it caused to be created. This cleanup is
part of **finalizing** those spawned worktrees, not routine session stopping:
leave a bridge session resumable while its worktree is still live, and stop
(rather than end) a session whose process merely needs to exit. When a spawned
worktree is being finalized:

1. **End that worktree's bridge sessions first.** Run
   `<agent-bridge catalog argv[0]> sessions` to find its sessions. End
   each one with `<agent-bridge catalog argv[0]> end <id>` only after its work
   is upstream or explicitly handed off.

2. **Run worktree cleanup.** After ending bridge sessions, run:
   ```bash
   agent-worktrees worktrees cleanup # marketplace-isolation: allow agent-worktrees-management
   ```
   This lists worktrees eligible for removal. The default (no flags)
   only removes worktrees that went through proper finalization --
   this is always safe to run with `--clean`.

3. **Report unused worktrees -- do not auto-purge.** The cleanup output
   may show "unused" worktrees (no commits, no uncommitted changes).
   Some of these may be bridge-spawned orphans; others may be
   intentional. **Do not run `--include-unused` automatically.**
   Instead, note any unused worktrees that appeared during this
   session's lifetime and ask the user whether to remove them.

4. **Proceed with host finalization.** After bridge cleanup, continue
   with the host session's own worktree finalization / sign-off flow.

### Remote (SSH) Agents

For worktrees spawned on a remote machine via SSH transport, cleanup
must run **on the target machine** where the worktree was created:

```bash
ssh <machine-alias> "agent-worktrees worktrees cleanup"
```

Use the same SSH alias that agent-bridge used for the session.

### Worktrees With Commits

If the remote agent made commits or has uncommitted changes, the
worktree is **not** unused -- it contains real work. Do not remove it.
Report the worktree path, branch, and status to the user for manual
review or normal worktree finalization.

### Future: Surgical Cleanup

Currently, worktree cleanup operates at the project level -- it cannot
distinguish bridge-spawned worktrees from user-created ones. A future
improvement will track the worktree ID in the bridge session metadata,
enabling targeted cleanup of only bridge-spawned orphans.

## Receiving and answering agent messages

The fabric can deliver a message **into a live interactive session** (yours or a
peer's). It arrives as a user turn wrapped in a structured envelope:

```
<agent-message from="contributor_user@orchestrator" reply-to="81ec1b77-…" msg-id="2">
…body…
</agent-message>
```

This marker (same family as `<system_reminder>`) means the turn came from
**another agent via the bridge**, not the operator. To answer, reply to the
`reply-to` address with the same verb you use for any agent:

```bash
<agent-bridge catalog argv[0]> send <reply-to> "your reply"
```

The payload-local `send` operation recognizes a live-session target and delivers into it; your
own identity/session ride along so the peer can answer back. See
[references/agent-messages.md](references/agent-messages.md) for the full
convention. Delivery is on by default; `/peer` mutes a session.

## Live interactive sessions — a distinct surface (represent + message)

Beyond the **ACP-owned** sessions the bridge spawns and drives (`send` /
`create` / `wait` / `stop`), the bridge also tracks **live interactive Copilot
CLI sessions it does *not* own** — the picker-launched or `embody`-spawned
sessions a bundled extension auto-registers. These live under the
`/api/v1/live-sessions/*` surface (never the ACP `sessions` table) and enable
two capabilities without the destructive take-over:

- **Representation (read).** A registered session pushes its event stream to the
  bridge, which re-exposes it over the ordinary SSE machinery so **Neuron Forge
  views it live, read-only** (seed cold history from the transcript, splice the
  live tail). A represented `permission_request` is **read-only** (no correlation
  id — unanswerable by a viewer; approval stays at the operator's terminal), and
  a **`driven_by`** field names the steering agent for the "driven by `<agent>`"
  banner (null = operator-launched).
- **Messaging (write).** The inbox above
  (`<agent-bridge catalog argv[0]> send <live-session>`)
  delivers an attributed turn *into* a live interactive session — the mirror of
  the read path.
- **Pending agent questions.** `questions <exact-native-session-id>` inspects
  fresh native requests; `answer` with the exact request and generation can
  resolve supported `ask_user` requests under operator delegation. See the
  [question answer contract](../../docs/live-question-answers.md) for identity,
  audit, unsupported-runtime and unknown-outcome rules. This never approves
  represented tool permissions or establishes trusted-human evidence.
- **Addressing by worktree handle.** `resolve` maps a worktree handle → its
  currently-live session, so `reply-to` survives a session handoff (an agent is
  a *series of sessions in one worktree*).
- **Supervised venue workers.** A detached venue launch records its launching
  worktree as `venue.supervisor_ref`, so a successor (after a handoff) finds
  its workers with `live-sessions list --supervisor <machine/project/worktree_id>`.
- **Reading the registry (CLI).**
  `<agent-bridge catalog argv[0]> live-sessions list
  [--worktree-id <id>] [--supervisor <machine/project/worktree_id>]` and
  `<agent-bridge catalog argv[0]> live-sessions resolve --handle
  <session-id|worktree-handle>` expose the registry from the shell (add global
  `--json` for machine-readable output). Beyond registration/liveness the view
  carries **turn-state** derived from the represented event tail --
  `turn_state` (`running`/`idle`) plus a computed `liveness` label
  (`active`/`stalled`/`idle`); only the main agent's own events drive it, so a
  busy background sub-agent never makes an idle session read `stalled` -- and an operator session's **`latest_progress`**
  beat (see below). This is the surface **agent-dispatch** joins against to track
  a CLI-embodied task: a leased task's owner is `<machine>/<worktree>`, so it
  resolves the worktree to its live session and overlays
  liveness/turn-state/`driven_by` on `agent-dispatch show`/`list` <!-- marketplace-isolation: allow agent-dispatch-management -->
  (best-effort;
  degrades to status+lease when the bridge is absent).
- **Progress beat for an operator session (Phase 7 7c).**
  `<agent-bridge catalog argv[0]> live-sessions progress --handle
  <session-id|worktree-handle> --summary "<one
  line>" [--phase <p> --pr <ref> --blocker <why>]` records a **bounded,
  latest-only** status beat on the live-session record -- the operator-session
  analogue of a dispatched task's `latest_progress` (a dispatched worker uses
  `agent-dispatch progress` against its task instead). <!-- marketplace-isolation: allow agent-dispatch-management -->
  Every field is hard-capped
  so the beat stays a status line, never a chat log. The bundled extension nudges
  an operator-driven session to emit one at a gentle cadence.
- **A detached CLI-mode session on a CodeSpace, trusted container, or SSH target** (`create
  codespace:<name> --cli --detach` / `create container:<name> --cli --detach` /
  `create ssh:<name> --cli --detach`,
  see [cli-commands.md](references/cli-commands.md#detached-cli-mode-session-on-a-codespace-trusted-container-or-ssh-target-observable-steerable))
  is this same surface: it registers here with its venue recorded, so an
  orchestrator observes it with `live-sessions resolve` / bounded `result`
  reads and steers it with `send`, while a human can attach its real terminal
  or use `ui` to watch it in a browser.

**Durable work retains its launch owner.** When you *dispatch* work
meant to outlive its caller, consult the new-session preference above. A
**CLI-backed autopilot session** (via
`agent-dispatch create --spawn --spawn-backend embody` <!-- marketplace-isolation: allow agent-dispatch-management -->
→ `agent-worktrees embody --new`, <!-- marketplace-isolation: allow agent-worktrees-management -->
`driven_by=agent-dispatch`) is durable,
NF-viewable, and completes its task explicitly. Caller-bounded helpers may use
ACP bridge agents (`send`/`create`) when selected by policy. A **handoff** is the in-place
variant: a live cutover replaces the current CLI in its mux with a successor that
takes the work over (see the `context-handoff:context-handoff` and `agent-dispatch:agent-dispatch` skills).

## Session identity: durable vs bridge-internal (read this before persisting an id)

A session carries **two different identifiers**, and conflating them breaks
every downstream deep link or cross-service reference:

- **`session_id`** — agent-bridge's own internal handle. For a *live*
  bridge-owned ACP session it is a short-lived escrow id, assigned only to
  correlate a spawn attempt to its bridge session while creating it. It is
  **not durable**: agent-bridge prunes its own session store aggressively,
  and nothing outside that exact bridge instance can resolve it once the
  session ends.
- **`acp_session_id`** — the real Copilot ACP session id
  (`~/.copilot/session-state/<uuid>/`). This is the durable identity every
  other surface (Neuron Forge, Permanent Record, agent-dispatch, any future
  consumer) actually needs, live or archived.

Every `SessionInfo` response (`GET /api/v1/sessions/{id}`,
`GET /api/v1/dispatch-tasks/{id}/session`, a `/api/v1/worktrees` entry's
session linkage) also carries a **`durable_session_id`** field: `acp_session_id`
when known, else the (non-durable) `session_id` as a last resort. **Use
`durable_session_id` for anything that outlives the current call** — a deep
link, a database column, a task binding, a log line meant to be resolvable
later. Never persist `session_id` directly.

This is not a hypothetical footgun: agent-dispatch's `owner_session_id` was
captured from the ephemeral `session_id` instead of the durable one for every
headless dispatch task, silently breaking Intelligence Dampener's "View
reviewer" deep link for every completed review (copilot-extensions PR #2964,
the downstream PR fixed the fallout). Retrofit any code that reads a
bridge session's id and stores or forwards it — check it uses
`durable_session_id`, not `session_id`.

**Traversing from a dispatch task to its conversation.** A caller holding
only an agent-dispatch task id (not a session id) resolves it durably with
one call: `GET /api/v1/dispatch-tasks/{id}/session` (`durable_session_id` on
the response). This tries the task's current owner session first, then its
durable attachment history (agent-dispatch's own `GET /tasks/{id}/attachments`),
across every session tier the bridge knows (bridge-owned, cold-store
archived, and a represented interactive CLI session), then the task's
target worktree's latest known session as a last resort (live-only — a
reclaimed worktree with no resolvable candidate is a genuine 404). Never
invent a per-consumer naming convention (e.g. deriving a worktree name from a
PR number) to get there — this route is the one shared primitive; see
`visions/plugins/agent-bridge`'s *topology and resolver layer* concept and
*resolve-by-any-origin-reference* feature.

## Troubleshooting

- **Start with the `agent-bridge-troubleshooting` skill.** Its read-only
  decision tree and persisted traces are authoritative; this short list is only
  a symptom index.
- **"agent-bridge is not responding"** -- run
  `<agent-bridge catalog argv[0]> status`. Normal
  daemon-touching commands self-heal a down service. If that fails, capture the
  routing/log evidence from the guidebook and file a bug; do not manually
  restart the shared daemon unless the operator directs it. A passive observer
  that must not start or recover the service sets `AGENT_BRIDGE_NO_ENSURE=1`;
  those commands then only probe for a running service.
- **"Agent not found"** -- check `<agent-bridge catalog argv[0]> agents` for available names.
  Use `<agent-bridge catalog argv[0]> agents --all-projects` if the target belongs to another
  topology profile.
  The topology config may not include the agent you're looking for.
- **Session stuck in RUNNING** -- the downstream agent may be waiting for
  permission or processing a long tool call. Inspect with
  `<agent-bridge catalog argv[0]> status <session-id>` and a bounded
  `<agent-bridge catalog argv[0]> read <session-id> --tail N`. Do not stop or replace it merely
  because the client timed out.
- **SSH connection failures** -- verify SSH aliases work:
  `ssh <machine-alias> echo ok`. Check
  `<agent-bridge catalog argv[0]> machines` for
  SSH readiness status, then follow the guidebook without changing provider
  state.

## See Also

- [docs/entity-relationship-model.md](../../docs/entity-relationship-model.md) -- the suite-wide diagnostic playbook: given a session/worktree/task, which command resolves the rest (assigned worktree, bridge/liveness state, rendered history + usage stats)
