# Copilot Driver - Vision

- **Subject:** The minimal, independently distributed Copilot plugin and service
  in the `agent-remote-driver` namespace: Session Host, mux wrapping, discovery
  and a common ACP-compatible broker for headless and headed sessions.
- **Scope:** leaf (a concrete provider within the agent fabric)
- **Status:** Active
- **Last revised:** 2026-12-09
- **Reality docs:** [Remote Driver](../../../plugins/agent-remote-driver/README.md) ·
  [Bridge hosting](../../../plugins/agent-bridge/docs/architecture.md) ·
  [Worktrees mux support](../../../plugins/agent-worktrees/docs/mux.md)

## Purpose & Intent

A caller should be able to launch durable Copilot execution in a local or
remote location without installing a coordination suite there. The Copilot
Driver is the small execution substrate that makes this possible. It owns
Session Host and the Copilot mux wrapper rather than leaving those mechanics
inside Bridge, Worktrees or Worktree Manager.

The app supports ordinary host installation, but its primary distribution
objective is a compact, quickly installable redistributable. Bridge, Worktrees
or another authorized caller can carry that same selected package to a machine,
container or CodeSpace and obtain a usable session endpoint. Existing guest
coordination plugins and mutable global plugin settings are not prerequisites
for launch-scoped execution.

An ordinary machine installation enables the thin plugin globally and keeps
the independently installed Driver service running. Every subsequent native
Copilot session, including mux-wrapped interactive and hosted ACP execution,
is discoverable and controllable through Bridge from another authorized host.
The target needs neither Bridge, Worktrees nor Manager. The Driver supplies
the small receiving, discovery and control substrate; Bridge remains the
coordination client.

The Driver's native-session connector replaces the Bridge-specific SDK
extension. Registration, discovery and controlled delivery use that one
connector, not independently enabled extensions competing to drive the same
conversation. Bridge's coordination plugin, client and service remain consumers.
Mux execution is usable without Worktree Manager or Worktrees; those tools
can enrich the experience without owning or enabling the underlying mux.

Headless and headed launches share one Session Host broker. Callers receive
the same ACP-compatible control boundary and attributable endpoint, process
and native-session information regardless of presentation.

## Concepts & Components

### Independently installed application and thin plugin

The core app is independently installable and usable without loading a Copilot
plugin. The plugin is its connection and guidance surface, not its installer
or lifetime prerequisite. Its selected redistributable supplies the receiving
support needed for the chosen mode without importing a caller's whole runtime.

### Machine service and globally enabled connector

The ordinary installer owns the persistent service and its stable invocation,
health-gated replacement and reversible startup registration. It also enables
the selected thin plugin in the user's global Copilot configuration, preserving
unrelated settings. Neither session startup nor plugin activation is an
installer or the service's lifetime owner.

The service discovers native sessions and retained Hosts through their existing
execution identities and exposes them to authorized Bridge clients. An
unreachable target or incomplete inventory remains explicit, not an empty
fleet. Discovery, observation and mutation use the same selected Driver
generation and native session; transport access does not create control custody.

### Session Host broker

Session Host owns the session's broker endpoint, reservation and execution
record. It mediates one authoritative Copilot conversation with compatible
callers while preserving native identity, input ordering and reconnectable
observation. Broker attachment is distinct from control ownership.

### Headless execution

For a purely headless launch, Session Host directly owns the Copilot process
and serves its ACP interaction through a reachable HTTP/TCP endpoint. The
target owns the child lifetime; a caller disconnect does not end its work.

### Headed execution

For a headed launch, the Driver owns a mux wrapping Copilot in interactive
mode, with the requested opening prompt and selected extension present and
trusted from launch. The extension connects to Session Host rather than making
the coordination service its required broker. The mux supplies terminal
presentation and detach/reattach; Session Host supplies the common ACP-facing
session boundary. These are parts of one execution provider, not rival hosts
or separate conversations.

### Reserved execution identity

The endpoint reservation, host and child process identities, native session,
presentation and current control relationship are discoverable by the caller.
Reservation and readiness are distinct: a reserved port or running process
does not yet establish a bound native session or accepted opening prompt.

### Clients and venue transports

Bridge owns coordination, Worktrees owns durable workspace and agency state,
and Manager owns presentation and installation choices. They consume the
Driver rather than carrying independent Session Host or mux implementations.
Venue providers prepare and reach the selected environment; they do not
duplicate the Driver or acquire its execution custody merely by transporting it.

## Features

### quickly-installable-redistributable

The selected package can be delivered and made ready promptly on an eligible
target without source builds, a repository checkout or a full coordination
suite. Repeated use reuses compatible receiving support; missing prerequisites
and unsupported platforms are explicit rather than disguised as readiness.

### standalone-and-hoisted-use

Normal installation and caller-hoisted execution use the same core app and
hosting semantics. Either Bridge or Worktrees can request the minimal target
support directly, including when the target has neither plugin installed.

### common-acp-broker-endpoint

Both launch modes expose Session Host through an ACP-compatible HTTP/TCP
boundary. Mode changes presentation and child integration, not the identity or
basic control model a caller must understand.

### launch-scoped-extension-delivery

A headed launch carries its selected extension from session creation without
rewriting guest-global registrations. Trust is scoped to that supplied
extension; it is not blanket native tool permission or repository exposure
approval.

### machine-wide-session-visibility

An ordinary installation makes newly launched sessions visible without
per-repository enablement, a worktree registry or a full coordination daemon
on the target. Global enablement and launch-scoped receiving are complementary
installation modes of the same connector, not duplicate session drivers.
Mux presentation and hosted ACP execution both appear under their exact native
identities and support authorized remote enumeration, input and output reads.
Native consumption is distinct from transport or SDK acceptance; retries rely
on caller-supplied deduplication keys and live rediscovery of target
registration files rather than cross-network proof chains.

### attributable-launch-result

The caller can obtain endpoint/port reservation, process and native-session
information, and distinguish reservation, process creation, broker readiness,
native session/process binding, input readiness, opening-prompt acceptance and
completed restoration. Uncertain launch or delivery
outcomes retain the original identities for reconciliation.

### durable-control-and-terminal-reconnection

The same conversation and execution remain reachable after a caller or
presentation disconnect. Headed sessions can be observed and reattached at
the terminal while programmatic control continues through the broker.

### canonical-caller-convergence

Manager's session launch, Worktrees' embodiment and Copilot entrypoints, and
Bridge's creation and resume flows all consume this core. They do not retain
parallel Session Host or Copilot mux implementations behind those operations.
Standalone and remote callers use the same execution authority.

### single-native-session-connector

The Driver supplies the native SDK integration used for session registration,
discovery and controlled delivery. The independent Bridge session extension is
retired in favor of that connector, without retiring Bridge's coordination
interfaces. Convergence preserves supported callers, retained sessions and
uncertain deliveries rather than enabling two input drivers or replaying work.

### mode-appropriate-session-lifetime

Driver and Session Host processes remain alive for as long as their Copilot
execution needs them. Interactive CLI sessions remain live until closed by
the user; an idle foreground or detached terminal does not expire them.
Explicitly authorized owner retirement remains a distinct lifecycle action.

ACP execution can end when stopped by its caller, or after a configured idle
duration with no pending background tasks, agents or schedules. Ordinary
caller disconnect does not itself mean stopped, and foreground idle alone
cannot trigger this automatic retirement while background work remains.

### preserved-native-restoration

An explicitly selected stopped conversation can be restored without replacing
its native history or submitting its original seed again. Live incumbents and
pending handoffs remain subject to their existing custody.

## Behaviors

### one-core-owner-two-presentations

Session Host and mux wrapping belong to this app, not internal branches or
copied launch implementations in Bridge, Worktrees or Manager. Headed
extension integration and headless child control converge at the same broker.
Other native or third-party hosting providers remain independent peers.

### target-execution-outlives-the-caller

The target-owned execution survives loss of the installing/launching caller
and closure of that caller's cleanup boundary. A running process observed
before caller cleanup is not proof of durable launch.

### idle-expiration-preserves-pending-work

ACP idle expiration observes the hosted runtime's pending-work state, including
background tasks, agents and schedules. The idle allowance does not silently
cancel that work or invent an empty pending set from unavailable evidence.
Interactive CLI lifetime is not governed by the ACP idle-expiration policy.

### one-conversation-one-controller

Both modes preserve one ordered input stream and exclusive mutation custody,
with observation available independently. Human takeover, a driver change or
a frontend upgrade cannot silently fork the conversation or regain a revoked
control relationship.

### preserve-state-through-package-replacement

Replacing or removing a caller's coordination tooling does not retire the
Driver's live sessions. App replacement preserves durable records and
configuration, and treats incoming readiness and current selection separately
from the safe retirement of old session keepers.

### compatible-runtime-not-package-equality

Callers use support advertised by the selected app and running broker.
Extraction and rollout preserve supported upgrade/rollback paths and native
session custody; an incompatible requirement is refused before effects.

### prompt-and-permission-honesty

Initial prompts retain their exact content and caller-supplied deduplication
identity so retries converge cleanly without duplicating turns, rather than
requiring cross-network positive proofs before recovery. Scoped extension trust
and broker access do not waive native permissions, repository hosting policy or
the authority required for consequential actions.

## Non-Goals / Boundaries

- **Not a coordination suite.** No task queue, machine topology, fleet
  scheduler, worktree store, PR authority or maintenance-window policy lives
  in the core.
- **Not Manager-dependent mux support.** Manager and Worktrees are optional
  clients, not prerequisites for mux execution or the owners of its native
  integration. Their absence does not remove a standalone Driver's mux support.
- **Not a venue provisioner.** Creating machines, containers or CodeSpaces
  and obtaining remote access remain with their existing owners.
- **Not a universal host replacement.** SDK, AHP, application and third-party
  providers can compose or coexist under the provider-neutral hosting model.
- **Not a default-mode change.** Common broker ownership does not promote
  headed execution over headless execution or bypass the separate default
  validation decision.
- **Not a specification.** Wire schemas, package formats, command grammar,
  fixed ports and launch flags belong to implementation contracts.

## See Also

- Parent: [agent-fabric](../../agent-fabric/README.md)
- Hosting boundary: [session-hosting](../../session-hosting/README.md)
- Coordination client: [agent-bridge](../agent-bridge/README.md)
- Agency client: [agent-worktrees](../agent-worktrees/README.md)
- Presentation client: [installer](../../installer/README.md)
- Remote presentation: [remote-interactive-sessions](../../remote-interactive-sessions/README.md)
- Default-presentation question: [cli-default-bridging](../../cli-default-bridging/README.md)
- Distribution: [runtime assembly](../../plugin-services/runtime-assembly/README.md)
- Replacement: [authoritative runtime replacement](../../installer/README.md#authoritative-runtime-replacement)

## Provenance

- **2026-12-09** - Aligned `machine-wide-session-visibility` and
  `prompt-and-permission-honesty` with the suite-wide distributed pragmatism
  invariant: retries converge via caller-supplied deduplication keys and live
  registration-file rediscovery rather than cross-network positive proofs.
- **2026-11-25** - Made Driver-owned mux handling independent of Manager and
  stated retirement of the Bridge-specific session extension in favor of the
  Driver connector, preserving Bridge's coordination role.
- **2026-11-21** - Clarified ordinary machine installation as a globally
  enabled thin connector plus independently supervised service, with both
  presentations reachable through Bridge without a target coordination suite.
- **2026-11-05** - Factored the shared Copilot execution substrate into an
  independently distributed app, with Session Host brokering both direct
  headless children and extension-connected interactive mux sessions.
