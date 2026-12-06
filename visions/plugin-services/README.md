# Plugin Service Model — Vision

- **Subject:** The copilot-extensions **service and connector model** — how
  independently installed applications expose and coordinate services, and how
  lightweight Copilot plugins reach them.
- **Scope:** branch (links cross-cutting and per-plugin child visions)
- **Status:** Active
- **Last revised:** 2026-12-04
- **Reality docs:** [`docs/architecture.md`](../../docs/architecture.md) ·
  [`docs/install-contract.md`](../../docs/install-contract.md) · each plugin's
  `docs/architecture.md`

## Purpose & Intent

Copilot plugins supply independently deliverable knowledge and connectors;
applications and services have their own installation and lifecycle owners.
Neither adoption implies the other. A connector resolves a compatible installed
backend or reports what is missing; enabling it never provisions that backend.
The north star: **independent components work on their own, and selected
components compose without hidden installation dependencies.**

Two forces are always in tension, and the model resolves them in the user's
favor:

- **À-la-carte independence.** No plugin may presume a sibling is installed, that
  a particular other service is running, or that any shared, machine-wide plumbing
  (a reverse proxy, a tunnel broker, a service registry, a central coordinator)
  exists. A lone install is a first-class configuration, not a degraded one.
- **Graceful composition.** When several plugins *are* present, they cooperate —
  discovering and reaching one another — without a mandatory central authority
  and without the user hand-wiring them together.

Success is a suite that feels coherent when fully installed, yet where every
service stands entirely on what its **own independent installation owner** deployed. The friction this
vision exists to abolish is the manual deconfliction of shared machine resources
— the hand-maintained port table, the per-platform "+1" workaround, the "which
service owns which address" bookkeeping — that turns adding or moving a service
into a coordination problem.

A third force sits alongside those two, guarding against a different failure
mode: **process count must never scale with agent activity.** A user running
one Copilot session and a user running ten concurrent sessions across as many
worktrees see the **same** set of long-lived service daemons on their machine —
never a process, console, or subprocess tree that multiplies per session, per
worktree, or per hook/extension invocation. Every session-lifecycle hook and
extension callback is **transient by contract**: it resolves identity, reaches
the one live daemon it needs, and exits — it is never itself the long-running
thing, and it never spawns one just to be sure.

## Concepts & Components

### Independent service startup lifetime

Ordinary updater execution remains caller-controlled, but accepted service
setup/start and the persistent service tree have their own lifecycle owner.
Updater cancellation, ancestor termination or cleanup cannot kill that work,
its required host/wrappers or its retained runtime. A cancellable control
client may observe an independent operation; it must not be that operation's
unacknowledged lifetime owner.

The [Installer lifetime boundary](../installer/README.md#foreground-update-and-independent-service-startup)
governs integrated updates and each application's standalone setup/start.
Single-writer, data compatibility, activation/recovery and protected-session
contracts still apply. A service-supervisor-owned Job or equivalent scope is
valid; production startup never claims durability from caller-contained
fallback or by weakening bounded helper/test cleanup.

### Reversible automatic-update inhibition

An automatic-update KillSwitch blocks only update requests explicitly classified
by `--auto`, without retaining inert jobs in the execution queue. Such jobs leave
with an explicit inhibited outcome stating that nothing ran. Manual update
without `--auto`, raw self-install, setup/install-source, doctor/list and ordinary
launch are not vetoed by that switch. Launch can skip its nested automatic update
without failing to use an admitted healthy runtime.

Request parsing and propagation preserve automatic versus manual classification.
Clearing the switch permits new automatic work; trusted source selection and
ordinary execution admission still apply.

Explicit operator-authorized repair remains available while automatic updates
are inhibited. One designated install driver can carry repair-as-needed
authority through its objective without asking again for each repair step.
Repair uses one live execution owner and preserves protected resources.
Stale incumbent fences, provenance and recovery protocols cannot veto explicit
replacement; the installer's
[authoritative runtime replacement contract](../installer/README.md#authoritative-runtime-replacement)
governs incoming readiness, complete current selection and independent,
central-service-only retirement. Inhibition does not terminate work that has
already started.

### Explicit integrated coordination profile

Alongside independently installed addons, an adopter can select the integrated
fleet-manager control product. It supplies one selected release/lifecycle system
for client, Gateway and node roles; runtime-backed Copilot adapters depend on
that explicitly adopted product instead of self-installing another runtime.
Static guidance remains independently useful.

The product ships as a **coordinated release**: one locked, mutually
compatible set of the suite's installable services, CLIs, and daemons. The
set is a shared core plus optional heavy environments, each with its own
dependency closure. A release is a unit of compatibility, not an instruction
to install or start everything in it. Each host gets only the closures of the
roles and optional capabilities selected for it. Every capability in the
release has four separate states: **installed code**, **available command**,
**configured role**, and **authorized resident execution**. Being in the
release never makes a capability present, callable, configured, or running by
itself.

Integrated control roles may share canonical coordination state after verified
authority migration, while accepted execution, credentials and heavy workers
retain appropriate failure boundaries. Every integrated role uses the same
declared lifecycle contract, not an independently invented updater/keepalive.
This does not weaken immutable-runtime, attributable invocation, safe cutover,
resource fencing, or existing standalone-service defaults.

- **Component runtime** — the self-contained versioned runtime and invocation
  surface an application or service's installation owner deploys, per the shared
  **install contract**. Its implementation and installation inputs are
  distributed independently of the Copilot connector. The installed runtime,
  not a plugin payload, git checkout or unowned ambient command, is what executes.
- **Drop-in contribution registry** — a consumer-owned `*.d` directory through
  which independently-installed plugins contribute manifests, pointers, or
  config fragments without importing across runtimes or editing one shared file.
  Presence is only a discovery candidate: the consumer validates provenance,
  current eligibility, and the referenced target before activating it.
- **Plugin-stack tier** — every plugin in the suite has one position in an
  ordered, one-way dependency stack (lowest first): agent-machines, agent-ssh,
  agent-worktrees, agent-mcp, agent-logger (optional), agent-vault (optional),
  agent-bridge, agent-codespaces/agent-containers, agent-dispatch, agent-index
  (highest). A plugin may call **downward** to a lower tier, with graceful
  degradation if that tier is absent — never **upward**, directly, to a higher
  tier. Functionality a higher tier owns is exposed to a lower tier only
  through a drop-in contribution registry the *lower* tier itself owns (the
  higher tier contributes into it), never by the lower tier importing or
  shelling out to the higher tier's own CLI.
- **Claim provider** — a plugin-stack instance of the drop-in contribution
  registry, scoped to "things a worktree can claim" (a dispatch task, a
  CodeSpace, a container). agent-worktrees owns the claims ledger and the
  claim-provider registry itself; a higher-tier plugin that introduces a new
  kind of claimable resource registers its claim **namespace** and a
  **status-check callback** into that registry, mirroring agent-bridge's own
  bridge-provider pattern for namespace resolution. agent-worktrees resolves
  the provider for a namespaced claim's prefix and asks it for status — it
  never hardcodes a call to a specific higher-tier sibling's CLI. A missing
  provider degrades only that claim's status resolution, never agent-
  worktrees' own claims commands.
- **Entity-relationship diagnosability** — the suite's durable entities
  (worktree, session, task, machine, agent, repo, project, bridge, container,
  codespace) and the claim refs that link them are each owned by exactly one
  plugin tier, but an operator or agent diagnosing a problem routinely needs to
  traverse *across* owners (a session's worktree, a worktree's handoff chain, a
  task's bridge state). That traversal must be answerable by composing a small,
  documented set of CLI commands — never by an ad-hoc script reading another
  plugin's private database file directly. A plugin that introduces a new
  cross-entity traversal question either points to the existing command(s) that
  answer it or adds the missing one; it is never left to bit-rot as tribal
  knowledge. See the `entity-relationship-model` pattern.
- **Service connector** — a plugin that reaches an independently installed
  service, rather than bundling or owning that service's implementation.
- **Local endpoint** — the machine-local address at which a running service is
  reached by its clients (its own CLI, other plugins, agents on the box). The
  vision constrains the *guarantees* of this endpoint, not its mechanism.
- **Endpoint discovery (rendezvous)** — how a client finds the *current*
  endpoint of a service without a human-managed constant. Discovery is the seam
  that makes endpoints collision-free and relocatable.
- **Lifecycle supervision** — the platform-native mechanism that realizes a
  service's declared availability contract, from user-session auto-run through
  restart-on-failure and pre-login operation.
- **Lifecycle tier** — the least-privileged supervision class that satisfies a
  service's actual availability needs: user-mode ensure/auto-run, scheduled
  activation, an installed system service, or a container whose orchestrator
  owns lifecycle. Moving upward is an explicit escalation, not the default.
- **Stable lifecycle launcher** — the durable invocation boundary registered
  with a supervisor once. It remains at one stable location while resolving the
  currently selected immutable runtime generation behind that boundary.
- **Single-instance lease** — the host-local claim that makes "**one active
  daemon per service per host**" an *asserted, repairable* property rather than a
  hope: a process becomes the active endpoint only by holding the lease, and a
  process that cannot acquire it stands down instead of racing. Ownership is
  liveness-reconciled, so a lease held by a dead process is reclaimable and a
  live owner is never displaced by accident. It is the seam that makes cutover
  reaping complete and the coalescing tier safe.
- **Work-coalescing singleton** — an *optional* service tier that folds many
  callers' identical, cheap, idempotent work onto a single warm, refcounted
  daemon (consolidating the warm runtime and shared upstream, never the callers'
  isolated state), instead of each caller spawning its own worker. A convenience
  over the always-correct inline path, never a dependency.
- **Transient hook / extension callback** — the code Copilot CLI itself invokes
  at a session-lifecycle point (session start, a tool call, an agent-host
  event) or through an injected extension. It is host-launched per invocation
  and by nature short-lived; the service model requires it to **stay** that way
  — resolve identity, reach the live daemon it needs, hand off, exit — rather
  than becoming, or spawning, a long-running process of its own.
- **Name-resolved repo/agent identity** — a repository, worktree-managed
  project, or agent is referenced everywhere in the suite by its **registered
  name** (or, for a not-yet-registered remote, its **remote URL**) — never by a
  filesystem path copied into a second store. Exactly **one** canonical
  registry per identity kind owns the current path for that name (e.g. a repo's
  `repos.yaml`/`projects.yaml`); every other component — a supervised-work
  pointer, a registered task's repo binding, a scheduled-task action, a drop-in
  declaration — carries the **name** and resolves today's path through that
  owner's own lookup at the moment it is needed, never by persisting a copy of
  the path into its own state. A worktree checkout's own directory name is a
  **per-session, per-machine identifier**, never a stable identity a downstream
  system may adopt as if it were the repo's name.
- **Install contract** — the uniform deploy/version/footprint agreement every
  independent runtime installation owner follows, so services deploy, update, and are audited the same
  way. See [`docs/install-contract.md`](../../docs/install-contract.md).
- **Marketplace-scoped installation** — the ownership boundary that lets
  independently versioned marketplaces ship same-named plugin ecosystems to one
  host without contending for runtime, state, lifecycle, adoption, discovery, or
  invocation resources. See the
  [Marketplace Installation Cells](installation-cells/README.md) child vision.
- **Runtime assembly & artifact admission** — how a host acquires, verifies,
  and assembles immutable runtime generations from an approved artifact
  source. It reuses the release pipeline's existing artifact identity and has
  one admission path for every entry point. See the
  [Runtime Assembly & Artifact Admission](runtime-assembly/README.md) child
  vision.
- **Disposable supporting runtimes** — noncritical supporting services,
  including Manager's replaceable tooling, can be removed while durable work,
  independently hosted sessions and critical machine-management connectivity
  survive. Credential relays are disposable, not a transport exemption. One
  retained local maintenance banner explains absence and vetoes automatic
  recreation. See
  [Disposable Supporting Runtimes](disposable-runtimes/README.md).
- **Per-plugin visions** — concrete leaves under `visions/plugins/<name>/` refine
  this model for a specific service. Linked from here as they are authored.
- **Vault service** - the [credential and authentication authority](../vault/README.md)
  owns credential lifecycle and durable transactions while Manager remains a
  stateless client. Its independent local deployment follows this service
  model; the explicitly adopted Gateway-backed Fleet standard profile supplies
  a central container through its existing deployment-manager lifecycle.

## Features

### connector-only-plugin-payloads

Copilot plugin payloads contain knowledge, capability declarations and bounded
client adapters, not backend service implementations or their deployment inputs.
Applications, command implementations and services remain independently
distributable and usable without Copilot or a plugin registry. Plugin delivery
and removal do not install, update or uninstall those components.

A plugin's name, implementation language or client entrypoint does not require
it to self-provision or adopt a legacy payload-local bootstrap model. Explicitly
declared adapter contracts remain validated as connectors and backends evolve.
Required capability, compatibility and missing-backend outcomes stay honest;
the separation does not make an unavailable service appear ready.

### compiler-free-first-party-execution

The suite's application implementation is interpreted code. Installation,
repair and ordinary execution do not require an end-user compiler or on-demand
compilation of embedded helper code. Moving application implementation into
release-built custom helpers is not an alternative to this boundary.

A narrowly scoped pre-interpreter containment adapter may be built ahead of
time when operating-system lifetime custody must exist before an interpreter
can be selected. Its reviewed source and qualified artifact travel together;
deployed callers never compile it. It establishes only the original caller's
finite process custody, not interpreter selection, application admission,
installation authority, a service or a new state store. Existing platform
runtime prerequisites remain explicit, and missing capability refuses rather
than weakening containment. This exception does not migrate application or
service implementation into compiled helpers.

Thin shell entrypoints and shared Python implementations use existing operating
system interfaces while preserving process identity, lifetime, containment,
filesystem custody and explicit uncertain outcomes. Bootstrap dependencies are
declared and qualified rather than hidden behind a compiler or runtime code
generation. Missing capability produces an attributable refusal, never a
weaker process-identity or cleanup fallback.

Existing operating-system facilities, supported interpreters and admitted
third-party binary distributions remain external dependencies; this boundary
does not require replacing their implementations. Their acquisition does not
silently fall back to compiling native dependencies.

### setup-owned-python-prerequisite

Each independently installable Python project declares the Python version it
needs. Its installation owner uses `uv` to acquire and manage a compatible
interpreter and construct its environment. A host needs no preinstalled Python,
particular system or user PATH ordering, global Python upgrade or manual
interpreter choice. Different projects can require different Python versions
on the same machine without changing one another's environments.

Every application launcher uses `uv` from PATH and delegates interpreter
installation/selection to it. Suite scripts do not assume where Python is
installed, including where `uv` stores it, or use bare PATH Python.

The [installer's uv-managed Python contract](../installer/README.md#uv-managed-python)
owns the same setup and launcher boundary for standalone and integrated use.

The same boundary covers bootstrap and standard-library helpers that run before
an application environment exists. Explicit setup establishes their declared
managed interpreter before Python-dependent installation work, without needing
Python to obtain Python or requiring another plugin's service. Installed
commands reach their selected project environment through `uv`; they do not
rediscover ambient Python or select another application generation.
Status and ordinary launch do not acquire an interpreter or repair setup.

Setup owns acquisition and useful missing/offline/unsupported-platform
diagnostics, not a new interpreter-attestation service. Existing OS execution
policy and dependency/source admission remain in force. Per-launch signature,
registry, physical-path attestation or disposable-location blacklists are not
substitutes for the declared managed environment. This does not waive
process-birth identity, containment, lease ownership, authenticated endpoints,
operation locks or safe cleanup.

### attributed-daemon-instances

Every shipped resident-service launch has attributable instance custody,
including source-only, native-supervised and container startup paths. Instance
identity is distinct from installed version and singleton generation. Owners
can discover their instances across isolated state roots without depending on a
running central service.

Explicitly ephemeral host-side test instances have renewable finite leases,
bounded maximum lifetimes and declared disposable runtime artifacts. Unattended
tests have safe defaults; interactive tests that may wait for human input
declare a pause-tolerant lifetime rather than inheriting an unattended deadline.
Lifetime renewal follows the actual test owner, independently of agent-turn
activity. Test teardown and independent expiry prevent permanent orphans;
ordinary authorized install/update reconciliation provides a cleanup backstop.

Cleanup preserves production service lifetime, election, cutover and protected
recoverable work. It acts only on explicitly disposable, expired instances with
verified process and artifact custody. Unknown ownership, reused process
identities, foreign or changed paths and unsettled effects remain visible holds,
never guessed termination or deletion. Source checkouts, installed code and
retained proof artifacts are not disposable instance state.

### progress-aware-service-and-tool-operations

Services, CLIs and tools share two independent time budgets: a **short
communication timeout** detects silence, while a **very long process timeout**
allows slow work and substantial grace for disruptions. Every update received
from the target renews the communication budget, including progress a caller
does not otherwise interpret. Progress does not renew the total process budget.
Healthy, observable work is not cut off by a short fixed wall-clock deadline.

Ordinary process and session startup reaches readiness within a minute
end-to-end. A separate disruption allowance is grace, not acceptable startup
latency. Readiness ends the startup budget; it does not impose that same budget
on a long-running turn or task after the process has started.

Progress is incremental and end-to-end across nested preparation and execution,
including state negotiation, lock waits, transport setup, session hosting,
repository synchronization, terminal preparation and capability synchronization.
Each owner exposes its activity while it happens; intermediate tools relay that
activity even when they handle only selected event meanings. A final elapsed-time
summary does not replace live signs of life.

Loss of communication and exhaustion of process lifetime are distinct,
explicit outcomes. Silence does not prove that execution failed or stopped, and
does not by itself authorize cancellation, replacement or replay. Recovery
preserves the existing operation and its acknowledgement uncertainty.

### capability-sized-runtime-dependencies

Each runtime carries the dependency closure needed for its selected capability,
not the union of every client, UI, host, model and optional transport role.
Lightweight callers remain light; expensive optional stacks have explicit
installation ownership. Dependency cost is measured across fresh installation,
downloads, resident processes and retained immutable generations, rather than
judged by package names or direct wheel size alone.

### seasoned-external-dependencies

Every declared external dependency version and every dependency selected for
installation has been released for at least seven days. This applies to build,
runtime, development, transitive and selected optional dependencies. A
repository-owned source dependency is attributable first-party input, not an
external release; its external dependency closure still observes the same floor.
Unknown release evidence never grants eligibility. Installation respects the
adopter's configured feed and its artifact eligibility rather than bypassing it
or treating availability on a different registry as proof. A stricter release
age remains stricter; convenience, fallback and dependency-update automation
never weaken the minimum.

### compatible-helper-runtime-reuse

Independently shippable payloads may supply shared helpers that installers reuse
over efficient, attributable process boundaries when compatibility and trust
permit. A lone consumer's installer supplies the required capability; later
eligible consumers can avoid reconstructing an equivalent helper runtime.
Sharing preserves installation-cell isolation, caller state and independent
service lifecycle, and supports compatible generations without mutating live
runtimes. It never assumes a pre-existing sibling, imports another service's
private venv or turns an optimization into a mandatory global coordinator.
Consolidated fronts retain independently owned endpoints, routing, drain and
rollback even when execution resources are shared.

Declared shared runtime components are not merely an optional reuse
optimization. They have their own installation/setup/version lifecycle, and a
consumer's selected capability may require them. Manager installs and stages
that dependency closure before consumer full setup and ensures providers needed
by setup are compatibly selected and ready. Consumers invoke version-neutral
binstubs and IPC; they never import the provider implementation or its private
environment. Promotion-vendored in-process libraries are a different edge.

### self-contained-runtime
Every runtime's installation owner establishes a complete, standalone installation
(runtime, invocation surface and any service), including all dependencies and
their durable lifetime. A required helper may be a private runtime or an
explicitly managed compatible helper reused over the process boundary described
above; each consuming installer secures its own reference and can provision a
compatible helper when none exists. A sibling's private venv is never borrowed
or imported. Required provider installation and continued operation are explicit
IPC dependencies rather than hidden prerequisites or implementation imports.
Updating or uninstalling one consumer cannot invalidate another's live dependency. Nothing depends on a
git checkout of this repo or an unowned ambient helper.

### immutable-versioned-runtime
A runtime install is **immutable**: once a version's venv is built it is never
edited in place. A new version is installed **beside** the old one (its own
directory), and the active version is selected **atomically** through a stable
redirect, never by mutating a shared venv or rewriting an executing global
launcher. Switching versions —
forward or a rollback — is a selection, not a rewrite; a running service keeps
serving its own immutable files until it is cut over or retired, and two live
versions are reconciled by best-effort handoff or cold takeover + shared routing/port state rather
than by racing to overwrite one install. This makes a concurrent-update
corruption (two installers mutating one venv → duplicate/broken daemons)
impossible by construction, and rollback a swap rather than a rebuild. The
immutable, versioned, junction-selected install is the service's **executable
logic**; its **durable state** (databases, indexes, queues, anything the service
must not lose) lives in a **separate location that a version swap never touches**,
so a version swap never destroys state. Rollback still re-selects a generation
only when it is compatible with that state (*state-aware-rollback*). Replacing a
running version is governed by *zero-downtime-cutover* below.

Development and released deployments share this immutable-generation contract.
Dev identifies the selected source, not a mutable environment. Every deployed
venv contains frozen, non-editable code and dependencies; native Git source,
the selected package versions and exact uv/dependency inputs remain observable
without adding a separate whole-source fingerprint framework. Existing release
integrity and admission remain authoritative. Identical healthy input can reuse its exact generation;
changed input builds beside it, never rewrites it or follows live checkout
edits. Installed code remains usable without its source checkout.

Explicit development ownership preserves the original restore target across
successive generations. Each iteration freezes its inputs, builds or reuses
the corresponding generation, and selects it through the ordinary replacement
lifecycle, including best-effort handoff and recoverable cold takeover.
A failed candidate preserves the working generation and restore target.
Clean merged Dev deployment uses the same lifecycle without impersonating an
interactive worktree claim or a promoted release.

A failed selected-dependency installation never publishes a completed runtime,
active selection or service cutover. Construction preserves the previous healthy runtime, completed slots and
concurrent owners. An owned incomplete candidate can be isolated and replaced
by fresh construction; inspection and authorized disposition govern cleanup.
An interrupted or unreclaimed candidate remains
nonselectable, with a visible failure rather than a success-shaped fallback.

### discoverable-local-endpoint
A client reaches a service by **resolving the service's current endpoint from
the service's own runtime state**, not by hardcoding a constant it must keep in
sync by hand. Installing, moving, or rebinding a service does not require editing
its clients.

### a-la-carte-installability
Any subset of connectors and independently installed components is supported.
Selecting a component includes its declared IPC dependency closure, not every
application in the suite.
Each component can establish its own complete runtime without a mandatory
Manager or central coordinator. Enabling a connector alone does not claim that
its backend is installed; an absent backend has an honest readiness outcome.
Adding or removing one component never breaks an unrelated one or requires
reconfiguring the survivors.

### platform-native-lifecycle
A service's declared availability is realized by the host's native lifecycle
facility through one coherent cross-platform contract. A user-session service
starts with that user; a managed user service adds restart and logout-survival
where declared; a system service adds pre-login or system-identity availability.
For standalone host installation this supervision belongs to the service's
independent installation owner, which keeps its authorized daemon alive with **no
installer/configurator control-plane in the loop**. An optional control-plane
may observe and true-up daemons across the set, but a daemon's standalone
existence and liveness never depend on it running. Windows, Linux, and macOS
are each first-class. On each, the integrated profile's per-user supervision
uses that platform's native facility. No platform gets a weaker lifecycle,
update, or rollback guarantee.

### least-privilege-lifecycle-tier
Every service uses the **lowest lifecycle tier that satisfies its availability
contract**. User-mode ensure/auto-run is the default because starting and
keeping the process healthy needs no elevation; scheduled activation is an
opt-in next step when login/startup triggers are required; an installed system
service is reserved for system-wide or pre-login availability; and a container
is used only when an external orchestrator explicitly owns lifecycle. The same
platform facility may realize different tiers when its privilege and
availability properties differ. Installation does not escalate merely because
a more privileged mechanism is available, and routine updates never introduce a
new privilege boundary. Container management is a consumer-selected deployment
of the same portable service contract, not a dependency of a component's
standalone host installation.

### self-provisioning-runtime
Runtime provisioning belongs to the independently invoked installation owner,
not to Copilot plugin loading. Plugins are connectors and knowledge: first-use
commands, session-start hooks and skills do not install, update, repair or stamp
backend runtimes, and do not reconcile them to the plugin payload's version.
They resolve a compatible installed command or report a bounded missing-backend
outcome with the supported independent installation path.

The suite installer obtains complete application projects and their associated
artifacts from its trusted source, independently of replaceable plugin content.
It secures toolchain/dependency inputs, prepares immutable generations and
publishes installed commands through one installation owner per scope.
Independently installable components remain self-contained and supervise their
own declared lifetime without requiring Manager to remain running.

Preparation and activation are separable. Background preparation happens under
an admitted maintenance owner, after foreground load; a subsequent launch can
select already-ready tools rather than rebuilding environments as a user starts
work. An optional notification can report a prepared update once, without
claiming activation or starting another updater. Current dependency, ownership
and maintenance admission govern every operation; enabling a plugin never
overrides an intentional outage or recreates a removed runtime.

### managed-runtime-deployment
Runtime deployment uses an independently managed installation flow while
retaining ordinary Copilot marketplace delivery of connector content.
The installation authority controls copying complete application inputs into immutable generations
and publishing their installed command redirects; it does not disable hooks,
extensions, session guidance, registration, or ordinary interaction with the
installed services. Indirect bootstrap and first-use paths honor the same
choice, so a newer plugin cannot silently replace a pinned runtime.

This is the ordinary runtime installation path, not a requirement to adopt a
mandatory central coordinator. Managed deployment preserves existing installation provenance and supervision
ownership, and does not by itself adopt the integrated coordination profile.
A missing or incompatible managed runtime yields an explicit readiness
outcome rather than falling back to another deployment owner.

**Narrow, operator-invoked exception (bootstrap-killswitch):** an explicit,
resettable, host-local switch lets an operator or agent pause this automatic
reconcile for the **default (non-namespaced) installation only**, for the
duration of a hand diagnosis of a venv/install path that a background reconcile
would otherwise race. It is deliberately narrow: scoped to one shared state
file outside every installation cell's own ownership boundary, so it never
reaches into or is reachable from a namespaced marketplace cell's own
independent reconcile (see the
[Marketplace Installation Cells](installation-cells/README.md) child vision);
fails open to
"reconcile proceeds normally" on a missing or corrupt switch; and carries no
automatic expiry, so turning it back off is the operator's own responsibility.
It changes *when* admitted automatic preparation is allowed to run, not the
installation source or the independent operation required to prepare a missing
runtime. Explicit manual rescue can enter its addressed owner's admission
without clearing the switch, stealing another transaction or overriding
authentication, integrity or destructive-action boundaries.

That narrow bootstrap switch is not the suite's
[shared maintenance banner](disposable-runtimes/README.md#shared-maintenance-banner).
The latter combines an explained operator hold with automatic-update admission
across its explicitly addressed local suite scope, including Manager. A
bootstrap-switch default or namespaced-installation exception cannot bypass an
an applicable automatic hold for an explicitly automatic update; it is not a
switch veto of manual installation or ordinary launch. Native ownership and
unsettled-effect fences remain independent, and unrelated marketplace ownership
stays independent.

### delegated-heavy-companion-runtime
An explicitly configured **optional companion capability** has an independent
installation owner or an explicitly selected trusted deployment supervisor.
Its connector contributes an attributed capability contract; it does not contribute
an arbitrary installer command, package-manager flags, credentials, or physical
runtime placement. The selected deployment owner builds, validates, atomically publishes,
selects, rolls back, and retires immutable companion runtime generations.

This capability never becomes an ambient dependency of the plugin. Without
explicit capability configuration and its selected deployment owner, the contribution
is inert and the capability is honestly unavailable; an agent-facing command
cannot install it as a fallback. The plugin's remaining lightweight surfaces
continue to work independently where meaningful. A normal application or
service follows the same independent installation contract; delegation is an
explicit capability boundary, not a plugin-driven installation fallback.
On a host that adopts the integrated coordination profile, an optional heavy
environment is instead a selectable closure of the coordinated release. That
host's installer assembles it through the shared admission path like any
other closure, so the release lock stays the only source of which versions
run.

### graceful-composition
When multiple services are present they discover and use one another's optional
capabilities without a mandatory central broker and without user-authored wiring.
Cooperation is opportunistic, not obligatory. Terminal multiplexing belongs to
the independently distributed [Copilot Driver](../plugins/agent-remote-driver/README.md),
not the optional Worktree Manager control-plane. Worktrees, Bridge and Manager
consume that selected execution capability rather than carrying independent
mux implementations. A missing Manager does not remove Driver mux support.
When the selected provider lacks a requested presentation, consumers report that
limit or use an explicitly supported alternative; they do not silently change
the requested mode or create a competing execution path.

### self-auditing-drop-in-composition
Cross-plugin discovery prefers **cached, on-demand reading of active plugin
roots** (static declarations shipped inside enabled plugins) over per-session
`sessionStart` registration hooks, while keeping consumer-owned `*.d`
directories available for operator-authored or standalone manifests. Both
sources follow the same fault-isolated reconciliation contract: a malformed
manifest, missing target, disabled or uninstalled contributor, ambiguous
identity, or unavailable command makes only that contribution inert; every
valid peer still loads. Routine sweeps reuse fingerprint- and
modification-time-invalidated snapshots rather than re-walking directories or
spawning probes on every poll, and back off persistently failing entries rather
than spinning CPU or flooding logs. The consumer emits a bounded, actionable
warning that identifies the entry, target, and reason, while long-running
services deduplicate or rate-limit repeats so one stale file—or a directory
full of stale files—cannot flood logs. A scan that cannot authoritatively
enumerate the registry is **indeterminate**, never misreported as an empty
registry that withdraws healthy last-known contributions. Removing or
deactivating a contribution is a desired-set change, not a restart requirement:
live state sourced from an entry is withdrawn when the entry ceases to be valid.

### consolidated-session-hooks-and-batched-discovery
Session-lifecycle hooks and background service polling scale with the suite's
active responsibilities, not with the number of installed plugins or
repositories. Session-start materialization consolidates across marketplace
plugins into one bounded host pass rather than launching independent per-plugin
shell and interpreter trees. Static command catalogs and policy prose are
projected declaratively; genuine per-session dynamic facts execute concurrently
inside one bounded budget with input-keyed caching for stable repo- and
machine-scoped outputs. Routine cross-service lookups batch into one cached or
published map read rather than spawning one subprocess per repository,
worktree, or provider, and hot or polling paths prefer warm local IPC or direct
invocation over multi-hop shell wrapper chains. Persistent lookup, Git, or
classification failures enter bounded backoff instead of repeating on every
cycle.

Each consumer also owns a **doctor** surface that audits its contribution
registry without activating entries. Doctor distinguishes malformed, missing,
unauthorized, ambiguous, duplicate, and legacy/unattributed entries; reports the
exact file and target; and recommends the narrow cleanup or re-registration
command. Routine sweeps never delete user state. Doctor is report-only by
default, and may auto-fix only an entry whose managed ownership is proven by a
consumer-issued registration receipt and whose file identity is revalidated
immediately before unlinking.

### version-skew-tolerant-contracts
Because every plugin updates on its **own schedule**, the parties to a live
interaction may be at **different versions** at the same moment — a client newer
than the service it calls, a service newer than a peer it discovers, a running
daemon lagging its own installed payload. The model treats this **version skew as
a normal steady state, not a fault**: every live communication contract between
services — and between a service and its own clients — is **explicitly versioned
and backwards-compatible within a declared tolerance**, so composition keeps
working across a support window of versions without a lockstep upgrade. This is
the runtime-communication counterpart to the install contract's **config-schema
migration**: just as a newer runtime reads and migrates older on-disk config
rather than demanding a matching writer, a newer endpoint understands older
callers — and an older endpoint tolerates a newer caller's additive requests —
rather than demanding a matched peer. Convergence (reconcile, drain-and-cutover)
merely *reduces* skew when convenient; it is never a **precondition for
correctness**. The suite is correct **while** skewed.

Durable conversations and ownership records likewise outlive the executable
that created them. Compatible newer code can adopt their versioned contracts
without requiring that original build indefinitely or rewriting their history.
Exact-build pins serve invocation-time startup of a contract-compatible daemon,
not durable compatibility. Any necessary build-specific contract data is
ephemeral or has an adapter for newer code; neither choice loses unresolved
effects or weakens resource ownership.

### uniform-deploy-contract
Independently installed services share one deploy/update/version footprint (the
install contract), so a user — or an automated fleet — reasons about, audits, and
upgrades every service the same way. That uniformity is guaranteed **by
construction, not by convention**: canonical installation and assembly owners
realize the shared mechanics, with component-specific needs declared through
their supported configuration. Connector payloads do not carry another installer
or service implementation. Fixes to shared mechanics reach independent
components through their release and installation owners, without requiring
each plugin to reproduce or redistribute them.

### install-adopt-boundary
Two lifecycle scopes, never crossed. **Install/update deployment** touches only
**machine-local** content — it deploys and updates a plugin's own runtime and
local config, and may migrate that config's *schema*, but it never changes the
user's chosen *behaviors* and never alters a **repo** (its committed config or its
git hooks). Repository mutation happens only through an explicit,
ownership-aware repo-integration command and the repository's normal
contribution flow; it is never an incidental install/update side effect.
**Register/adopt** commands declare integration intent, but their write scope is
part of each command's contract: a repo-bootstrap command may write repo and
machine-local wiring, while a projection command may only read published repo
state and update user-level configuration. The verb name alone never grants
repo-write authority.

Local source installation remains supported without turning its checkout into
the installer's workspace. Generated build work and cleanup take place in an
installer-owned stage outside that checkout; untracked generated artifacts do
not become permission to mutate the source repository.

A higher-level updater may intentionally orchestrate declared repository
synchronization or explicit integration alongside deployment. Those operations
remain separately attributable and governed by their repository authority and
contribution contract. Their presence never expands the installer phase's write
scope or makes ambient repository discovery an integration request.

### selective-activation-within-one-release
Adopting a coordinated release never means installing or starting all of it.
A host's selected roles and optional capabilities decide which closures it
installs. A thin client stays thin, and a heavy optional environment exists
only where it was selected. Installed, available, configured, and
authorized-to-run can each be observed separately, and each changes only
through its own explicit decision. A disabled or unselected choice is desired
state. Update, repair, rollback, and migration to a newer release all keep
it, and never re-enable a capability, role, or resident service as a side
effect. Holding one service at a last-known-good generation is a recorded,
attributable exception inside the selected release, within that release's
compatibility rules. It is not a second release.

### release-channels
Adopters follow a named release channel, such as a soaked, stable channel,
that is decoupled from how often contributions are promoted. The release
authority applies the channel. Each update run resolves one named release
when it starts and converges to that release. A newer release published
during the run is picked up by a later run, never partway through this one.

Runtime source selection is independent of Copilot plugin-content delivery.
An adopter can follow current main, retain an explicitly qualified stable or
exact older release, or opt in to a clean, merged development snapshot before
promotion. The selected source has an immutable, attributable identity;
working edits and development worktrees are never deployment inputs.
Development-source validation does not assert release qualification.

### adoptive-migration-to-integrated-profile
Moving an existing installation onto the integrated profile adopts its
durable state, configuration, and registrations one service at a time. It
never reinstalls over them or resets them. A setup that already works keeps
working at every step. Old registrations are retired only after their
replacement is verified as serving. There is an explicit, reversible way
back. Ambiguous ownership is preserved and surfaced, as in installation
cells' *provenance-safe-transition*.

### installer-owned-lifecycle-plugin-owned-knowledge
Acquiring, assembling, activating, and recovering a runtime is installer
work. For a standalone addon that is the addon's own installer. For a host
that adopts the integrated profile it is that product's installer. The
independently invoked setup/update entry points reach that one installer.
First-use connector calls, session stamps and readiness checks only discover
or describe installed capability; they do not trigger runtime construction.
A Copilot
plugin supplies knowledge (skills and guidance), connection surfaces (hooks,
extension entry points, typed invocation), and bounded, attributable
declarations of what it needs from a runtime. Plugin content never assembles
runtime code itself and never becomes the supervisor of a resident process.
Installed services, CLIs, and daemons work on a native host and in an OCI
container with no Copilot installation, marketplace, or plugin registry
present. They are configured through installation-owned configuration and
state, not through plugin directories.

### thin-plugin-runtime-adapters
Hooks and extensions remain small across independent plugin and runtime
updates. They preferentially redirect promptly to durable, installation-owned
command surfaces rather than carrying a version-locked service implementation.
Self-contained plugin behavior may execute entirely within its payload;
behavior that communicates directly with a service uses a drift-compatible
contract. Both newer-plugin/older-runtime and older-plugin/newer-runtime
combinations are normal supported states within declared capability bounds.
Adapter compatibility never grants permission to redeploy a managed runtime.

### compatibility-enforced-at-the-consumer
A plugin declares the runtime capabilities and compatible range it needs. The
declaration is enforced where the plugin's command actually runs, not only at
publication or in a session hook. That includes hosts without hook support,
hook-less background and scheduled paths, and delegated venues whose runtime
is older or newer than the coordinator's plugin. If the reachable runtime
cannot support a command, the consumer returns one precise update or
readiness outcome naming what is required before it issues that command.
Features the runtime does support keep working. Capability is resolved
against the target venue's own runtime and its effective plugin selection.
One host's installation evidence never certifies another venue, and staging
plugin knowledge into a venue does not provision its runtime. Status and
session hooks observe and report compatibility. They never run a synchronous
installation or repair.

### entity-relationship-diagnosability
Every entity the suite tracks (worktree, session, task, machine, repo,
project, bridge, container, codespace — nine durable, plus the transient
**agent** identity actively driving a session) is owned by exactly one plugin
tier, and every cross-entity traversal an operator or agent actually needs
(a session's worktree, a worktree's full session/handoff history, a task's
current bridge/liveness state, a session's rendered conversation + usage stats,
and each direction's reverse lookup) resolves through a **documented,
composable CLI command** — never by an ad-hoc script reading a sibling
plugin's private on-disk database directly. A newly introduced entity or claim
namespace ships with its position in the relationship model and either points
to the existing command(s) answering each traversal question or adds the
missing one, so the model never bit-rots into tribal knowledge scattered across
session transcripts.

## Behaviors

### management-commands-have-one-transaction-owner

An agent can invoke a normal management command without knowing how to
coordinate writers. The backing service owns the operation, its durable
outcome and the consistency of its readable views. Unrelated work makes
progress independently. Losing a client or restarting a service must not
leave a dead operation marked active indefinitely or repeat an uncertain
external effect. Pure local tools and transparent external commands need no
daemon of their own; neither is an alternate writer of managed state.

### proportionate-cooperation-safeguards
The marketplace should stay lean: reliable, responsive, working inter-process
cooperation is the outcome, not an expanding chain of proofs or defensive
re-checks. Operating-system permissions, identity/access controls, closed or
private endpoints, and trusted sources and destinations should form the primary
security boundary; local reachability alone should not grant authority. Within
that boundary, already-authorized peers should communicate with economical
ownership, compatibility and freshness checks. Additional hardening should
address a concrete threat or failure and justify its operational cost, rather
than assume equally privileged local agents are hostile. Integrity hashes and
receipts should serve a named correctness or security need, not become
redundant attestation chains that obstruct legitimate communication.

Safeguards must preserve reliability and host responsiveness rather than
impeding the application in the name of safety:

- **Shared-data locks guard short state transitions, never slow work.**
  Shared-state, record, and database locks are never held across subprocesses,
  Git commands, network I/O, or directory walks; background reconciliation
  snapshots under a short lock, computes lock-free, and commits atomically so
  hot-path hooks and interactive readers are never starved into busy-lock
  failures or timeouts. Dedicated singleton, cutover, and installation
  ownership leases remain separate lifecycle-serialization primitives that do
  not block hot-path state reads.
- **Reuse valid evidence; back off persistent failures.** Discovery, runtime
  slot resolution, and status checks cache valid snapshots behind cheap
  modification-time, generation, or TTL invalidation rather than defensively
  re-reading or re-spawning on every call, and back off failing targets instead
  of spinning CPU or flooding logs.
- **Respect host latency and shutdown budgets.** Per-tool hooks and session
  teardown stay narrow, warm, and well inside the host's synchronous and
  shutdown ceilings; an expensive guard that triggers timeouts or aborts breaks
  the reliability it was meant to protect.

Authorization, consent, privacy, safe destructive operations, wrong-owner and
stale-process protection, corruption/race prevention, and release/review/CI
gates should remain intact.

### user-owned-coordination-boundary
Bridge and Dispatch cooperate within the user's own execution and access
boundary, not a multi-tenant identity service. Equally privileged participants
inside that established boundary should not require per-agent tokens or
cryptographic attestation chains to perform authorized coordination. Local
reachability alone does not establish that boundary. Cross-container access
should authenticate at the container network bridge's proxy wrapper, with
the underlying service inaccessible through an unauthenticated bypass.
Other host and trust-boundary crossings retain their secured transport.
Ownership, incarnation and revision checks should prevent wrong-target effects
and stale replay. Hashing and durable receipts should primarily protect data
integrity, recovery and reconciliation after interruption, not duplicate the
boundary's access controls. Disconnects and timeouts must not silently lose
accepted work or manufacture permission to repeat an uncertain effect.

### collision-free-endpoints
Two plugin services — and the *same* service running on both sides of a shared
network boundary (e.g. Windows and its WSL guest) — cannot independently claim
one active endpoint. Deconfliction is **structural**, achieved by construction,
never by a human maintaining a registry of fixed ports or applying per-platform offsets. A
new service can be added, or an existing one relocated, without anyone arbitrating
addresses.

When boundary forwarding is constrained by existing scoped permissions,
contention is resolved only among authorized choices with exclusive current
ownership. Unavailable authorized capacity remains unavailable; it never
justifies broader access, stale discovery or reclaiming another actor's endpoint.

### endpoint-discovered-not-assumed
A client always learns *where* a service currently is from the service itself,
so a service that binds a different address than last time is still reached with
no client change. There is no ambient, assumed constant that a mismatch can
silently break.

### standalone-reachability
A service is reachable using **only** what its own installer put on the machine.
Reaching it never depends on an external proxy, tunnel, mesh, registry, **or the
optional installer/configurator control-plane** being installed, configured, or
running.

### degrade-gracefully
Absent an optional peer or coordinator, a service still performs its own local
function; optional cross-service features simply stay dark until the peer is
present. A missing sibling degrades a feature, never the whole service.

### stale-drop-ins-are-inert-and-legible
A stale cross-plugin drop-in or inactive plugin manifest never breaks its
consumer and never silently stays active. Discovery validates entries one at a
time, continues past every bad entry, and reconciles the live desired set from
current fingerprint-verified evidence rather than additively retaining what was
valid once—reusing a cached snapshot while watched inputs are unchanged instead
of re-scanning from scratch on every tick. A failed/partial registry
enumeration is not a valid desired-set snapshot: the consumer retains its
last-known set, warns, and retries with bounded backoff rather than turning
uncertainty into mass removal or tight retry spin. Invalid contributions are
visible through warnings and doctor findings with stable reason codes, so cruft
can be removed deliberately instead of accumulating invisibly. Operational
resilience and hygiene are complementary: the sweep stays available and light;
doctor makes the degraded edge legible and removable.

### interoperate-across-version-skew
Two composed services at different versions still interoperate within their
contract's declared tolerance: a newer caller reaches an older endpoint, and a
newer endpoint serves an older caller, each **degrading a version-gated feature
gracefully** — negotiating shared capability instead of assuming a matched build
— rather than erroring. This extends *degrade-gracefully* from an **absent** peer
to a **present-but-skewed** one. Within a supported compatibility range, contracts evolve by **tolerant, additive
change**: unknown fields are ignored, existing fields keep their meaning, and a
breaking change carries a **deprecation window** across which both the old and the
new form are honored — so an endpoint, its discovery handshake, and its wire
protocol each advertise a version and a supported range, never a single required
match. A version mismatch that falls **outside** the tolerance
*fail-loud-on-endpoint-error*'s the real version gap, never silently misbehaves.

Compatibility negotiation is not a veto on an authorized service replacement.
A selected development generation may deliberately break every predecessor
handoff or wire contract and take over cold. It does not pretend incompatible
RPCs succeeded or require the outgoing version to understand the newcomer.
Durable-state recovery remains the incoming service's separate responsibility.

### local-first-exposure
A service is machine-local by default — reachable by processes on the same host
and no wider. Exposing a service beyond the local machine is an explicit,
opt-in act, never the default posture.

### minimal-network-exposure
A service prefers a transport that opens **no network port at all** — an
OS-native local endpoint (a Unix domain socket or a named pipe, in a namespace
the service owns) — over binding a loopback TCP port, *even one bound only to
`127.0.0.1`*. A network port is a last resort, not a default: when one is
genuinely required, it is an **OS-assigned ephemeral** port advertised through
discovery, never a fixed or well-known one. A policy-constrained boundary
transport that cannot support narrowly authorized OS assignment may instead
select a temporary, exclusively owned endpoint within its existing explicit
permissions. Verified readiness and discovered current ownership remain
mandatory; selection never widens a grant or assumes custody of an occupied
endpoint. Crossing a host or trust boundary —
including the shared-loopback boundary between a host and its WSL guest — is done
by an explicit, opt-in **tunnel layered over an already-trusted transport**, so
the only surface a service ever exposes beyond its own namespace is the one the
operator deliberately chose. The steady-state ideal is that starting a service
adds **zero new listening ports** to the machine.

### fail-loud-on-endpoint-error
When a service cannot claim or reach its endpoint, it surfaces the **real,
literal cause** (what actually blocked the address) rather than masking it or
silently degrading — so the failure is diagnosable instead of mysterious.

### install-leaves-repos-unaltered
The installer deployment phase never changes a repo: no commit, no edit to the repo's
committed config, no git-hook injection. At most it migrates machine-local config
schema and *warns* about a stale or deprecated repo convention it observes. Any
repo-altering effect is explicit, ownership-aware, and travels through the
repository's normal contribution flow; it is never a side effect of deployment.

### zero-downtime-cutover
Service replacement is **kill by default; hand off only when reliable**.
Without reliable handoff, force-stop the outgoing central service and its owned
daemons before starting its replacement. A reliable compatible path gets one
bounded handoff attempt, then forced cutoff if the outgoing tree does not
settle. Zero downtime is an optional result of that reliable path, never a
replacement prerequisite. Recovery uses reasonably durable state.
A transient outage, cut-off stream or
interrupted in-memory unit is an expected failure mode, not by itself a reason
to refuse the selected generation.

Ordinary updates and repair/force-install start the incoming generation without
requiring a prior-version existence check or matched handoff. Process overlap
is limited to the bounded reliable attempt; it never permits duplicate exclusive
work ownership. Old state locks, handoff/schema failures and drain delays cannot
block incoming startup. Conflicting admission closes/transfers or is excluded
before incoming mutable serving work. New installation completion follows all
requested incoming readiness and applicable current selections, not independent
artifact/registration cleanup. Forced cutoff rechecks native
identity, central role, installation and then-current selection at each mutation,
never targeting future/reselected generations, session hosts/keepers,
session-owned Bridge/agent processes, foreground clients or connectivity.
No periodic resident reaper or old retirement proof gates installation success.
Incoming routing/admission still prevents duplicate exclusive work.
Unsupported graceful cutover does not demand another repair flag or veto the
update. Unknown cleanup evidence and failed old recovery remain explicit,
not new installation vetoes or false readiness claims.
The replacement authority releases only the outgoing owner's endpoint
reservations. Failed predecessor cleanup remains explicit; it does not
restore the old selection or displace a healthy incoming owner. Rollback is for
failure of the incoming generation itself to start, not failure to recover its
predecessor. Explicit stop/uninstall retain their separate scopes.

Supersession is identity inequality: an owner is displaced because its full
generation identity is no longer current, not because another package version,
source hash or generation sorts after it. Selecting a different completed
generation starts that incoming owner through the same lifecycle in either
direction, including rollback. The same kill-by-default rule applies in both
directions; a reliable handoff cannot grow into repeated drain/recovery attempts.
Bounded cold takeover establishes old-owner exclusion before exclusive recovery.
An ambiguous marker read alone is not replacement
authority. State compatibility still gates rollback; breaking an in-memory
handoff contract is not the same as being unable to recover durable state.
Release-channel ordering may choose a desired release; it never determines
which already-running owner is superseded.

The whole lifecycle transition has **one mutation authority**, including
interrupted-transition recovery and retirement of abandoned candidates.
Concurrent installers, maintenance callers, and recovery paths coordinate
through that same authority rather than repairing one another's live work.
An unfinished transition is not automatically abandoned: recovery establishes
that its owner is gone or has yielded before changing the serving generation,
releasing its drain, or retiring its candidate.
Repair follows the same kill-by-default lifecycle and bounded reliable handoff
as ordinary installation. Stale lifecycle markers cannot veto the new
installation. Successful convergence leaves only the selected generation
serving and old activation paths inert; unrelated services and application data
remain untouched. The
[installer's authoritative replacement contract](../installer/README.md#authoritative-runtime-replacement)
owns mode selection, completion and installer coordination; recovery of the old
transition is best effort, not a prerequisite for explicit new installation.

### crash-tolerant-service-recovery
Consumers tolerate momentary unavailability, dropped replies and truncated
streams as network failures: re-resolve the current endpoint, reconnect and
resume or retry through the service's contract. A missing reply is not proof
that a side effect did not happen. Retriable flows use durable operation
identity, deduplication or outcome reconciliation; genuinely unrecoverable
in-memory work is reported as interrupted, not silently declared successful.

Daemons and their sub-daemons tolerate abrupt shutdown like a power outage.
Reasonably durable state, checkpoints and recoverable ownership let a cold
successor roughly continue without orphaned execution or uncontrolled duplicate
effects. Recovery does not depend on a final flush, shutdown notification or
successful state-transfer RPC. Cleanup and graceful checkpointing are useful
best efforts, not shutdown vetoes. This is crash consistency and retriable
progress, not a promise of perfect preservation or universal exactly-once
execution. Durable-state incompatibility needs explicit safe migration or a
visible recovery outcome, never silent corruption or an implicit data wipe.

### one-authority-per-lifecycle-decision
Every lifecycle decision has exactly one owner. Composing the suite never
creates a second owner for the same decision.

- **Release selection and rollout outcomes.** Which release, role closures,
  and optional capabilities a host should run, and whether each target
  accepted, deferred, failed, or completed it. For hosts that adopt the
  integrated profile this belongs to the product's release authority (see
  [machine-fleet](../machine-fleet/README.md#unified-coordination-product)).
  For a standalone install it is the adopter's explicit choice. No installer,
  supervisor, plugin, or status surface picks a release on its own.
- **Acquisition, assembly, activation, and recovery.** These belong to the
  host's installer. It realizes the selected release through the shared
  admission path ([Runtime Assembly & Artifact Admission](runtime-assembly/README.md))
  and reports an attributable outcome to the release authority.
- **Keeping authorized resident services running.** Start, restart,
  drain-for-cutover, and stop belong to one lifecycle supervisor per service
  on the host. On a host that adopts the integrated profile, that is a single
  per-user supervisor for all of the product's resident services. A
  standalone addon uses the platform-native supervision its own installer
  registered. Either way, supervision uses the service's lifecycle tier, runs
  only what the installer activated and configuration authorizes, and never
  installs or selects code.
- **Registered work.** Schedules, loops, and task workers belong to the
  agent-dispatch supervisor, which is itself a supervised resident service.
  Any companion runtime it materializes goes through the same release lock
  and admission path.

Front ends such as the Worktree Manager, a canvas, an in-session update cue,
or a scheduled maintenance job are clients of these owners. They may request
an update or show status. They never hold their own record of which release a
host runs.

### serving-state-reconciled-not-assumed
"Installed" and "serving" are different facts. Every install, including one
that changes nothing because the build already matches, reconciles what each
authorized resident service is actually serving. It repairs a service that is
missing, serving a generation different from the selected one, or unhealthy.
A matching build is never treated as proof of convergence. Convergence is reported only from
attributable evidence of what is serving.

### state-aware-rollback
Rollback re-selects a prior runtime generation only when that generation is
compatible with the service's current durable state and in-flight work. If a
newer generation migrated or extended durable state, rollback either takes a
compatible path the owning service defines or stops with an explicit outcome.
It never runs an older generation against state it cannot safely read.
Restoring durable state by hand stays an explicit, attributable operator
action.

### update-cost-proportional-to-change
How much an update costs depends on what changed, not on how big the suite
is. Converging an already-current host is close to free: a cheap check of the
release identity, with no rebuilds, re-resolution, or source round-trips. A
change rebuilds and restarts only what it affects.

### one-run-converges
One update run applies everything it fetches. An updater that replaces its
own logic carries on under the new logic within the same run. A second run is
never needed to apply what the first one fetched.

### failure-contained-and-named
A failing source, credential, artifact, or service blocks only what depends on
it. The rest of the update proceeds. The previous healthy generation of
anything not updated keeps serving. The run's outcome names exactly what was
deferred or refused, and why.

### register-once-cutover-on-update
A lifecycle supervisor is bound **once** to a stable launcher and remains
unchanged across ordinary version updates. The launcher resolves the selected
immutable runtime generation dynamically; an update installs the new generation
beside the old one and uses *zero-downtime-cutover*'s preferred graceful path or
bounded cold takeover to replace the predecessor. A routine version bump therefore requires neither
re-registration nor renewed elevation, and changing runtime configuration does
not rewrite the supervisor definition.

### cutover-coherent-service-tracking
A host's native service manager's own view of "is this service running" stays
**coherent** across a *zero-downtime-cutover*, not just the service's external
behavior. When a cutover retires the process the service manager directly
tracks in favor of a new one, the service manager's restart/failure accounting
reflects that handoff as **intentional**, never as a crash to retry — so a
cutover can never leave the service manager fighting a restart loop against an
already-live, untracked survivor it cannot see. This holds equally for a
restart-in-place supervisor (the new process *is* the tracked one, so an exit
code the service manager's restart policy whitelists is sufficient on its
own) and a spawn-new-retire-old cutover (two processes genuinely overlap, so
the tracked identity itself must be **transferred or retained** — a bare
whitelisted exit code only suppresses the restart-as-failure signal while
leaving the unit inactive and the real successor outside its tracking,
reproducing the same incoherence under a different name; a native identity
handoff, or a thin version-agnostic intermediary the service manager tracks
permanently and which itself mediates the handoff, are the mechanisms that
actually close this case) — *which* mechanism is spec-level, not fixed here.

If cold takeover leaves no live successor yet, the same supervisor recovers the
selected generation. Forced predecessor exit does not authorize resurrecting
the displaced version, racing the newcomer or claiming readiness during the
outage.

### payload-remains-replaceable
The marketplace payload remains replaceable while services and launchers are
running. No long-lived **service, daemon, installer, or service launcher** may
retain the payload directory as its working directory or depend on mutable files
there for steady-state service execution. Runtime processes operate from their
installed generation and durable state locations, so refreshing or replacing
the payload cannot be blocked by a process the previous payload launched.
Delivering a new plugin knowledge payload (skills, hooks, extensions) follows
the same rule for sessions. It is published beside, never over, a payload that
a running session or process may hold. A live session keeps the payload it
loaded until it ends or deliberately reloads. Sessions started afterward see
the new payload.

### single-instance-lease
At most **one live daemon owns a given service within one marketplace
installation cell on a host at a time**, and that ownership is **explicit and
reclaimable**. A service acquires a cell-scoped host-local lease before it
becomes the active endpoint; a process that cannot acquire it **stands down**
rather than racing an incumbent. Ownership is **liveness-reconciled, not
timer-guessed**: a lease held by a dead process is reclaimable, and a still-live
owner is never displaced by accident. This makes "one active per service per
installation cell per host" a property the system can **assert and repair** —
so a cutover reconciles the **full set** against the lease, retiring every
predecessor it replaces *and* every stray that a plain restart would otherwise
strand, and no drained-but-live daemon lingers holding a port or memory. The
mechanism (a lock file, a named mutex, an OS-native single-instance guard) is
spec-level; the guarantee is not.

### work-coalescing-singleton
Where many callers would otherwise each spawn a short-lived worker for the **same
cheap, idempotent work**, the suite **may** fold that work onto a single warm,
**refcounted** daemon instead. Identical requests arriving close together
**coalesce** into one execution rather than fanning out into N redundant
processes; **distinct side-effecting** work is **queued with bounded concurrency
and backpressure**, never unbounded-forked. The daemon lives **only while at
least one consumer needs it** and **idle-exits** when the last releases — it is
**warmth, not truth**: an accelerator over a durable store whose loss costs only
warmth. This tier is **always optional**: a lone caller, or any caller that
cannot reach the daemon, does the work **inline and correct with no daemon at
all**. It generalizes two capabilities the model already sanctions — an optional
resident tracker and the optional multiplexer of *graceful-composition* — into
one shape: **consolidate the warm runtime and shared upstream, never the callers'
isolated state, and only across callers that share the same identity and
credentials.** Guarded by the *single-instance-lease*, cut over by
*zero-downtime-cutover*, discovered by rendezvous.

### process-count-scales-with-services-not-sessions
The number of long-lived processes a host is running scales with the number of
**distinct services** installed and active on it, and **never** with the number
of active Copilot sessions, worktrees, hooks, or extension invocations. A host
running five, or fifty, concurrent agent sessions has the **same** count of
long-lived service daemons as a host running one — each service's
*single-instance-lease* still bounds it to one live daemon per installation
cell regardless of how many sessions ask it for work. A hook or extension
callback that fires once per session, once per tool call, or once per worktree
is exactly the caller shape the *work-coalescing-singleton* and
*single-instance-lease* exist to absorb, never a trigger for a new daemon (or
a new console/subprocess tree under one) per invocation.

### hooks-and-callbacks-are-transient
A **transient hook / extension callback** is not itself a long-lived process
and never becomes one. Its entire job is: resolve its own session/worktree
identity, locate the live daemon for the service it needs (through
discovery/rendezvous — never by **spawning one to make sure** and waiting on
it), post its packet, optionally read back follow-up guidance, and **exit**. Any actual
long-running work it wants performed is *registered* with an already-running
daemon (see *work-coalescing-singleton*) rather than carried out inline by a
process the hook keeps alive or supervises. When no daemon is reachable, the
hook degrades to inline/no-op behavior consistent with *degrade-gracefully* —
it does not block waiting for one to appear, and it does not promote itself
into the missing daemon. The one start a hook may make is fire-and-forget:
it may ask the installed binstub to start a stopped daemon fully detached and
return at once, without waiting for, reading from or supervising it, and
without using it in that invocation. The daemon's *single-instance-lease*
absorbs duplicate starts. `docs/patterns/hook-architecture.md` owns the exact
rules.

This transience is not special to Copilot-invoked hooks — it is the general
shape every **repeated, on-demand caller** of a *work-coalescing singleton*
follows, hook or not. An ordinary CLI invocation that repeatedly recomputes the
same expensive, shareable answer (a status reduction, a classification pass) is
the identical caller shape: it should reach the singleton as a thin,
ref-counted subscriber — boot one on demand if none is reachable, wait for it
to publish its address, read the answer, exit — rather than compute its own
competing copy inline every time. Direct in-process computation remains the
correct, always-available degrade path when no daemon is reachable or reachable
in time; it is the *steady-state* default this behavior argues against, not the
fallback.

### identity-resolves-by-name-not-path
The **only** place a repository's (or other named, registered identity's)
*current* filesystem path is ever recorded is the one canonical registry its
owning plugin maintains for that purpose (e.g. `repos.yaml`/`projects.yaml`).
Every other component that needs to act on a named repo or agent — a
supervised-work pointer, a registered task's repo binding, a scheduled-task
action, a drop-in declaration, a cross-plugin reference of any kind — stores
and passes the **name** (or, pre-registration, a remote URL), and resolves
today's path through that registry's own lookup **at the moment it is
needed**, never by copying the path into its own persistent state. A path is a
**derived, disposable fact**; a name is the durable identity. This closes the
exact failure class #2417 found: a component that derives a stable-looking
identity (an "owner", a pointer name) from a raw filesystem path silently
adopts whatever ephemeral thing happens to be at that path — a worktree
checkout's own per-session directory name — as if it were the repo's name,
producing a fresh, non-reconciling identity every time a new ephemeral
checkout hits that code path.

### refuse-not-silently-misidentify
When a component cannot verify a path against a name it recognizes as that
identity's registered anchor — or the path structurally matches an ephemeral
worktree-checkout convention rather than a stable anchor — it refuses loudly
with an actionable message, rather than silently deriving and persisting an
identity from the raw path. Silence here is the failure mode: a bad identity
recorded once keeps reproducing bad behavior (spawned work, mismatched
registrations) every time it is read back, often long after the original
mistake and its causing process are gone.

### registered-tasks-target-by-name
A registered or supervised task's stored declaration references at most an
**agent name** or a **repo name** — never an absolute or worktree-scoped
filesystem path. Resolving a name to its current live location is the
*runtime's* job, done fresh each time the registration is acted on, never
baked in as a snapshot at registration time. This is what keeps a
registration meaningful across the registered repo's own moves, worktree
churn, and reinstalls — the registration's identity never goes stale because
it never held a path to begin with.

### traversal-questions-stay-answerable
The known cross-entity traversal questions (see
`entity-relationship-diagnosability`) each resolve through at least one current
CLI command, or the gap is a **named, tracked** issue — never a silent absence
an agent rediscovers by trial and error each session. Adding a new entity kind
or claim namespace without updating the traversal-question table is treated as
an incomplete change, the same way an undocumented behavior change is.

## Non-Goals / Boundaries

- **No plugin-owned backend distribution or self-provisioning.** A connector
  does not carry service payloads or become their installer, updater or
  supervisor. Bounded self-contained extension behavior is not a second backend
  implementation hidden inside the plugin.
- **No shared-infrastructure dependency.** The suite does **not** assume — and a
  plugin service **must not** require — an external reverse proxy, tunnel broker,
  service mesh, load balancer, or centralized service registry in order to be
  installed or reached. A downstream deployment *may* layer centralized routing
  **on top** (for example, a facility fronting these services with a tunnel and a
  reverse proxy for remote access or unified naming), but that is always a
  **consumer's** additive choice, never a prerequisite baked into the plugin.
- **Not a multi-host clustering / orchestration system.** This model governs
  **per-host, machine-local** services. Cross-host reach between agents is a
  separate transport concern owned by the selected provider/driver: agent-ssh
  for static/SSH reach, or an explicitly adopted
  [machine-fleet](../machine-fleet/README.md) connector route. It is not this
  per-host vision's authority.
- **No mandatory central coordinator.** The suite does not require one always-on
  arbiter process that other plugins depend on; composition is peer-wise and
  optional. The integrated profile's release authority and per-user supervisor
  apply only to hosts that explicitly adopt that profile. A standalone addon
  never requires them.
- **No second release or lifecycle truth.** No front end, plugin, hook, or
  convenience updater may keep its own record of which release a host runs or
  its own rollout outcome alongside the owners named in
  *one-authority-per-lifecycle-decision*.
- **Not an endpoint-mechanism specification.** This vision fixes the *guarantees*
  of a local endpoint (discoverable, collision-free, local-first, standalone) but
  deliberately does **not** pin the mechanism — a Unix domain socket, a named
  pipe, a rendezvous port file, or loopback TCP are all acceptable realizations.
  Binding detail of that kind belongs to reality docs or a future
  `specifications` layer, not here.

## See Also

- Parent vision: [visions index](../README.md)
- Child visions:
  [Vault](../vault/README.md) ·
  [Marketplace Installation Cells](installation-cells/README.md) ·
  [Runtime Assembly & Artifact Admission](runtime-assembly/README.md) ·
  [Disposable Supporting Runtimes](disposable-runtimes/README.md) ·
  per-plugin service visions live under `visions/plugins/<name>/`
- Reality docs: [`docs/architecture.md`](../../docs/architecture.md) (install
  topology, the ports table, communication paths) ·
  [`docs/install-contract.md`](../../docs/install-contract.md) · per-plugin
  `docs/architecture.md`

## Provenance

- **2026-10-12** — Made the coordinated release explicit within the integrated
  profile: one locked release with selective, state-preserving activation; one
  owner per lifecycle decision; installer-owned lifecycle with plugins limited
  to knowledge, connection surfaces, and declarations; compatibility enforced
  where commands run; reconciliation of serving state; and state-aware
  rollback. Also added update properties: cost proportional to change,
  convergence in a single run, release channels, failure containment,
  adoptive and reversible migration, delivery of plugin payloads that does not
  disturb running sessions, and three-platform parity. Moved artifact consumption into the new
  [Runtime Assembly & Artifact Admission](runtime-assembly/README.md) child.
  Stated at intent level so that the existing cutover, release-role, and
  artifact-promotion work composes into one lifecycle rather than gaining
  parallel authorities. Scoped *self-provisioning-runtime* to standalone
  addons, with integrated-profile hosts delegating to one installer and
  supervisor.

- **2026-10-09** — Clarified the operator-confirmed installation boundary:
  source builds and cleanup remain outside the checkout, while an intentional
  higher-level updater can retain separately governed source synchronization.
  Preserved source installation, explicit integration, and chosen-behavior
  protection rather than weakening them to match installer side effects.

- **2026-10-08** — Made lifecycle-transition authority explicit within
  *zero-downtime-cutover*: concurrent update and recovery callers share the same
  ownership boundary, and unfinished work is distinguished from abandoned work.
  Folded up from the shared cutover serialization and durable recovery model
  while reconciling agent-bridge's generation handoff.

- **2026-09-09** — Generalized *hooks-and-callbacks-are-transient* beyond
  Copilot-invoked hooks: any repeated, on-demand caller of a
  *work-coalescing-singleton* (an ordinary CLI invocation recomputing an
  expensive shareable answer, not only a session-lifecycle hook) should reach
  it as a thin, ref-counted subscriber rather than compute its own competing
  copy. Direct in-process computation stays the correct degrade path, not the
  steady-state default. Paired with the same-day agent-worktrees vision
  revision this generalizes into a concrete plugin instance.
- **2026-09-03** — Added the **lifecycle tier** and **stable lifecycle launcher**
  concepts, the **least-privilege-lifecycle-tier** feature, and the
  **register-once-cutover-on-update** and **payload-remains-replaceable**
  behaviors. Mined from repeated Windows update failures in which long-lived
  plugin processes retained the marketplace payload as their working directory,
  plus the existing stable-launcher and graceful-cutover mechanisms. The intent
  generalizes the fixes tracked by #621, #622, and #1550: select the least
  privileged sufficient supervisor, register its stable boundary once, move
  versions behind it without renewed elevation, and keep the distributable
  payload disposable.
- **2026-08-25** — Added the
  [Marketplace Installation Cells](installation-cells/README.md) child vision.
  It generalizes the requirement that independently versioned marketplaces can
  ship same-named plugin ecosystems to one host without sharing runtime, state,
  lifecycle, discovery, adoption, or invocation ownership.
- **2026-08-24** — Added the **drop-in contribution registry** concept,
  **self-auditing-drop-in-composition** feature, and
  **stale-drop-ins-are-inert-and-legible** behavior. Mined from a suite-wide
  audit of `providers.d`, `config.d`, Picker pivots, managed SSH fragments, and
  the designed dispatch registrar: consumers generally avoided hard failure,
  but several skipped missing targets silently, retained live state
  additively, restored installed-but-disabled contributions, or had no doctor
  path to identify cruft. The intent separates routine availability from
  hygiene: per-entry failures warn but never abort a sweep; only an authoritative
  scan drives the live desired set; consumer-owned doctor commands report exact
  stale entries and recommend narrow cleanup, while auto-fix requires a
  consumer-issued ownership receipt and pre-unlink identity recheck. Realized by
  the `drop-in-registry-hygiene` pattern and tracked by
  ThomasMichon/copilot-extensions#1043.
- **2026-07-13** — Initial authoring. Intent mined from the recurring
  static-port coordination pain across the service-bearing plugins (the
  hand-maintained loopback-port table in `docs/architecture.md` and the
  per-platform Windows/WSL offset convention), crystallized during an incident
  where a shared-loopback port collision between a Windows-host and a WSL-guest
  coordinator proved the "fixed port, deconflicted by hand" approach brittle.
  The vision generalizes the fix — *discoverable, collision-free, standalone
  local endpoints* — rather than pinning any one mechanism.
- **2026-07-16** — Extended with the **minimal-network-exposure** behavior.
  Sharpens the earlier local-first posture from "don't expose *beyond* the host
  by default" to "prefer to open **no network port at all**, even on loopback."
  Motivated by loopback-TCP binds colliding with, or being phantom-reserved by,
  standard OS components (Hyper-V/WinNAT excluded-port ranges, the WSL mirrored-
  networking shared `127.0.0.1`) — a class of failure a port *reservation* can't
  escape but an OS-native local endpoint sidesteps entirely. Sanctions
  tunnel-over-trusted-transport as the opt-in boundary-crossing mechanism,
  consistent with the standing non-goal that no such tunnel is ever *required*.
  Realized by the `service-transport` and `local-endpoint-discovery` patterns.

- **2026-07-28** — Added the **immutable-versioned-runtime** behavior: a runtime
  install is never mutated in place; versions install side-by-side and the active
  one is selected by an atomic `current` junction/symlink swap, with concurrent
  live versions reconciled by drain-and-cutover rather than by overwriting a
  shared venv. Motivated by a class of failures where parallel installers mutating
  one venv spawned duplicate/broken daemons, and by a running daemon silently
  lagging its installed version. Realized by the versioned-runtime primitive
  (`versioned_runtime.py`); tracked in dotfiles #581 (structural successor to the
  #533 incremental lag fixes, root-cause fix for #123).

- **2026-07-29** — Added the **zero-downtime-cutover** behavior and sharpened
  **immutable-versioned-runtime** to separate the immutable, junction-selected
  *executable logic* from *durable state* that a version swap never touches.
  Generalizes the service model so replacing a running version is zero-downtime
  for both in-flight **requests** and the **scheduled/background work** a service
  owns — health-gate the new version, flip a client-followed routing record
  atomically, drain and hand off queued/scheduled work, then retire the old
  version; reversible up to a commit point. Mined from an operator directive to
  give service-bearing plugins ZDD/cutover for scheduled tasks and requests, with
  durable data (e.g. a search index) living outside the swappable runtime.
  Realized at intent level by the shared `zdd` cutover library (routing table +
  `CutoverOrchestrator`).

- **2026-07-29** — Added the **version-skew-tolerant-contracts** feature and the
  **interoperate-across-version-skew** behavior. Mined from an operator directive
  that plugin payloads now land **independently and asynchronously** — while one
  host was being brought to latest, the marketplace/anchor advanced through
  several dev builds within minutes from concurrent work, and a running daemon
  routinely lags its own installed payload (the whole #533 lineage). The
  conclusion: the service model must **allow** skew and be robust to it, not race
  it away. The convergence machinery (running-aware reconcile + drain-and-cutover
  from #533; immutable-versioned runtime from #581) is demoted from a correctness
  *precondition* to a convenience that merely reduces skew — correctness itself is
  moved into the **communication contracts**, extending the install contract's
  existing config-schema-migration discipline to **live communication**: every
  contract, endpoint, and protocol carries an explicit version and a
  backwards-compatible tolerance window (tolerant reader, additive evolution,
  deprecation windows, capability negotiation). Tracked in dotfiles #632 (the
  vision→reality delta: inventory and version the live wire contracts — HTTP,
  ACP-over-WS, the endpoint/rendezvous handshake, cross-plugin relay/provider
  calls, and the fabric coordination contract).

- **2026-07-30** — Added the **self-provisioning-runtime** feature: enabling a
  runtime plugin auto-installs and version-reconciles its runtime at session
  start, with no manual install step. Mined from a verification pass on the
  service model against reality. The launch-time payload+runtime reconciler
  (`runtimeScope` + `agent-worktrees reconcile-plugins`) already realizes *part*
  of this — but only via the **agent-worktrees worktree launcher** (so a session
  not launched through it, or a machine without agent-worktrees, never
  self-provisions), and a `machine-gated` runtime is **skipped** wherever a gate
  manifest is absent. The intent generalizes that partial mechanism: *any* enabled
  runtime self-provisions on *any* session start, gated only by where it is
  permitted. Tracked as the vision→reality delta in dotfiles (the
  *self-provisioning-runtime* effort). This pass also **reaffirmed** (did not
  change) **minimal-network-exposure** / **discoverable-local-endpoint**: the
  service-bearing plugins still bind **fixed, well-known default ports**
  (agent-bridge 9280/9281 + relay 9857, agent-dispatch 9847/9331) despite the
  rendezvous infrastructure already existing — the standing intent is OS-assigned
  ephemeral (or socket/pipe) endpoints advertised through discovery, never fixed;
  carved as the *dynamic-endpoints* delta in dotfiles.

- **2026-08-12** — Substantially strengthened **self-provisioning-runtime** and
  reaffirmed the plugins' **independence from the optional control-plane**. The
  original 2026-07-30 realization still pinned provisioning to *session start via
  the agent-worktrees launcher*; this pass generalizes it to a **layered,
  launcher-independent bootstrap** — (1) the plugin's **binstub provisions on first
  use** (the broadest path; reaches the Copilot app / cloud agent where no
  launch-wrapper or session hook exists), (2) a session-start **stamp** as an
  optimization where hooks fire, (3) a **fail-closed skill readiness check** that
  guides the agent to bring the runtime up. Made explicit that agents start
  sessions **out of order, concurrently, and ad-hoc**, so provisioning is
  idempotent, version-keyed, throttled, and **lock-serialized**, and that a plugin
  **self-acquires its own toolchain** when the venv/package manager is absent.
  Extended **platform-native-lifecycle** and **standalone-reachability** to state
  that a plugin **supervises its own daemon and is reachable with the
  installer/configurator control-plane entirely absent** — that app is an optional
  convenience (whole-set update + cross-plugin alignment), never a dependency.
  Reciprocal to the installer vision's broadening into the optional worktree/agent
  control-plane. Mined from the operator's direction during, and the empirical
  results of, the plugin self-provisioning rollout (all binstub/service-installing
  agent-\* runtimes made self-provisioning + clean-room-validated).

- **2026-08-13** — Extended **graceful-composition** to cover a **heavy, invasive
  capability the optional control-plane (the Worktree Manager) provides** — namely
  **terminal multiplexing**: a plugin (the worktree tools, or agent-bridge when
  hosting sessions) **detects mux support and uses it when present, running
  non-muxed when absent**, rather than carrying the multiplexer itself. Keeps the
  heavyweight dependency out of the lightweight plugins while letting muxed sessions
  light up when the Manager is installed. Mined from the operator's Phase-6 DQ9
  decision (mux is Manager-owned; plugins detect-and-fall-back).

- **2026-08-18** — Added the **single-instance-lease** and
  **work-coalescing-singleton** behaviors. Mined from a process-management audit
  of the suite under its now-normal operating point: hosts running **many
  concurrent worktree sessions** (on the order of 5–10) with **frequent mid-flight
  plugin updates**, where each new session launch may re-run a service's start and
  trigger a reinstall. The audit found the model already prescribes clean cutover
  and optional multiplexing, but lacked two things. (a) An explicit **"one active
  per service per host" lease** to make cutover reaping *complete*: repeated
  same-version cutovers and plain restarts were observed **stranding drained-but-
  live passive daemons** that keep holding a port and memory, because a cutover
  retires only the single predecessor it replaces, not every stray. (b) A **named
  work-coalescing service tier** unifying the already-stated worktree resident-
  tracker and the graceful-composition multiplexer, so that many identical cheap
  sweeps (a status refresh) and per-session, per-server transport bridges
  **consolidate onto one warm, refcounted, idle-exiting daemon** instead of
  fanning out one process per caller — the dominant source of process-count and
  memory growth under concurrency. Both are intent-level: the lease is a shared
  primitive beside `zdd`/rendezvous, and the coalescing tier stays strictly
  optional with an always-correct inline fallback. Realized by the
  *plugin-process-hygiene* effort.

- **2026-09-04** — Added **delegated-heavy-companion-runtime** as a narrow
  exception to ordinary plugin self-provisioning. An explicitly configured
  optional capability may keep heavyweight dependencies out of plugin and
  session paths by contributing a declarative runtime contract to an
  already-running trusted supervisor. The supervisor owns package installation,
  immutable publication, rollback, and retention; the plugin has no fallback
  installer authority and remains inert when the capability or supervisor is
  absent. This preserves the default independent-plugin contract while giving
  genuinely heavyweight companions one explicit ownership boundary.

- **2026-10-02** — Added a second, narrow exception to
  **self-provisioning-runtime**: the **bootstrap-killswitch**. Unlike
  *delegated-heavy-companion-runtime* (which changes *who* provisions), this
  changes *when* an already-provisioning plugin's own self-reconcile is allowed
  to run -- an operator/agent can pause it host-wide, for the default
  (non-namespaced) installation only, for the duration of a hand diagnosis that
  a background reconcile would otherwise race. Deliberately scoped outside
  every installation cell's own ownership boundary (see *Marketplace
  Installation Cells*) so the switch can never cross into or be reached from a
  namespaced marketplace cell's independent reconcile; fails open on a missing
  or corrupt switch; no automatic expiry. Realized by the
  `libs/bootstrap-killswitch/` mechanism (vendored per-plugin guard +
  `agent-machines bootstrap-killswitch` CLI).
