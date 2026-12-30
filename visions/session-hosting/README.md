# Copilot Session Hosting — Vision

- **Subject:** The provider-neutral hosting layer that starts, presents,
  observes, reconnects, hands off, and retires user-interactive or headless
  Copilot execution.
- **Scope:** leaf (cross-cutting capability within the agent fabric)
- **Status:** Active
- **Last revised:** 2026-12-29
- **Reality docs:** [`plugins/agent-bridge/docs/architecture.md`](../../plugins/agent-bridge/docs/architecture.md) ·
  [`plugins/agent-worktrees/docs/architecture.md`](../../plugins/agent-worktrees/docs/architecture.md)

## Purpose & Intent

Copilot can be experienced through many legitimate hosts: a CLI in a terminal
multiplexer, a plain process, an ACP-based frontend, the Copilot SDK, a graphical
application, a durable session-host service, or a third-party rig. No generic
handoff or worktree component can safely own the mechanics of all of them.

The north star is a **pluggable execution-host boundary**. Each host owns the
processes, protocol connections, interaction surfaces, and host-specific
identity it can actually control. The durable agent fabric asks for outcomes
such as start, observe, reconnect, submit an initial prompt, or retire; a
capable provider realizes those outcomes according to its rig.

This separation lets worktree-lifetime agency state remain stable while users
freely choose how Copilot runs. It also lets a hosting technology integrate
without adding another special case to context-handoff, agent-worktrees, the
Picker, or every coordinating client.

## Concepts & Components

### Session-host provider

A provider represents one execution technology and states the lifecycle,
interaction, observation, and cutover capabilities it can honestly uphold.
Providers may support fully owned headless sessions, human-attached interactive
sessions, or a narrower observational surface. A provider is realized as a
physically separate component from the durable agency store — never a
configuration branch inside it.

Provider concerns compose along **two independent axes**, and providers on
different axes are not mutually exclusive alternatives:

- **Backend** — how a session's underlying Copilot process or connection is
  established and driven: a directly spawned CLI process, or a session hosted
  through the Agent Host Protocol (AHP).
- **Presentation** — how a human attaches a terminal to that running session:
  TMux/PSMux pane wrapping, a plain terminal, a GUI window, or none (headless).

Mux is a **presentation** concern: a Mux-wrapped pane can front a directly
spawned process today, and can equally front an AHP-hosted session — choosing
AHP does not forgo Mux, and choosing Mux does not forgo AHP. Treating Mux and
AHP as if they were exclusive peers understates this composability; the
contract must let a caller select a backend and a presentation independently.

The [Copilot Driver](../plugins/agent-remote-driver/README.md) owns the minimal
direct-Copilot execution substrate: Session Host and mux wrapping. Its
independently installable, quickly hoistable app supplies one ACP-compatible
Session Host broker for headless children and interactive CLI sessions whose
launch-injected extension connects to that broker.

Worktree Manager selects and presents hosting providers as a client, including
native AHP backends and the Driver; it does not contain the Driver's mux or
Session Host implementation. AHP, SDK, application and third-party hosts keep
their own native semantics and may compose with presentation independently.

### Provider resolution

A caller describes the desired execution outcome and relevant agency/workspace
context. Available providers are discovered and selected by capability,
authority, user preference, and current ownership rather than by hard-coded
environment branches in the caller.

### Host-owned execution identity

Pane IDs, windows, process handles, protocol sessions, application instances,
and host connections remain opaque provider identities. The provider validates
and acts on them; the agency ledger stores only the bounded evidence needed to
relate an execution leg to durable work. The agency ledger's execution-leg
record is therefore a **provider id plus an opaque blob**, never a typed union
with one branch per provider (e.g. a mux-shaped field set beside an
AHP-shaped field set in the same record type). Adding a provider must not
require widening that union or teaching the agency layer a new provider's
field names.

### Durable transition requests

Operations that must survive caller exit—especially live handoff—are represented
as durable transition requests. Notification may accelerate pickup, but durable
state remains the authority if an endpoint, observer, UI, or provider restarts.

### Claim and fencing

A transition uses local ownership checks, caller-supplied deduplication keys,
and live rediscovery of target registrations so competing attempts converge
without retiring an unrelated predecessor. Across networked boundaries,
ownership relies on keyed idempotency and duplicate tolerance rather than
cross-machine atomicity or distributed positive-proof chains.

### Takeover and retirement authorization

Launching a successor is provisional until the successor confirms the expected
session and opening context. Retirement of a predecessor is then issued by the
owning provider as a best-effort, idempotent operation rather than a
distributed two-phase proof gate that blocks recovery indefinitely when a
transport drops.

### Hosting clients and control planes

Pickers, applications, CLIs, handoff tools, and coordinating agents are clients
of the hosting boundary. They choose and request outcomes; they do not absorb
provider implementations.

### Durable liveness snapshot

A provider's own process is not exempt from the same loss it is meant to detect
for others — its host process can itself die, restart, or run on a machine that
reboots entirely, discarding whatever it held only in memory. A provider that
wants to honestly answer *"who was I hosting"* after **any** restart of its own —
not only a graceful one — persists that answer to durable storage independent of
its own process lifetime, updating it at meaningful lifecycle transitions (a leg
starting, retiring, or handing off) in addition to any periodic cadence, so the
window in which the record can be stale stays small. The snapshot is still only
ever as fresh as its last write, and reconciliation at startup must treat it
that way: a leg the snapshot names that current reality no longer shows alive is
**candidate** host-loss evidence, not an automatic verdict — the same leg may
simply have retired cleanly between the last write and the restart, and a leg
that started after the last write is not itself proof of anything either way. A
provider reconciling a possibly-stale snapshot marks an unconfirmed leg as
exactly that (mirroring the fabric's own
`§Behaviors/uncertainty-is-marked-not-multiplied` on the agent-worktrees
vision) rather than asserting loss it cannot actually back, and corroborates
with an independent liveness check before treating a named leg as genuinely
gone. This is what makes
a provider's host-loss observation (`§Concepts/Host-owned execution identity`)
honest across the harder case a full machine restart represents, not only the
case where some part of the provider survives to notice its own child died.

## Features

### installation-independent-running-sessions

A directly hosted, muxed session remains interactive with the same execution
identity when its launcher and coordination installations are updated,
uninstalled or replaced around it. Its essential process lifetime and terminal
attachment do not depend on keeping an old runtime or mutable installed helper
alive. Initial launch and final exit reach the compatible implementation
selected at that boundary within the owning installation, rather than a stale
implementation captured before the session began.

An affirmative end observation belongs to one execution incarnation; it never
retires a replacement or conflates an observed process exit with an unobserved
host loss. If no compatible lifecycle implementation exists at exit, the
session can close without provisioning or disturbing unrelated installations,
and the fabric retains honest uncertainty about undelivered notification.
Installation independence preserves host-owned containment and retirement
authority rather than escaping them.

The guarantee includes complete intentional removal of the noncritical supporting suite,
its command surfaces and plugin payloads, not only a rolling replacement with
some old installation retained. The Copilot process, terminal host and durable
session/work records stay outside that removal scope. A maintenance banner and
native agent standby remain usable while support services are absent; the
session is not retired merely because its coordination tools disappear. See
[Disposable Supporting Runtimes](../plugin-services/disposable-runtimes/README.md).

Critical machine-to-machine connectivity is also outside that removal scope.
Its real SSH host/client, proxy, tunnel or Gateway dependencies survive so an
operator's existing management connection and reconnection path remain usable.
This does not protect disposable agent credential relays or all functionality
of a plugin that happens to provision the transport.

### interchangeable-session-hosts

Copilot CLI, multiplexer-backed CLI, ACP/session-host, SDK, application, and
third-party rigs can participate as peer providers without changing durable
agency semantics.

### capability-honest-control

A provider advertises only the control it can guarantee. Observation,
notification, initial-prompt delivery, ongoing prompt admission, interruption,
reattachment, and retirement remain distinct capabilities rather than one
optimistic "supported" bit.

### durable-cutover-request

A handoff can request live cutover without assuming who performs it. The
request survives the initiating session and remains recoverable when immediate
notification or launch fails.

### provider-owned-retirement

The provider that owns an execution leg validates and retires it using its own
safe identity and lifecycle semantics. Generic orchestration never kills a
process or pane it does not own.

### exact-initial-context-delivery

When a provider claims it can launch a successor with initial context, success
is measured from the resulting session and submitted context, not merely from a
spawn receipt.

### bring-your-own-host

Users can add a hosting integration without modifying the generic worktree,
handoff, or presentation layers.

### host-native-title-projection

Where the hosting technology has its own native window/tab title (a
multiplexer pane title, a terminal emulator tab), the provider projects the
worktree's durable title into it — composed with the wrapped process's own
title hint rather than replacing it, so an operator scanning terminal tabs
recognizes a worktree by name without switching into it first. This is a
per-provider mechanic (opaque host evidence, per *Host-owned execution
identity*), not a new durable field the agency ledger stores.

### provider-neutral-human-control

A human control plane can present launch, resume, join, and handoff actions
across available providers while preserving the user's preferred Copilot
experience.

### idempotent-worktree-session-restoration

A worktree has one straightforward terminal entry point: reattach its existing
execution when it is live, or restore its associated conversation when it is
stopped. Ensuring that execution exists is independently available without
attaching the caller's terminal, so automation and human presentation share the
same admission and resume semantics rather than creating competing sessions.

An intentional migration can preserve and restore an explicitly selected set of
active worktrees and their associated conversations. Restoring that set does
not start unrelated dormant worktrees, silently substitute fresh conversations,
or treat replacement processes as evidence that the original processes survived.

### control-independent-terminal-attachment

How a caller requests a launch is independent of how a human attaches to its
terminal. A target-owned session created through a fleet Gateway can be
presented over SSH or a supported lightweight terminal-only channel, including
a JavaScript renderer in a companion or web surface. The latter carries terminal
interaction rather than requiring a full SSH connection or another execution
protocol.

The existing provider retains process, terminal and durable reattachment
identity. Switching or disconnecting a presentation does not relaunch the
agent, retire the worktree or transfer execution ownership. Input, resize,
output observation, reconnect and detach are capability-honest and bounded;
an observer or renderer does not acquire lifecycle control implicitly.

### recoverable-across-full-restart

Whatever a provider was hosting remains discoverable even after the machine it
ran on restarts entirely — not only after the provider's own process dies while
the machine keeps running. Because the provider's durable liveness snapshot
(`§Concepts/Durable liveness snapshot`) survives independently of any one
process's memory, the provider's next startup can compare that snapshot against
current reality and publish the same attributable host-loss observation it
would have published had it merely crashed and restarted in place. A client
built against that observation — the Picker's bulk-resume, for one — never
needs a special case for "the whole machine went away" versus "just this host
process did."

### fast-bounded-launch-and-resume

Ordinary worktree launch and exact-head `--resume` reach live native Copilot
readiness within seconds, even when coordination daemons, Bridge, or Worktree
Manager inventory are degraded or unavailable. Structurally, the critical path
is native multiplexer creation or attachment plus Copilot start or `--resume`,
backed by O(1) local identity, ownership, and concurrency guards rather than
multi-process transactional admission callbacks or host-wide inventory sweeps.

## Behaviors

### launch-path-excludes-heavy-admission-and-inventory

The launch critical path relies on each native owner's actual protection scope
— multiplexer session-name uniqueness for mux occupancy and Copilot's native
session lock for sequential exclusion — closed over their remaining gaps
(simultaneous startup races, bare/external live holders, stale or conflicting
PID/pane state, and retained-head identity) by cheap O(1) local kernel locks
and bounded exact liveness probes. Where neither native owner nor a bounded
local probe can confirm identity, the launch fails closed with a bounded,
sanitized refusal reason and never exposes local identifiers.

Database projections, lifecycle notifiers, and reconciliation run off the
critical path via idempotent CLI-wrapper updates whose failures remain
observable. A pane or launch receipt alone never certifies a healthy launch.
Automatic cleanup retires only a newly created, attempt-owned pane when
pre-spawn failure and absence of a live native child are confirmed, leaving
pre-existing or uncertain panes untouched. Launch handoffs pass explicit
structured arguments or one-shot files rather than relying on inherited
environment variables for configuration, authentication, or state.

### host-owns-mechanics-agency-layer-owns-meaning

The provider owns execution mechanics and runtime identity. The agency layer
owns the worktree, objective, claims, head, succession, and disposition. Neither
duplicates the other's authority.

### persist-before-notify

A transition is durable before any endpoint is pinged or observer is expected
to react. Notification loss delays action but does not lose the request.

### snapshot-outlives-the-process

A provider's record of what it is currently hosting is written to storage that
survives the provider's own process ending, not held only in memory. A provider
that never persists this cannot honestly distinguish "nothing was lost" from
"I simply don't remember" after it restarts — the guarantee exists specifically
so that distinction stays truthful across the provider's own worst case, a full
machine restart, not only its process exiting cleanly. Because the persisted
record is only ever as current as its last write, a stale entry is reconciled as
an **unconfirmed** candidate, never asserted as loss outright — the same
honesty-under-staleness the fabric already requires elsewhere
(`§Behaviors/uncertainty-is-marked-not-multiplied` on the agent-worktrees
vision), applied here to the provider's own bookkeeping instead of a
worktree's.

### launch-receipts-are-provisional

A process, pane, window, or protocol launch receipt never proves a usable
successor on its own. Takeover confirms the expected session and opening
context against the resulting execution leg (including rediscovery from target
registration files after a disconnect), while retries carrying the same
deduplication key converge on that leg instead of spawning duplicates.

### retirement-follows-authoritative-takeover

The predecessor remains recoverable until the successor confirms the expected
session and opening context and durable agency state records the new head.
Retirement then runs idempotently through the owning provider without
requiring cross-network proof-of-death chains before the system can make
progress.

### one-transition-one-provider

Competing transition requests converge through local serialization and
caller-supplied deduplication keys rather than relying on cross-network
two-phase locks; stale or duplicate requests become harmless no-ops or return
the existing target.

### preserve-interactive-ownership

A provider does not seize control from a human-facing surface it does not own.
Where only observation or notification is safe, the provider reports that
fidelity and leaves interaction with the owning application.

### degrade-to-recoverable-manual-handoff

When no compatible provider is available, the handoff remains stored and
copyable. Lack of live automation never destroys the predecessor or the
continuation.

## Non-Goals / Boundaries

- **Not one universal process manager.** Different Copilot products and rigs
  keep their native lifecycle and interaction semantics.
- **Not worktree state ownership.** Providers report execution observations but
  do not own repository identity, claims, disposition, or completion.
- **Not handoff content ownership.** The hosting layer transports the initial
  continuation and performs authorized changeover; context-handoff owns the
  baton and transition policy.
- **Not a requirement for a terminal or multiplexer.** Those are capabilities
  of particular providers, not fabric prerequisites.
- **Not a privileged built-in provider.** The first implementation does not
  define the abstraction; CLI mux, ACP, SDK, application, and third-party hosts
  remain peers.
- **Not a configuration mode of agent-worktrees.** A provider — Mux
  presentation, the AHP backend, or any future one — is realized as a
  physically separate component from the durable agency store, never an
  internal branch inside agent-worktrees' state engine. This does not imply
  Mux and AHP are mutually exclusive: they compose along independent backend
  and presentation axes (see *Session-host provider* above).
- **Not a specification.** This vision defines ownership and guarantees, not a
  registry format, endpoint protocol, request schema, or command vocabulary.

## See Also

- Parent vision: [agent-fabric](../agent-fabric/README.md)
- Durable agency state:
  [plugins/agent-worktrees](../plugins/agent-worktrees/README.md)
- Minimal direct-Copilot execution provider:
  [Copilot Driver](../plugins/agent-remote-driver/README.md)
- Hosting selection and presentation client:
  [installer](../installer/README.md) — the Worktree Manager control-plane app
- Hosted coordination provider:
  [plugins/agent-bridge](../plugins/agent-bridge/README.md)
- Human presentation: [picker](../picker/README.md)
- Native host convergence:
  [native-convergence](../native-convergence/README.md)
- Remote venue extension:
  [remote-interactive-sessions](../remote-interactive-sessions/README.md) — how
  a Session-host-provider's mechanics extend into a remote venue via a CLI mode
  bound through explicit worktree-keyed reservation, rather than a parallel execution
  protocol.
- Federated reach: [machine-fleet](../machine-fleet/README.md) — target-owned
  control and independently selected console attachment.

## Provenance

- **2026-09-04** — Authored from the decision to separate worktree-lifetime
  agency state from user-interactive Copilot process management. The provider
  model generalizes live handoff beyond TMux/PSMux so ACP, SDK, App, Herdr, and
  other rigs can own their mechanics without entering generic handoff or
  worktree code. Tracked by #2053.
- **2026-09-04** — Clarified that Mux (presentation: terminal/pane wrapping)
  and AHP (backend: session establishment/protocol) are **composable axes, not
  mutually exclusive peers** — a Mux-wrapped pane can front either a directly
  spawned process or an AHP-hosted session. Corrected an earlier framing that
  treated AHP as an alternative a user picks *instead of* Mux. Directed that,
  for now, both mechanics are consolidated under the **Worktree Manager**
  control-plane app rather than living inside agent-worktrees or shipping as a
  separate per-technology plugin; agent-worktrees keeps only an opaque
  provider-id-plus-blob execution-leg record regardless of which backend or
  presentation produced it. Mined from finding AHP implemented as an internal
  `session_backend.is_ahp` config branch threaded through agent-worktrees'
  `__main__.py`, `tracking.py`, `finalize.py`, and `config_dropins.py` (landed
  via #1657 / PR #1998). Tracked by #2062.
- **2026-09-18** — Added §Concepts/*Durable liveness snapshot*,
  §Features/*recoverable-across-full-restart*, and
  §Behaviors/*snapshot-outlives-the-process*. Prompted by a direct follow-up to
  the Picker's newly-added `fleet-recovery-relaunch` bulk-resume feature
  (`copilot-extensions visions/picker`): that feature depends on a provider
  honestly naming which execution legs it lost, but a provider whose own
  process restarted has no memory to name them from unless it had already
  persisted that record somewhere durable. Generalizes the guarantee from
  "survives this host process dying" to "survives the machine it runs on
  restarting entirely" — the harder, and more common in practice, failure mode
  an operator's laptop or any facility machine periodically produces.
- **2026-12-09** — Shifted §Concepts/*Claim and fencing*,
  *Takeover and retirement authorization*, and §Behaviors/*launch-receipts-are-provisional*,
  *retirement-follows-authoritative-takeover*, and *one-transition-one-provider*
  from strict cross-boundary proof/atomicity framing to caller-supplied
  deduplication keys, duplicate tolerance, and live registration rediscovery.
- **2026-12-29** — Added §Features/*fast-bounded-launch-and-resume* and
  §Behaviors/*launch-path-excludes-heavy-admission-and-inventory* so worktree
  launch and exact-head resume stay on a seconds-scale native path backed by
  O(1) local guards and off-path idempotent wrapper-notifier DB updates.
