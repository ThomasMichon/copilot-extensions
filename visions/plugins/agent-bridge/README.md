# agent-bridge — Vision

- **Subject:** The **coordination layer** of the agent fabric — the plugin that
  gives agents, CLIs, and UI/fronts a durable way to create, address, observe,
  message, resume, and hand off live Copilot sessions across projects, worktrees,
  machines, and venue providers.
- **Scope:** leaf (a per-plugin vision under the [agent-fabric](../../agent-fabric/README.md) branch)
- **Status:** Draft
- **Last revised:** 2026-12-09
- **Reality docs:** [`plugins/agent-bridge/README.md`](../../../plugins/agent-bridge/README.md) ·
  [`plugins/agent-bridge/docs/architecture.md`](../../../plugins/agent-bridge/docs/architecture.md)

## Purpose & Intent

The fabric's ground layer gives an agent an isolated worktree and durable
workspace identity. A hosting provider supplies its session body. The
delegation layer gives work a durable task record when an
agent should let go of it. Between those sits **agent-bridge**: the live
coordination layer that lets a participant **call another agent**, inspect what
is happening now, deliver an attributed message to an existing session, and keep
that session alive across the churn of clients, UI/fronts, transports, and
deployments.

Its central promise is **ownership clarity**. The bridge owns coordination
relationships and their event view; clients attach and detach. The target's
[Copilot Driver](../agent-remote-driver/README.md) owns Session Host, mux
wrapping and direct-Copilot process lifetime; Bridge is a client of that
independently distributed app. Interactive sessions outside that provider are
represented honestly rather than forged into a false replica. Remote links may
blink, fronts may restart, and callers may disappear without making the target
session collateral damage.

The Bridge-specific native SDK session extension is retired in favor of the
Driver connector. Bridge retains its coordination plugin, CLI, API and service;
it consumes native registration, discovery and delivery through the Driver
rather than requiring its own extension in each Copilot session.

The north star is a coordination substrate that feels boring in the way good
infrastructure should: any participant can name a project, resolve an agent or
session, choose the right control pattern, send work or a side message, reconnect
by cursor, see who owns what, and recover from interruptions without inventing a
private tunnel or a private session ledger.

Delegation through that substrate should feel as direct as native sub-agent
control even though the execution model is broader: create an agent, retain its
identity, read its accumulated work, steer it with another message, wait for an
attention boundary, and cancel or retire it deliberately. Because an external
bridge cannot wake a caller whose invocation has already disappeared, attention
delivery is an explicit relationship: an attached caller or retained subscriber
is released when the target needs it, while a detached caller is told honestly
that no future wake-up is implied.

The bridge's contracts must also evolve without requiring every participant to
update in lockstep. Clients, daemons, session hosts, providers, relays, and
durable records may be on different supported generations at the same time.
Compatibility follows the endpoint operations and schema meanings actually
supported, not a shared installation or process history. Session-creation and
other stateful contracts retain their supported upgrade and rollback semantics;
ordinary messaging follows the smaller compatibility-first contract below.

## Concepts & Components

### bridge daemon

The **bridge daemon** is the per-machine runtime that exposes the local control
plane, coordinates or represents sessions, streams session events, and participates in
the wider mesh. Each machine may run its own bridge; together they make local
and remote sessions visible through one coordination surface. Exactly **one**
bridge daemon owns this per-machine role regardless of how many Copilot
sessions, hooks, or extension callbacks reach it — the suite-wide
[*process-count-scales-with-services-not-sessions*](../../plugin-services/README.md#process-count-scales-with-services-not-sessions)
guarantee applied to the mesh. A hook or extension that needs the bridge
resolves and reaches this one daemon; it never spawns a rival to be sure one is
there.

### the daemon generation and its session-host handoff

An install/update is not a fork in behavior — it is the **one** way the bridge
daemon ever moves from one running generation to the next, whether triggered by
a background reconcile, an operator-invoked update, or any future caller. A new
generation stands up its own slot, confirms it is actually reachable, and only
then may the prior generation let go. What makes that safe rather than merely
sequenced is the **session-host handoff**: every hosted session-host process is
durably recorded — its location, port, and the daemon generation that currently
owns it — so a *specific*, narrow ownership claim (not "the daemon is up") is
what the new generation actually waits to acquire, and what the prior generation
actually releases, one broker relationship at a time, before it retires. The
Driver retains the host and execution lifetime independently of this Bridge
frontend handoff. A generation that
terminates abruptly rather than releasing cleanly leaves a claim a **future**
generation can recognize as stale and recover — the durable record, not a live
handshake with the dead process, is what makes recovery possible. Upstream
callers are shielded from all of this by the fabric's own routing/discovery
seam: they resolve *the current generation*, never a specific process, so a
cutover in flight looks like nothing worse than a brief, buffered pause.

### bridge CLI

The **bridge CLI** is the agent-facing and operator-facing headless console for
the mesh. It lets a caller start, send to, wait on, inspect, interrupt, stop,
resume, and observe sessions without choosing a different tool for each venue or
transport.

### bridge identity and potential target

A **bridge** is a persistent conversation endpoint with session history, not
the current process, transport connection or registration callback. A managed
worktree's current or last assigned conversation remains discoverable while
dormant. A **target** is a potential placement where explicit creation can
allocate a workspace and start its first conversation. An empty workspace,
configured host or available venue is not already a bridge.

Hosted ACP and mux-backed conversations share one public identity and control
vocabulary. Hosting kind, transport, namespace and location are independent
attributes; callers do not choose separate managed-session and live-session
catalogs to find the same conversation. Existing owner records supply this
composed view rather than a competing registry.

A bridge has one public activity classification across CLI, ACP and venue-backed
hosting. Active means that a Copilot process currently serves the selected native
conversation, not merely that a connector or extension process remains alive.
A process that now serves another session cannot keep its previous session
active. Dormant, stopped, failed or replaced conversations remain discoverable
with their lifecycle and reason; unavailable evidence remains explicitly unknown.
Registration, activity and safe-contact capability are independent facts.

### compatibility-first ordinary messaging

Ordinary messaging has one flow: resolve the machine, resolve its repository,
resolve the target agent, enqueue the message in the Bridge coordinator,
return a receipt, and optionally wait for delivery in the CLI caller. Local,
direct-SSH and routed-machine forms select the same operation rather than
different admission models.

A target resolves through a directly registered ACP/session endpoint or a
matching system-owned worktree known to Worktrees or Bridge. ACP Session Hosts
register with Bridge when created. Live mux-hosted agents register through
the Driver's receiving connector, not a separately enabled Bridge session
extension.
A valid existing agent target is sufficient for durable message acceptance,
including while its receiver is dormant, disconnected or not yet admissible.
Bridge persists the message in its durable per-target queue before returning
the original receipt. Delivery belongs to the ACP Session Host or CLI-side
receiving connector at the next admissible point, not the sender. A known
target's unavailable carrier, changed native generation or outstanding handoff
is a delivery observation, not an admission refusal. Sending never silently
creates, resumes or replaces the addressed agent.

Compatible authenticated endpoints and database schemas are sufficient for
ordinary message admission and delivery. Installation governance, database
ownership, process birth, process incarnation and installation changes are not
messaging prerequisites. Supported additive schema differences and independently
updated peers must not introduce provenance or generation ceremonies into the
send path. Incompatible required operations or schema meanings produce a clear
compatibility error rather than a guessed success.

The receipt identifies the original queued message and supports follow-up.
Queue admission, transport delivery and agent consumption remain distinct
observations; a caller wait does not enqueue a second message. Reconnects and
lost responses preserve the original message identity and report uncertainty
honestly. Accepted input survives coordinator, daemon and receiver restarts.
Queued, delivered or admitted, superseded and expired outcomes remain observable.
Authenticated, well-formed ordinary sends fail admission only for an invalid
target or failure to persist the durable input. A native form answer to a valid
pending request follows the same acceptance/delivery split; its consumer
validates the original request before applying it.

This communication contract does not remove authentication, authorize a new
destination or change independent lifecycle and process-retirement safeguards.
Registration or receiving failures remain observable instead of making a known
live agent indistinguishable from an unknown target.

### workspace allocation and session embodiment

For a worktree-capable repository, creating a bridge session composes the
ground layer's canonical workspace allocation with session embodiment in that
same workspace. Creating only a worktree leaves it sessionless. A caller can
also supply an existing sessionless worktree and embody its first session
without a takeover or artificial freshness exception.

Creating a new worktree creates a new session within it. Resuming an existing
worktree returns to its previous session; a recorded legacy handoff routes to
its rightful successor instead of resuming the predecessor. An existing or
uncertain conversation is never treated as a sessionless placement.

The selected execution repository and worktree remain one identity throughout
this composition. A queue's producing repository, a code-change target, or a
caller context cannot substitute for that selected workspace. Replay of a
logical creation request recovers the same workspace and session outcome
rather than creating another hidden agent. An existing conversation or
uncertain prior launch still requires its ordinary continuity and ownership
proof; sessionless is authoritative history, not an absence guess.

For owned remote workspaces, Bridge consumes the ground layer's
[origin-coordinated allocation](../agent-worktrees/README.md#origin-coordinated-remote-allocation).
It does not replace that allocation transaction with its own remote-create and
caller-ledger callback. Embodiment waits for confirmed workspace ownership;
an unresolved allocation remains recoverable without starting a conversation.

### repository-owned hosting eligibility

Workspace allocation does not imply permission to embody an authoring agent.
A repository's explicit denial of agent exposure governs managed creation,
resume and successor embodiment in its selected execution workspace, even when
machine-local registration, cached discovery or an explicit caller target says
otherwise. Planning callers and receiving execution hosts enforce the same
boundary, including remote and provider routes; a receiver that cannot uphold
a required policy refuses visibly rather than launching through a weaker path.

Denial preserves source-only contribution workflows and externally hosted code
review. Agent definitions and review instructions do not grant authoring
permission, and a caller-supplied purpose cannot turn an authoring launch into
an exempt review. Existing live sessions and durable custody are not destroyed
by a policy change. Inspection, saved handoffs and deliberate state-preserving
migration remain available without silently creating a replacement agent.

### host-selected receiving support

Bridge supplies the minimal compatible receiving support for its selected
managed session mode through the existing venue transport and lifecycle.
Ordinary driving does not depend on a full or current coordination suite being
installed in the receiving location. Standalone guest installation remains an
independent use case, not an admission workaround.

Both ACP and muxed CLI hosting consume the independently distributed
[Copilot Driver](../agent-remote-driver/README.md). Bridge can hoist its selected
quickly installable receiving package through the existing venue transport,
without requiring guest Bridge, Worktrees or Manager installation. Session
Host and mux wrapping belong to that core app; both modes return the same
ACP-compatible broker endpoint and attributable reservation/process/session
information. This factoring does not silently promote a different default mode.
The receiving rig retains native process lifetime and existing session/driver custody.

Delivered code is not delivered permission. The actual receiving checkout and
selected marketplace context still enforce fresh repository policy at creation,
resume and successor boundaries. Existing allocations, installed guest state,
unrelated sessions and supported recovery/rollback remain intact.

### delegation control and attention boundary

The bridge presents one task-shaped control model across every venue: create,
identify, read, steer, wait, interrupt, stop, resume, and end. A caller may
retain an **attention subscription** whose completion means the target has
reached a state requiring caller action, not merely that a successful turn
finished. Completion, failure, an input or permission request, unrecoverable
loss of reachability, and a policy decision the bridge cannot safely make alone
are attention boundaries.

### authenticated local control plane

The bridge exposes user-scoped local control and reconnectable event delivery
for tools, UI/fronts, and other agents. Prompt submission and event consumption
are separate concerns so a consumer can reconnect to the same session history
instead of making a long turn depend on a single live socket. Access follows
the service model's
[user-owned coordination boundary](../../plugin-services/README.md#user-owned-coordination-boundary),
without an additional identity ceremony for each local consumer.

### negotiated contract envelope

Each live boundary advertises the semantic generations and optional
capabilities it can actually uphold. A new session selects one compatible
envelope before ownership, launch, relay, or message-admission effects begin and
retains that selection for recovery. Where an external released protocol governs
the boundary, that protocol's own handshake and capability model are the
negotiation; the bridge records the outcome internally rather than adding a
second handshake or generic capability bit. Implementation package versions
remain useful evidence, but never stand in for negotiated semantics.

Retained messages have a minimal stable outer contract for original identity,
sender correlation, target resource and receiver incarnation, independent of
versioned message-type payloads. An authenticated current receiver can reject
unknown types, unsupported versions or required semantics without executing
their payload. Rejection clears deliverable pending work with an auditable,
sender-visible not-delivered code and reason; it is not delivery or consumption.
Supported legacy types migrate before retirement, preserving original identity,
order and effect history. Already-started effects retain their honest uncertain
outcomes and never acquire replay authority through migration or rejection.
Backlog compatibility never blocks valid receiver registration or enrollment.
The current native receiver remains the sole delivery path to its uniquely
identified worktree; compatibility does not weaken transport authorization,
resource binding or incarnation fences. Every message-type retirement supplies
a migration or explicit pre-effect rejection strategy.

### AHP host face

The bridge exposes bridge-owned agent, session, chat, and event state to clients
through the Agent Host Protocol (AHP). AHP is the upstream client-to-host
contract; ACP remains the downstream contract used to drive an agent runtime.
ACP-compatible agent runtimes and AHP-compatible native hosts are both
first-class participants, with convergence advancing at both boundaries in
parallel. When the bridge federates a native-host-owned session, that native
host remains authoritative and the bridge acts as a proxy or fidelity-declared
projection. The bridge maps between roles without pretending the protocols have
identical identity, lifecycle, replay semantics, or ownership.

### session host provider

The independent **Copilot Driver** is one provider of the fabric's
[session-hosting](../../session-hosting/README.md) capability. Its Session Host
directly owns a headless Copilot child or brokers the launch-injected extension
of a Driver-owned interactive mux session. Bridge fronts may update or
disconnect while that target execution stays alive until authorized drain,
handoff, stop or end. Graphical, SDK, native and third-party hosts remain peer
providers that Bridge coordinates with or represents honestly.

### cold-store providers

Not every session the bridge is asked for is live. A **cold-store provider**
registers with the bridge — the same `providers.d/` manifest-drop,
process-boundary-driven pattern namespace providers (`codespace:`,
`container:`) already use — to answer *"give me this session's content"* when
no hosted or represented process can. The bridge tries its own live session
ledger first; only when a target genuinely has nothing live registered does it
ask a cold-store provider, which resolves whatever distinction its own domain
draws between a local filesystem copy and a durable archive, and returns the
content honestly. This keeps the bridge the single caller-facing surface for
**any** session — live or not — without the bridge itself ever learning
archival formats: that knowledge stays inside the provider that owns it.

### session and event ledger

The bridge's session ledger records session identity, status, events, turn
boundaries, context usage, delivery cursors, target linkage, and terminal
outcomes. It is the source that CLIs, UI/fronts, other agents, and recovery
flows read when they need to know what happened.

A session carries two distinct identifiers: the bridge's own internal
`session_id` (for a live bridge-owned session, a short-lived escrow id that
only correlates a spawn attempt to its bridge session while creating it --
not durable once the session ends) and the real Copilot `acp_session_id`
(durable everywhere: live-then-cold-store resolution, the archive, any
future consumer). Every session response also carries a computed
`durable_session_id` (`acp_session_id` when known, else `session_id`) so no
caller has to rederive this precedence itself. A caller persisting or
deep-linking a session reference always uses `durable_session_id`, never
`session_id` directly -- conflating them broke agent-dispatch's
`owner_session_id` capture for every headless dispatch task, silently
breaking every downstream "View reviewer" deep link until caught and fixed
(copilot-extensions PR #2964).

### topology and resolver layer

The resolver layer turns a caller's target into a reachable session or agent by
combining project context, worktree context, machine topology, agent profiles,
namespace providers, and capability hints. The caller names the target; the
bridge determines which route can honestly serve it. This is what
*resolve-by-any-origin-reference* (see Features) rides on top of when the
caller's reference is a delegated task rather than a session or worktree
directly — concretely, `GET /api/v1/dispatch-tasks/{id}/session`
(`routes/dispatch_tasks.py`), which consults the agent-dispatch coordinator's
task record and durable attachment history before applying this same layer's
any-session-any-registered-worktree resolution.

### observation and provenance

Session observation distinguishes **what a target is doing**, **what it has
reported spending**, and **who produced or initiated the work**. These are
related evidence, not interchangeable authority: activity is not process
liveness, reported consumption is not a complete bill, and a recorded creator
is not a controller. The bridge presents compact observations alongside their
source, freshness, and uncertainty without requiring a model turn merely to
inspect the target.

### peer bridges

Bridge instances can cooperate as peers. A local bridge may delegate the
coordination relationship to a target-local bridge or directly consume the
target's Driver broker without installing another Bridge. The target Driver
owns its execution in either case.

### shared remote-control transport

The bridge owns shared, reconnecting remote-control reach over the connectivity
layer. Equivalent connection and access contexts can carry many logical
operations and subscriptions without creating a transport owner per caller.
Similar names are not proof that two contexts may share a connection. The
transport carries the hosting bridge's control and event contracts; it does not
become another session, transcript, or delivery-cursor authority.

### live-session registry

Interactive sessions may register themselves with a bridge and receive an
attributed inbox only through an admission path that preserves one session
identity, one ordered input stream, and one model turn for each accepted prompt.
A registered interactive session becomes visible through the ordinary
session/event surface, while the bridge remains honest that it does not own that
process or the permissions mediated by its human-facing terminal. A lower-
fidelity adapter may expose presence or notifications without being trusted to
inject prompt turns.

### mesh federation

A fleet of bridges forms a discoverable mesh: sessions owned by one machine can
be seen and reached from another through peer links, a gateway, or a
reverse-tunnel-exposed satellite. Reachability may be asymmetric or gated; the
mesh represents what is reachable under the participant's policy rather than
pretending every node is equally open.

## Features

### durable-reattachable-session-hosting

A hosted session can outlive the bridge frontend, any watching client, and a
transport reconnect. The Driver's Session Host keeps target execution alive while
the bridge reconciles back to durable session state and consumers reattach by
cursor.

### session-host-provider-participation

The bridge composes the Driver's execution-host capability as its coordination
client and can project sessions from other providers at declared fidelity.
Durable worktree identity and responsibility remain in agent-worktrees;
neither Bridge coordination nor Driver execution takes over that ledger.

### cli-and-api-control-plane

The same coordination fabric is drivable from a CLI and from authenticated local
control surfaces: start or resume sessions, submit turns, stream events, inspect
state and context usage, interrupt the current turn without ending the session,
and intentionally stop or end the session.

### explicit-preference-authority-and-compatible-reuse

A caller can explicitly select which authority supplies execution preferences,
without confusing caller-resolved choices with settings owned by the target.
The bridge preserves confirmed selections when reusing a session and visibly
refuses conflicting requests rather than silently reinterpreting an existing
launch. Requested, confirmed and unsupported choices remain distinguishable;
an unsupported target-settings receipt is never proof that inheritance occurred.

### task-shaped-delegation-control

A caller uses the same compact lifecycle vocabulary whether the target is a
local process, a remote workspace, a native host, or another ACP-producing
runtime. Placement, transport, and process ownership enrich the target without
forcing the caller to learn a different delegation model for each one.

### attention-boundary-subscriptions

An attached caller or retained subscriber can wait for **anything requiring
attention**. The subscription settles with a bounded, structured reason and the
latest durable position when the target completes, fails, asks for input or
permission, remains unreachable beyond its reconnect policy, or reaches another
caller- or policy-defined attention boundary. Ordinary transport churn resumes
by cursor instead of settling the wait. Detached submission remains valid, but
never claims an asynchronous wake-up channel that the caller did not retain.

### bounded-delegated-results

A caller can retrieve a bounded account of a delegated target's accumulated
work: its current state, latest result, and incremental work since a retained
position. The raw event stream remains available for fidelity and recovery, but
ordinary delegation does not require ingesting the entire transcript or every
tool event.

### inspectable-delivery-decisions

A caller can distinguish a request admitted for execution, work durably
queued for later delivery, an identical request already accepted, and a
semantic refusal. The decision identifies the target and what is known about
delivery so admission is not mistaken for completed work. Where an older
participant cannot establish duplicate or successor identity, that limit
remains explicit rather than being filled with a confident guess.

### cooperative-stop-with-confirmed-state

A caller can request a bounded opportunity for a session to wind down before
it is stopped and preserved for resume. The notice follows the session's
ordinary serialized conversation instead of interrupting an existing turn.
Request, observed acknowledgement, provider stop, and confirmed stopped state
remain distinct; repeating a stop against an already-stopped or gone target
is harmless. Explicit forced stopping remains available without pretending
it provided that cooperative opportunity.

### standards-compatible-host-control

An AHP client can discover agents, create or subscribe to sessions and chats,
drive turns, reconnect to ordered state, and mediate supported tool or input
requests without binding to agent-bridge's private REST vocabulary. Existing
CLI, REST, and ACP faces remain usable while clients converge on the standard
host boundary.

### agent-and-host-protocol-convergence

The bridge can drive an agent runtime through ACP while exposing or federating
host-owned sessions through AHP, and can adopt additional compatible runtimes
without changing its delegation semantics. Protocol roles remain explicit even
when one conversation crosses both boundaries.

### externally-hosted-acp-agents

An already-running remote ACP agent is a first-class explicitly configured
target. The bridge owns its client connection, not the remote server, process,
or workspace. Transport selection and experimental protocol boundaries remain
explicit; disconnect, cancellation, connection close, and durable session
retirement are not interchangeable. Recovery preserves remote session identity
without replaying uncertain consequential work.

When a managed host worktree opens a conversation, it owns that relationship
as a durable, inspectable obligation without allocating another workspace.
The originating worktree, current caller, bridge attachment and target-native
conversation remain distinct identities. Stop, reconnect and host-session
succession preserve responsibility; explicit retirement or accepted transfer
settles it without terminating the external service or erasing its history.
Standalone callers remain explicitly unowned rather than acquiring a
fictional worktree identity.

Credentials come from the existing scoped host-credential and auth-injection
owners, not a second credential store. Remote tool permissions and structured
application approvals remain answerable through the bridge's correlated
headless interaction path. A live offered action and its exact answer determine
approval; historical text, reconnect, and broad local tool authority do not.

A target can be addressed by configured name or an explicit secure endpoint
under the same locally approved connection policy. An endpoint is an address,
not authority to connect or obtain credentials. Enabled plugins can contribute
declarative connection and authentication requirements while adopter-owned
configuration supplies concrete bindings. Neither a contribution nor discovery
grants credential-source approval, executes an authentication command, or
creates a remote agent. Token-scheme selection preserves the existing scoped
credential owner's isolation rather than introducing arbitrary header templates
or ambient-auth fallback.

### cursor-stable-event-replay

Session events form an ordered, reconnect-safe stream with stable identities and
delivery cursors. A consumer that disconnects can resume without losing a turn,
duplicating delivery, or waiting forever past a rebuilt authoritative log.

### topology-aware-agent-resolution

Named agents and sessions resolve through project context, worktree state,
machine topology, namespace providers, and capability probes. A target may be
local, remote, elevated, dynamic, or venue-provided, while the caller sees one
catalog and one resolution contract.

That catalog includes enabled-plugin remote target contributions with
attributable ownership and explicit configuration precedence. An unbound or
invalid contribution remains inspectable with its binding requirement or
unavailability reason, never falsely ready. Roster and detail inspection do not
contact remote endpoints or acquire credentials. Discovery, complete binding,
successful connection and a running conversation remain distinct facts.

### conventional-repository-discovery
After basic installation, Bridge derives declared targets and existing
agents/worktrees from conventional repository topology and their owning machine
registries, without separate topology registration or a hand-authored roster.
Explicit profiles retain priority. Source changes invalidate derived views
without blind configuration writes or disruptive restarts; unavailable discovery
is not authoritative emptiness, and observation grants no enrollment or control.

### bridge-as-agent-delegation

The bridge can present itself upstream as an agent that routes work to a named
downstream agent. Host-to-sub-agent delegation reuses the same session manager,
event ledger, and resolver layer rather than inventing a second protocol.

### peer-bridge-session-ownership

A target-local bridge may own a remote coordination relationship, while the
target Driver owns the processes and broker. The host bridge can be a peer
client or reach the Driver directly; target execution survives host-link churn
without requiring a target-local coordination suite.

### multiplexed-remote-control-and-observation

A consumer can control and observe multiple remote targets through shared
reach while each logical operation retains its own target, caller, outcome,
and history position. Aggregating observations does not merge those identities
or make resource use grow with an independently owned connection for every
observed session. A slow, disconnected, or incompatible participant is reported
within the transport's bounded recovery policy, not hidden behind an apparently
healthy process.

### live-session-messaging

The bridge can deliver attributed messages to sessions that already exist:
bridge-owned sessions, peer-owned sessions, and registered interactive sessions.
Prompts, notifications, requests, replies, and broadcasts preserve sender
identity so agent-to-agent traffic never masquerades as operator input.

### single-stream-message-admission

Prompts for a session enter one serialized conversation stream managed by the
session's controller. A busy target durably queues incoming prompts in order
until it can admit the next turn. Anti-retry protection relies on
caller-supplied deduplication keys and receiver tolerance for parallel or
retried submissions (returning the existing acceptance for a matching key and
queueing concurrent distinct prompts), rather than cross-network exactly-once
proofs. This is the coordination layer's concretization of the parent fabric's
ordered, deduplicated message-delivery contract.

### three-control-patterns

The bridge supports three honest ways to reach a target over one substrate:
**full headless control** of a bridge-hosted agent, **side-exchange or broadcast**
with an already-running session, and **takeover** by stopping a headed session
and resuming its context headlessly. A caller chooses by desired ownership, not
by wiring a bespoke transport.

### interactive-session-representation

An interactive session can be represented through the bridge's ordinary session
surface even when the bridge does not own its process. That representation is
best-effort and fidelity-honest: it exposes what can be known and mediated
safely, and leaves human-terminal permission decisions with the surface that
actually owns them.

### observable-mesh-status

The mesh is inspectable: sessions, subscribers, context use, turn status,
delivery progress, topology, capability resolution, peer reachability, drain
state, current heads, and stranded hosts are visible from logs, CLI output, and
event streams before a caller needs to guess.

### evidence-backed-session-presence

A caller can inspect whether a session is working, waiting for human input,
at rest under its execution mode, shut down, or not sufficiently observable.
The answer is derived from the target's recorded execution rather than its
own activity claim. Pending permission requests and the distinction between
interactive and unattended work remain visible; a sub-agent finishing does
not by itself settle the parent's turn. The observation carries freshness,
confidence, and a reason so a caller can distinguish evidence from inference.

### reported-session-consumption

A caller can inspect the consumption a session has actually reported, distinct
from how full its current context is. Cumulative figures survive resumes
without being counted anew at each report. Each figure retains its own report
provenance; an older known figure is distinguishable from a freshly reported
one. Multi-session summaries state their coverage, and missing reports remain
unknown rather than becoming zero spend or an apparently complete total.

### attributable-delegated-work

Where the agent runtime supplies sufficient evidence, the session timeline
distinguishes a sub-agent's lifecycle, tool activity, and output from the main
agent's work and relates it to the delegation that launched it. Attribution
enriches the existing transcript without duplicating content or delaying its
delivery. An optional or incomplete attribution feed never becomes a
prerequisite for ordinary session control.

### creator-provenance-distinct-from-caller-affinity

A hosted session can retain the creating Copilot session's identity separately
from the caller relationship used for reuse and delivery. That provenance
survives deliberate session replacement without rewriting history to name a
later observer as the creator. Missing or unsupported provenance is explicit;
it neither blocks otherwise valid creation nor grants control, changes caller
affinity, or advances a delivery cursor.

### continuity-aware-history-browsing

A consumer can browse older events in bounded, ordered pages independently of
live delivery. Each page belongs to one coherent history generation; a rebuild
between pages invalidates the old position visibly instead of silently mixing
histories, skipping events, or duplicating them. Historical browsing never
acknowledges or consumes the caller's live output.

### one-canonical-deploy-path

There is exactly **one** way the bridge daemon ever updates — an install, a
background reconcile, and an operator-invoked update all resolve to the same
generation-cutover behavior. Nothing named "restart" or "redeploy" is a
lighter-weight, un-orchestrated alternative that skips draining or the
session-host handoff; a raw stop/start of the daemon process is not a
supported maintenance path.

### graceful-deployment-and-version-survival

Bridge updates cooperate with live sessions. Frontends reattach where compatible;
in-flight work is drained, cancelled-and-resumed, or handed off deliberately; and
older hosts remain bounded but alive long enough for their children to reach a
safe stop. The prior generation confirms the next generation is actually up
before it lets go of anything, and each session-host's ownership moves from one
generation to the next individually and durably recorded — never inferred from
"the new daemon is reachable" alone.

### observable-deployment-freshness

An operator can distinguish the installed payload, selected runtime, and
generation actually serving sessions. Reconciliation evidence distinguishes
an attempt that started from one that completed successfully, failed, or has
not reported its outcome. Installing files is not proof that the serving
generation changed, and a candidate's readiness is not proof of promotion.

### version-skew-safe-contract-evolution

The bridge can add and adopt new protocol generations, optional capabilities,
provider behavior, and durable metadata while current and previous supported
participants coexist. New behavior is negotiated and canaried for new sessions;
existing sessions keep the adapter and authority model they selected; retirement
waits for evidence that no live session, recoverable record, or rollback path
still requires the older contract.

### reach-active-worktrees-and-configured-repos

A caller can address agents in active worktrees and in configured projects the
fabric knows how to resolve, including projects whose working body lives on
another machine or venue provider. The reachable set is a catalog, not a
collection of one-off connection recipes.

### any-session-any-registered-worktree-regardless-of-liveness

A caller asking for a specific session by ID gets an honest answer for **any
worktree the fabric has ever registered** — not only the ones currently
hosting a live process. Liveness changes *how* the answer is produced (a
hosted child answers directly; a represented interactive session answers
through its adapter; neither answers, and a cold-store provider is asked
instead), never *whether* one is attempted. The caller is never required to
already know a session is dead before asking for it. This applies to a
session's **transcript/event content**, not only its metadata — including a
**solo session with no worktree at all**: the same cold-store answer that
resolves a worktree-scoped session's content resolves a bare session id's
content too, so a consumer with only a session id in hand never needs a
separate archival dependency just to render the transcript.

### listing-defaults-to-registered-excludes-archived

A single, explicitly-addressed session or worktree is always resolvable (see
*any-session-any-registered-worktree-regardless-of-liveness* above) — but an
**enumeration** has one bridge-facing surface, scoped by default to the project
selected by the repository entry point or current directory. Every worktree
in the ground owner's registered roster with recorded session history is
represented, running or dormant. Sessionless worktrees are potential targets,
not bridge rows. Archived worktrees remain explicitly opt-in and resolvable
through the cold-store path.

Live anchor and ordinary-directory conversations are valid bridges. Dormant
anchor conversations stay out of the default roster; an explicit archive
lookup can recover their history without flooding ordinary discovery.

Machine, project, namespace, lifecycle and live-state filters refine this same
inventory. Each row makes hosting kind, transport, location, creator and current
controller legible, with title, disposition and activity when already available.
Lifecycle, observed process liveness and control availability remain distinct.
A known running conversation with failed registration remains visible as
unavailable for control rather than disappearing or being advertised usable.

`agent-bridge list --active --fleet --json` is the common way to discover active
conversations across the declared fleet. Active filtering applies to the same
row model as ordinary listing, not a second live-session catalog. The
`live-sessions` listing is deprecated through a supported alias transition;
callers do not need to know a conversation's hosting mode to choose an inventory.

Fleet discovery composes declared machine and venue owners, including CDEs,
instead of assuming every venue is a plain SSH alias. Each source retains its
own observation time, freshness, completeness and failure. Unreachable or unknown
hosts never imply zero conversations; malformed source rows never prove absence.
Configured exclusions remain visible without probing the excluded resources.
Listing does not create, resume or repair a conversation or its provider.

### potential-target-discovery

Potential placements have their own discoverable surface: sessionless
worktrees, worktree-capable anchor roots, containers, CodeSpaces, configured ACP
hosts and supported external endpoints. Target observations show existing
assignment and the normal allocation behavior that explicit creation would
use. Discovery never itself creates, resumes, enrolls or replaces a conversation.
Agents can discover the additional namespaces and scope controls rather than
treating one empty or unavailable source as the end of the search.

### complete-and-bounded-inventory-evidence

Bridge inventory composes the existing workspace, hosting, registration and
venue authorities with bounded, cached-at-hand observations. An unavailable,
stale or partial source is reported independently, never counted as a complete
empty set. Metadata can remain useful when control is unavailable; discovery
does not manufacture live authority, scan every transcript or start services
merely to improve a listing.

### resolve-by-any-origin-reference

A caller rarely starts with a session ID in hand — it has a worktree ID, or a
delegated task's own reference (an agent-dispatch task id, a queue entry, any
other origin's durable handle on the work). The fabric resolves **any** of
these to the same session the same way: derive the worktree, then apply
*any-session-any-registered-worktree-regardless-of-liveness* to it. No caller
invents its own naming convention or per-consumer lookup to get there — a
Neuron Forge deep-link, a Dampener review-status link, an Adjudication Board
run record, and a human reading agent-dispatch's own history all resolve
through the identical primitive. Where the reference is a delegated task,
resolution consults the delegation layer's own durable attachment history
(not only its current live owner) so a caller can still resolve a task whose
current session has since moved on or ended.

### satellite-exposure-and-federation

A field or otherwise one-way-reachable machine can expose its local bridge to
the mesh through a reverse tunnel or gateway while it is online. It participates
as a provider on the terms its reachability and policy allow, rather than being
limited to a tunnel-only client.

### context-aware-in-place-handoff

A hosted session can roll itself to a successor in the same worktree when asked
or when context pressure requires it under policy. The retiring session's
continuation seeds the successor, the head moves deliberately, and watchers are
told that the work continues under the successor identity. The bridge requests
this changeover from the owning execution provider; generic handoff policy and
durable worktree succession remain outside its process mechanics.

## Behaviors

### own-the-lifetime

If the bridge creates or adopts a coordinated session, it owns the coordination
relationship, while the selected Driver or other provider owns execution.
Clients, UI/fronts and other agents attach as consumers or callers; watching
a session does not make the watcher its process owner.

### reattach-never-kill

A bridge frontend restart, client disconnect, or UI/front remount reconciles to
live Session Hosts and durable state. It does not kill an active child merely
because the observing process changed versions or lost its connection.

### drain-before-letting-go

Stopping, updating, cutting over, or retiring a session first seeks a safe
state: finish the turn, cancel gracefully, mark for resume, carry context
forward, and only then let go. A hard kill is an explicit last resort, never the
normal maintenance path.

### stop-intent-does-not-resurrect-work

A wind-down notice cannot undo a concurrent stop by resuming, recreating, or
handing the target off to a successor. An expired notice is withdrawn from
pending delivery so it cannot surprise a later resumed session. A participant
that cannot uphold those protections refuses the cooperative operation before
admitting the notice, rather than substituting a weaker success.

### acknowledgement-is-not-confirmation

A grace deadline expiring does not establish acknowledgement, and a provider
accepting a stop does not establish the final session state. Unacknowledged,
blocked, or unconfirmed outcomes remain visible. Confirming the session is
stopped does not claim every retained host or background resource was reclaimed;
their lifetime remains governed by their owning contract. Honest reporting of
unconfirmed state does not require blocking future work indefinitely until a
distributed positive proof arrives when live rediscovery and idempotent retries
can safely converge.

### the next generation earns the handoff, never assumes it

A new daemon generation is not entitled to a session-host merely by starting
successfully. It acquires that specific host's ownership claim — durably, one
host at a time — and only the prior generation that actually held the claim
releases it. A generation that dies before releasing leaves its claims
recognizably stale rather than silently orphaned, so a **later** generation can
recover them without ever needing to talk to the process that held them.

### the outgoing generation waits for confirmation, not for Copilot

The prior generation's only obligations before it may terminate are: see the
next generation actually running, hand off (or durably record as stale-
recoverable) every session-host claim it held, and let any single in-flight
event finish crossing the wire. It never waits on a Copilot turn, a client, or
anything the *next* generation is now responsible for — that dependency is
exactly what turns an update into an outage.

### readiness-does-not-grant-session-custody

A candidate generation can become ready without displacing the frontend
currently driving a Session Host. It adopts that host only after promotion
and a valid ownership transfer or verified stale-owner recovery. Readiness,
location updates, and metadata refreshes do not themselves change custody,
and a stale snapshot cannot overwrite a newer owner's durable claim.

### deployment-and-recovery-share-transition-authority

Concurrent deployment, maintenance, and interrupted-transition recovery
coordinate under the service model's
[*zero-downtime-cutover*](../../plugin-services/README.md#zero-downtime-cutover)
contract. A second caller waits or reports bounded contention instead of
undoing a live transition. Recovery distinguishes a genuinely abandoned
generation change from one whose owner is still carrying it out.

### one-owner-many-callers

A hosted session has one controller for turn submission, while many consumers may
read or request work through that controller. The bridge serializes competing
turns into one transcript so callers converge on shared state instead of staging
a custody fight. Caller-supplied deduplication keys keep retries from creating
duplicate turns, while concurrent distinct requests queue cleanly in order
instead of demanding cross-network atomicity before admission.

### attention-requires-a-live-relationship

The bridge releases an attached caller or retained subscriber at each attention
boundary selected by the caller or governing policy. A deliberate session
handoff carries the subscription to the successor unless handoff itself requires
a caller decision. If a caller deliberately detaches without retaining such a
relationship, the bridge preserves the target and its durable state but does not
pretend it can later wake that caller's model loop.

### any-agent-delivery

The bridge delivers by the path that matches ownership and reachability: local
hosted session, peer bridge, bridge-as-agent route, namespace provider, or
registered interactive inbox. The caller asks for the agent or session; the
fabric chooses the route it can guarantee.

### project-addressed-invocation

The bridge is addressable against an explicitly named project — `--project`, or
the per-project `<repo>` binstub that supplies it — with the same result as
being CWD-anchored inside that project. Starting, sending to, waiting on, or
inspecting an agent/session for a project therefore works as `<repo> bridge …` as
readily as `agent-bridge --project <repo> …`, so a CWD-neutral front drives the
mesh for a specific project without standing in its checkout. This is the
coordination layer's concretization of the parent fabric's
§Features/address-any-project and §Behaviors/project-addressed-not-cwd-bound.

### capability-probe-then-fallback

A richer route is chosen only after the specific machine, namespace, worktree,
agent, and session combination proves serviceable. If a peer path, live
injection, or namespace route is unavailable, the bridge falls back to a safe
simpler path or refuses clearly.

### uncertain-effects-are-not-blindly-replayed

Anti-retry safety across networked boundaries belongs to **caller-supplied
deduplication / idempotency keys** and **receiver tolerance for parallel and
duplicate requests**, not distributed positive proofs of absence. Callers retry
mutating operations (create, start, submit, stop) with the same deduplication
key, and the receiver returns the existing session, turn, or outcome when the
key matches or converges safely on concurrent requests. Where no key is
supplied, transport or timeout uncertainty is reported honestly and reconciled
via live rediscovery rather than locking the target indefinitely pending an
unobtainable cross-network proof. Safe retries and replayable observation
remain available. Compatibility is assessed for the semantics actually
requested, without needlessly requiring newer semantics for an otherwise
supported operation.

### negotiate-before-side-effects

A new session or ownership transition selects a mutually supported semantic
contract before it claims a venue, launches a child, adopts a relay, publishes a
route, or admits a prompt. An unsupported capability fails or degrades with an
explicit reason before partially authoritative resources are created.

### session-contract-survives-default-changes

Changing the preferred contract for new sessions does not reinterpret an
existing session. Its selected adapter, source authority, identity, and
ownership semantics survive frontend replacement, provider updates, and
rollback until that session ends or a separately proven handoff changes them.

### readers-expand-before-writers

New behavior is never preferred before every supported reader and recovery path
can interpret it safely. No supported older writer may erase ownership,
authorization, or identity evidence merely because it does not understand newer
metadata.

### prompt-injection-requires-single-stream-proof

A route may inject a prompt into an existing interactive session when it can
resolve the live controller (including by rediscovering the target's
registration files after a disconnect), serialize admission there, and honor
caller-supplied deduplication keys. Queueing through that controller is the
normal answer when the target is busy, without requiring cross-network proof
chains before admission. If a route cannot reach a live controller, it may
expose presence, status, or attributed notification delivery, but must not
present itself as a reliable prompt inbox.

### transparent-acp-passthrough

The bridge routes and multiplexes agent protocol traffic without inventing a
competing dialogue. Protocol interpretation belongs at the protocol edge; the
bridge preserves the downstream agent's semantics while adding routing,
ownership, and recovery.

### host-protocol-above-agent-protocol

AHP and ACP occupy different layers. For bridge-owned resources, the AHP face
owns shared client-visible host state, subscriptions, ordering, replay, and
named capabilities; the ACP face drives the downstream agent. A bridge never
labels an ACP transport, session-host envelope, or REST event stream as AHP
merely because the same conversation passes through it.

### native-hosts-are-feature-detected-peers

When the underlying CLI supplies a released, stable AHP host of its own, the
bridge and its clients interoperate through that public contract. The bridge may
delegate a local primitive to the native host or coexist as the richer
multi-venue host by owning distinct resources. It never creates parallel
lifecycle or replay authority for a native-owned session, never hard-depends on
unreleased internals, and never drops its durable routing, recovery, or remote
capabilities in the name of convergence.

### represent-at-honest-fidelity

When representing a session it does not own, the bridge reports the fidelity it
can actually guarantee. A lower-fidelity truthful view is preferred over a
high-fidelity illusion, and control that cannot be mediated safely is left with
the surface that genuinely owns it.

### unknown-observation-is-not-a-verdict

Unreadable, truncated, unsupported, or ambiguous evidence remains visibly
unknown or unattributed, never a fabricated idle state, zero consumption, or
confident assignment to another agent. Any heuristic is labelled as such.
Inspection does not submit a prompt, resume the target, seize ownership, or
turn a historical observation into proof that a destructive action is safe.
This governs honest reporting and local safety; it does not require locking a
session permanently pending an external proof-of-death when live rediscovery
and caller-supplied deduplication keys allow safe recovery.

### inherits-runtime-service-invariants

The bridge inherits the applicable
[plugin-service contracts](../../plugin-services/README.md): independently
owned runtime and installation state, discoverable and minimally exposed local
control, graceful optional composition, supported version skew, and safe
generation cutover. Observation and attribution enrich that service without
adding a rival daemon, a mandatory sibling, or a second ownership authority.

### cursor-stable-replay

Event IDs and delivery cursors remain stable across frontend cycles and
reattach. If recovery must rebuild a stream, consumers converge on the rebuilt
authoritative log rather than silently diverging.

### remote-replay-retains-hosting-authority

Forwarding an event does not acknowledge it for the consumer. Remote delivery
retains the hosting bridge's ordered history and caller-specific position until
the intended consumer acknowledges delivery. Reconnects resume from that durable
authority; changed history, replay gaps, or exhausted delivery capacity require an explicit
reconciliation outcome rather than silent loss or a second local event ledger.

### eventual-terminal-reconciliation

A session never remains indefinitely "running" after its turn has actually
ended. Clean finish, child death, interrupted stream, and frontend loss all
eventually reconcile to a persisted terminal turn state. Read surfaces also
derive an **at-rest** verdict from the durable event tail, so a stale ACP
"live/running" flag cannot hide a completed response from schedulers waiting on
the turn boundary.

### cache-is-a-hint-never-authority

The bridge may cache liveness, status, or reachability for performance, but a
cache is a **hint**, not a verdict. A cache miss, a stale entry, or any
ambiguity between what the cache claims and what a decision actually needs
requires a live probe of the real target before the bridge or a consumer acts
on it; the fresh result then backfills the cache rather than being discarded.
This governs the bridge's own internal state (e.g. a session's durable
`status` after a daemon restart or redeploy) exactly as it governs an external
reader deciding whether to resume a session the bridge reports on: neither may
treat a cached or persisted value as ground truth for a consequential
decision (resume, recovery, takeover) without a live check backing it up. A
three-tier **hot/warm/cold** liveness read (always observed, never
cache-gated) is the reference shape for that live check.

### local-first-peer-mesh

Every participating bridge can host local sessions and initiate outbound reach.
The mesh does not require a single central bridge to become the only neck the
whole fabric depends on.

### archived-is-opt-in-never-ambient

Every worktree- or session-listing surface treats an **archived** worktree
(agent-worktrees' own post-finalization terminus) as excluded by default,
mirroring agent-worktrees' own registered-by-default listing. Inclusion is a
caller's explicit ask (a parameter, a flag, a dedicated route), never the
ambient default a generic listing quietly widens to over time.

### attributed-prompt-injection

Every injected message is attributed to its sender and kind. Agent-to-agent and
system-to-agent traffic is distinguishable from operator input, so live-session
messaging remains collaboration rather than impersonation.

### authenticated-local-control

Control surfaces stay within the user's established access boundary or cross
it through an explicitly secured transport. Container network bridges
authenticate through their proxy wrappers; a raw listener is not a substitute.
The [shared service boundary](../../plugin-services/README.md#user-owned-coordination-boundary)
does not require another per-agent token inside that scope. The bridge is a
coordination control plane, not a public prompt socket.

### lossless-message-recovery

Accepted messages remain durably recoverable across disconnects, timeouts and
consumer restarts via cursor-stable replay and caller-supplied deduplication
keys. Delivery acceptance, observed consumption and semantic completion remain
distinct. Lost replies do not acknowledge or discard a message; retries carry
the original deduplication key so the receiver returns the existing acceptance
or converges without requiring a distributed absence proof. Integrity checks
protect the retained input against corruption and accidental identity reuse.

### connection-loss-never-destroys-the-target

Losing the relationship between a caller and a target never destroys the target.
The target's execution provider keeps the session alive until the connection can be
re-established, the session reaches a safe stop, or an explicit policy action
retires it.

### deliberate-creation-prefer-owned

Creating a new worktree or conversation is deliberate. When a live or
rediscoverable session already occupies a placement, concurrent or repeated
creation requests carrying the same target or deduplication key converge on
that incumbent (or refuse clearly, naming the incumbent and the supported
resume or end operation) rather than launching competing twins. Reconnecting
after a disconnect or daemon restart rediscovers live Session Hosts from target
registration files first, rather than treating an unreachable or stale record
as a permanent lockout that blocks recovery until manual intervention. Stopping
preserves assignment and conversation history; ending releases the assignment
without erasing that history.

An anchor-root creation normally allocates a managed worktree. Direct anchor
creation requires explicit anchor selection and a scoped break-glass action.
Anchor placement does not silently admit additional independent bridges; an
exception to its single-assignment rule is equally explicit. These exceptions
do not bypass repository hosting policy, original custody or unresolved effects.

### handoff-carries-context-and-announces-the-changeover

When the bridge rolls a hosted session to a successor, it carries a continuation
brief into the successor's opening context and announces the changeover on the
session event surface. Watchers follow the baton instead of mistaking a
deliberate handoff for a death.

### federate-over-mesh-or-gateway

Bridges default to federation. A bridge can discover peers and present the union
of reachable bridges and sessions from any seat, over a peer mesh, gateway, or
other secured rendezvous, without requiring hand-wired connections to every
participant.

### reachability-may-be-one-way-and-gated

Reachability may be asymmetric. A satellite or field machine may join by
initiating outbound registration and exposing its agents while online, and a
machine may deliberately gate outbound reach until policy allows it.

## Non-Goals / Boundaries

- **Not the task queue.** Durable, claimable, fire-and-forget work belongs to
  agent-dispatch. The bridge may embody or message workers, but queue state and
  scheduling are sibling-layer concerns.
- **Not the git worktree or agency-state manager.** agent-worktrees owns
  worktree creation, finalization, relationships, claims, disposition, and
  durable execution lineage. The bridge hosts or coordinates execution against
  that state.
- **Not the Copilot execution core.** Session Host and direct-Copilot mux
  wrapping belong to the independent Copilot Driver, not to Bridge.
- **Not a second native session extension.** The Driver connector replaces
  Bridge's own SDK session extension; Bridge coordination does not require
  a competing receiver or input driver inside the native conversation.
- **Not the universal interactive Copilot host.** The bridge is an honest
  coordination client of the Driver and other hosts. It does not
  require every CLI, SDK, App, multiplexer, or third-party rig to surrender its
  native process and interaction ownership.
- **Not the connectivity provisioner.** SSH keys, host adoption, tunnel setup,
  and reachability verification belong to the connectivity layer; the bridge
  routes over declared reachability.
- **Not multiple deploy behaviors.** A separate "just restart it" maintenance
  path that bypasses the session-host handoff is not a smaller, faster
  alternative — it is an outage the vision explicitly excludes. Any operator
  or automated affordance that stops and starts the daemon goes through the
  same one cutover.
- **Not a web UX.** A rich UI/front may consume the bridge, but the bridge is the
  runtime and headless control plane underneath it.
- **Not a scheduler inside the caller.** The bridge can hold an attached
  invocation or subscription until attention is required, but cannot promise to
  wake a caller that detached without retaining an attention subscription.
- **Not package-version lockstep.** Correctness does not depend on every client,
  daemon, host, provider, or venue plugin converging on the same build before a
  supported feature can be used safely.
- **Not a private reimplementation of a native local host.** The bridge exposes
  a standards-compatible host boundary and retains its differentiated
  multi-venue coordination value. Released native hosts are feature-detected
  peers or providers, not private internals to copy or require.
- **Not a credential broker.** The bridge launches sessions in environments that
  may carry credentials; credential storage, ceremonies, and policy live in the
  trust layer or host environment.
- **Not an account-per-agent model.** The mesh coordinates sessions and
  worktrees under existing identities rather than minting a separate account for
  every agent.
- **Not a specification.** This vision fixes role, guarantees, and behaviors. It
  does not pin endpoints, ports, database schemas, command grammar, token
  formats, process managers, or on-disk formats.

## See Also

- Parent vision: [agent-fabric](../../agent-fabric/README.md) — §Concepts/
  *agent-bridge — the coordination layer*.
- Cross-cutting hosting vision:
  [session-hosting](../../session-hosting/README.md) — the provider boundary
  agent-bridge consumes for its coordinated sessions.
- Execution app: [Copilot Driver](../agent-remote-driver/README.md) — owns
  Session Host, mux wrapping and the minimal hoistable receiving package.
- Cross-cutting service vision:
  [plugin-services](../../plugin-services/README.md) — the installation,
  lifecycle, composition, and version-skew contracts inherited by this runtime.
- Sibling leaf: [agent-dispatch](../agent-dispatch/README.md) — the delegation
  layer that records claimable work, may embody workers through this runtime,
  and can hibernate a genuinely asynchronous wait until work needs attention.
- Sibling leaf: [agent-ssh](../agent-ssh/README.md) — the connectivity authority
  for the bridge's static/SSH-backed reach.
- Related: [machine-fleet](../../machine-fleet/README.md) — optional
  driver-based Gateway routing over the same supported coordination contracts,
  without replacing bridge/session authority.
- Venue provider: [agent-codespaces](../agent-codespaces/README.md) — a remote
  venue presented through the bridge's coordination contract.
- Cold-store provider: [agent-logger](../agent-logger/README.md) — registers
  with the bridge to answer for a session that has nothing live, resolving its
  own local-filesystem-vs-durable-archive distinction internally.
- Reality docs: [`plugins/agent-bridge/README.md`](../../../plugins/agent-bridge/README.md) ·
  [`plugins/agent-bridge/docs/architecture.md`](../../../plugins/agent-bridge/docs/architecture.md).

## Provenance

- **2026-12-09** — Reworked `single-stream-message-admission`,
  `one-owner-many-callers`, `uncertain-effects-are-not-blindly-replayed`,
  `prompt-injection-requires-single-stream-proof`, `lossless-message-recovery`,
  `deliberate-creation-prefer-owned`, `acknowledgement-is-not-confirmation`,
  and `unknown-observation-is-not-a-verdict` to replace distributed
  positive-proof and cross-network exactly-once demands with caller-supplied
  deduplication / idempotency keys, receiver tolerance for parallel and
  duplicate requests, and live registration-file rediscovery.

- **2026-10-09** — Folded back explicit execution-preference authority,
  compatible session reuse and preservation of confirmed launch choices.
  Kept requested, confirmed and unsupported choices distinct rather than
  implying that target-settings inheritance follows from a request alone.

- **2026-10-09** — Folded back shared remote-control transport, isolated logical
  observation, hosting-owned replay and acknowledgement, and the distinction
  between unavailable capability and uncertain admitted effects. Mined from
  the persistent carrier, remote-operation compatibility gates, aggregate
  observation surface, and process-boundary consumer paths.

- **2026-10-08** — Folded back faithful delivery decisions and cooperative
  stop with independently observable acknowledgement and final-state
  confirmation. Preserved ordinary admission policy, compatibility boundaries,
  resumable state, and protection against a wind-down notice resurrecting work.
  Derived from the delivery-result and cooperative-stop implementation.

- **2026-10-08** — Sharpened generation-handoff custody, shared deployment and
  recovery authority, and observable deployment freshness. Mined from the
  archived unified-cutover effort, current installer/Session Host paths, and
  running-generation and reconciliation evidence. Folded the cross-cutting
  transition-authority contract up into the service-model vision.

- **2026-10-08** — Folded back evidence-backed presence, reported consumption,
  conservative sub-agent attribution, creator provenance distinct from caller
  affinity, and continuity-aware history browsing. Kept observation separate
  from liveness and control authority, and linked the inherited service model.
  Derived from the session observation and attribution implementations and
  their architecture/delegation documentation.

- **2026-09-21** — Extended *any-session-any-registered-worktree-regardless
  -of-liveness* to explicitly cover transcript/event content (not only
  metadata) and solo sessions with no worktree at all. Implemented as a new
  ``GET /api/v1/sessions/{id}/transcript`` bare route, backed by the same
  cold-store provider the worktree-scoped transcript route already uses --
  closing a gap a downstream consumer's session-worktree-archive-linkout
  effort (Phase 2d) flagged as a small, feasible follow-up (letting a
  solo-session consumer, e.g. Neuron Forge, retire its own direct
  Permanent Record dependency).

- **2026-09-20** — Added *listing-defaults-to-registered-excludes-archived*
  (Features) and *archived-is-opt-in-never-ambient* (Behaviors): every
  worktree/session listing surface excludes an agent-worktrees-archived
  worktree by default, mirroring agent-worktrees' own new
  *registered-by-default-listing* (see that plugin's vision, same date).
  Mined from the same operator directive during `private-downstream-repo`
  `session-worktree-archive-linkout` Phase 2b: agent-bridge should not
  invent its own archival reconstruction for a worktree agent-worktrees has
  already tombstoned — it should simply respect that tombstone's default
  exclusion, surfacing it only on an explicit ask.
- **2026-09-20** — Closed a reality gap in *session and event ledger*: the
  concept already implied `acp_session_id` is the durable identity, but no
  session response exposed an unambiguous field callers could persist or
  deep-link with, so `session_id` (agent-bridge's own non-durable escrow id
  for a live session) got used instead in practice. Added a computed
  `durable_session_id` field (`acp_session_id` when known, else `session_id`)
  to every session response and documented the precedence explicitly.
  Prompted by tracing agent-dispatch's `owner_session_id` capture bug back to
  exactly this ambiguity, which had silently broken every downstream "View
  reviewer" deep link (copilot-extensions PR #2964).
- **2026-09-19** — Added *resolve-by-any-origin-reference*: a caller resolves
  a session from any durable origin handle (worktree ID, an agent-dispatch
  task reference, etc.), not only a session ID directly — through the same
  primitive `any-session-any-registered-worktree-regardless-of-liveness`
  already provides, extended to consult the delegation layer's own durable
  attachment history when resolving a delegated task. Prompted by a Dampener
  UI link reaching for a bespoke, per-consumer worktree-naming convention
  instead of a shared resolution primitive.
- **2026-09-12** — Added `cache-is-a-hint-never-authority`: a cache miss or
  ambiguity must trigger a live probe before a consequential decision, and the
  live result backfills the cache. Extends the vision to hold the bridge's own
  internal state (not just external consumers) to the same never-trust-cache-
  alone rule. Mined from operator guidance.
- **2026-09-04** — Clarified agent-bridge as one execution-host provider and
  coordination surface within a plural hosting ecosystem. Bridge-owned ACP and
  headless sessions retain durable hosting and replay, while CLI/mux, SDK, App,
  and third-party interactive hosts may remain peer providers. Durable worktree
  agency state stays with agent-worktrees.
- **2026-08-31** — Added explicit version-skew-safe contract evolution as the
  shared foundation beneath AHP host convergence and native-sub-agent-like
  delegation control. The foundation owns negotiation, session pinning,
  reader-before-writer rollout, and evidence-gated retirement; each convergence
  retains ownership of its public semantics. Tracked by #1460.
- **2026-08-30** — Extended the delegation model with native-sub-agent-like
  control semantics over the bridge's broader execution substrate: explicit
  attention subscriptions, honest detached operation, and a single-stream
  prompt-admission invariant. Clarified that ACP agent-runtime convergence and
  AHP native-host convergence advance in parallel without collapsing their
  ownership roles. Tracked by #1433.
- **2026-08-27** — Extended the vision to distinguish the upstream AHP
  client-to-host contract from downstream ACP agent control. Added the
  standards-compatible host surface and the released-surface convergence
  boundary for native local hosts, while retaining bridge-specific durable and
  multi-venue value.
- **2026-08-03** — Authored to give agent-bridge its own canonical plugin vision
  (the coordination-layer sibling of the agent-dispatch leaf), distilled and
  portabilized from a downstream facility's agent-bridge vision, surfaced while
  binding the fabric's address-any-project guidance at the agent-* leaves. Closes
  the structural gap that agent-bridge had no canonical per-plugin vision leaf
  alongside its siblings.
- **2026-09-18** — Added §Concepts/*cold-store providers* and
  §Features/*any-session-any-registered-worktree-regardless-of-liveness*.
  Course correction from a downstream facility's own build-out: retrieving a
  cold (no longer live) session's content was drifting toward a bespoke
  caller-side fallback (a consuming UI reaching around the bridge to a
  domain-specific archival service directly) instead of staying inside the
  bridge's existing single-caller-facing-surface promise. Generalized the
  already-proven `providers.d/` namespace-provider pattern (`codespace:`,
  `container:`) to a second provider *kind* — cold-store, keyed by capability
  (session retrieval) rather than address namespace — so the bridge remains
  the one thing every caller asks, whether the answer is live or not, while
  archival-format knowledge (unpacked vs. packed, local vs. durable archive)
  stays inside the provider that owns it. Paired with a new
  §Features/*cold-store-provider-registration* on the agent-logger leaf,
  which registers as the reference (and likely only) implementation.

- **2026-09-28** — Added §Concepts/*the daemon generation and its
  session-host handoff*, §Features/*one-canonical-deploy-path*, §Behaviors/
  *the next generation earns the handoff, never assumes it* and *the
  outgoing generation waits for confirmation, not for Copilot*, and a
  matching §Non-Goals/*not multiple deploy behaviors*. Prompted by a live
  incident: a facility's `agent-bridge` daemon hadn't picked up a needed fix
  in 18+ days despite repeated `copilot plugin update` runs, because the
  only update trigger (a `sessionStart` background-reconcile hook) is opt-in
  per project and was never enabled there — a silent, undetectable gap. That
  investigation also surfaced that `agent-bridge deploy` (a real ZDD cutover
  via the shared `zdd` lib's `CutoverOrchestrator`) and `agent-bridge service
  restart` (a raw stop-then-start with no cutover at all) are two genuinely
  different behaviors reachable for the same maintenance intent — exactly
  the kind of special-cased variant this revision closes off. It also
  surfaced that the generic cutover orchestrator coordinates only with the
  daemon's own drain endpoint, not with individual `session-host`
  subprocesses — durable session-host locations exist (`HostIndex`), but
  carry no per-generation ownership claim, no graceful-release notification,
  and no stale-claim recovery for an abruptly-terminated generation. Intent
  mined from the operator's own detailed redesign: a new generation stands
  up its slot, confirms liveness, and only then may the prior generation
  begin releasing session-host claims one at a time (durably recorded, so a
  future generation can recover a claim whose owner died mid-release);
  upstream callers are shielded by the existing routing/discovery seam
  (`zdd.routing`'s `active.json` table) the same way session-host clients
  already tolerate a daemon changeover. This vision states the *should-be*
  (one behavior, generation-scoped claims, liveness-gated handoff,
  caller-transparent cutover); the concrete claim schema, recovery protocol,
  and CLI unification are carved as the `agent-bridge-unified-zdd-cutover`
  effort, which also tracks the confirmed root cause of the 18-day gap.
