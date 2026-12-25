# Architecture Patterns

The **prescriptive design layer** for copilot-extensions: *how we build plugins
and plugin services here*, as reusable patterns — distinct from `architecture.md`
(what the suite *is*, as-is) and from `visions/` (what a subject *should
ultimately be*, intent). Patterns are the connective tissue: a pattern is the
established, reusable **how** that *realizes* a vision's **what**.

Read this hub as a **map**: it states the shapes, the design principles, and the
binding invariants, then links to focused pattern docs for the deep dives. It is
the copilot-extensions analogue of a facility "service-architecture" guide.

For the partial wheel-first migration, use
[fast application installation and cutover](fast-application-install-and-cutover.md):
the shared contributor contract, explicit implementation limits and link to the
canonical effort's app-by-app progress/coordination matrix.
[Supplementary installables](supplementary-installables.md) applies that
contract to adopter-registered tools, including the thin Python adapter for
non-Python applications and the `which` resolution contract for skills.

## The layered model

| Layer | Question | Home |
|-------|----------|------|
| **Vision** | what should this *ultimately* be? | [`visions/`](../../visions/README.md) |
| **Patterns** (this) | how do we *build* it here, reusably? | `docs/patterns/` |
| **Architecture** | how does it *actually* work now? | [`architecture.md`](../architecture.md), per-plugin `docs/` |
| **Contribution** | how do I land a change correctly? | [`AGENTS.md`](../../AGENTS.md), `CONTRIBUTING.md`, the harness skills |

A pattern **serves a vision** (name which) and is **embodied by exemplar
plugins** (name them). When you add or change a pattern, keep it intent-agnostic
about the specific plugin — a pattern is a suite-wide convention, not a plugin's
private design.

## Plugin shapes

Choose the simplest shape that fits; don't impose structure a plugin doesn't need.

| Shape | What it is | Examples |
|-------|-----------|----------|
| **Payload-only** | Skills / hooks / a session extension; enabling the plugin is the whole install — no runtime | efforts, visions, context-handoff, customizing-copilot, harness-* |
| **Runtime CLI** | Target: installation-cell runtime + payload-local shim, invoked on demand; legacy implementations still use a global binstub during migration | agent-mcp, agent-containers (migration targets) |
| **Runtime service** | Runtime CLI **plus** a long-lived local service under platform-native supervision. Choosing this shape — or adding an equivalent resident daemon under any other label — must reconcile to [`graceful-daemon-cutover`](graceful-daemon-cutover.md); the cutover contract is a design invariant, not a follow-up enhancement. | agent-bridge, agent-dispatch, agent-vault |
| **Namespace-provider** | A plugin that registers a namespace with a sibling service via a filesystem **manifest** (its binstub driven over a process boundary), rather than running its own daemon | agent-codespaces / agent-containers (providers to agent-bridge) |
| **Managed companion capability** | An explicitly configured optional heavyweight capability whose attributed runtime declaration is materialized only by an already-running trusted supervisor | agent-ssh dtssh host through agent-dispatch |

## Design principles

For launch, hook and repeated-work changes, apply
[performance measurement](performance-measurement.md): explicit caller/work
budgets, cheap diagnostic emission and honest native qualification. Plugin
hooks also follow [hook architecture](hook-architecture.md): native shell,
published files and fire-and-forget Python only.

0. **Architectural change reconciles to the vision.** Before a change that adds
   or alters architecture or behavior, reconcile it to the relevant vision
   (`AGENTS.md` § Visions): it either **closes** a stated vision item (cite it),
   **extends** the vision (revise the vision first), or is **below-altitude** (no
   vision governs it — say so and proceed). Never silently introduce
   architectural intent that contradicts or bypasses a vision. Guide, not gate —
   proportionate to the change.
1. **À la carte first.** Every plugin is independently installable. Never assume a
   sibling is installed or running, and never require shared machine-wide plumbing
   (proxy, tunnel, registry, central coordinator). A lone install is first-class.
   The explicit integrated coordination profile in the machine-fleet and
   plugin-services visions is a scoped exception: its runtime-backed adapters
   invoke the deliberately adopted fleet-manager product and fail explicitly
   when it is absent. Static guidance and ordinary standalone defaults remain
   independent; enrollment is not authority migration.
2. **Compose gracefully.** When siblings *are* present, discover and use their
   optional capabilities without a mandatory central broker and without the user
   hand-wiring them. A missing sibling degrades a feature, never the whole plugin.
3. **The installation is the unit, not the checkout or plugin name.** A plugin
   runs from the runtime owned by its marketplace installation cell, deployed by
   its own installer per the install contract. Nothing at run time depends on a
   git checkout of this repo, and a bare plugin name never selects mutable state.
4. **Right-size the surface.** Payload-only < runtime CLI < runtime service.
   Don't add a daemon, a port, or a resolver a plugin doesn't need.
   Prefer a simple direct implementation over importing a larger related
   framework. Reuse code when it reduces total complexity, not merely because
   its subject is similar. This guides implementation design; it is not a
   runtime admission policy. For static instruction publication, the resolved
   plugins' declarations decide what is copied. Content and harness-composition
   decisions belong in authoring and review, not an on-the-fly evaluator.
   If you add a long-lived resident daemon under any shape, you have taken on the
   [`graceful-daemon-cutover`](graceful-daemon-cutover.md) obligation at design
   time and must justify any claimed exemption explicitly.
5. **Cross-platform parity is a feature.** A plugin behaves the same on Windows
   and Linux/WSL; platform differences are handled at the edges (installer,
   binstub, supervision), never leaked into behavior.
6. **Fail loud on the real cause.** A service that can't bind or reach its endpoint
   surfaces the literal cause; it does not mask the symptom or silently degrade.
7. **One command owner, one attributable invocation surface.** A plugin owns
   each logical command it implements and carries the canonical payload-local
   platform shims for it. Siblings refer to the logical command and consume the
   owning plugin's session glossary; they never re-point its command, embed its
   path, or rediscover it through `PATH`.
8. **Sweep safely; doctor explicitly.** A consumer-owned `*.d` registry processes
   each contribution independently, warns without aborting valid peers, and
   derives live state only from an authoritative current snapshot; an unreadable
   registry preserves last-known state rather than masquerading as empty.
   Cleanup belongs to the consumer's report-first doctor command, never a
   destructive startup sweep.
9. **Make safeguards earn their cost.** Serve the service-model vision's
   `proportionate-cooperation-safeguards`,
   `consolidated-session-hooks-and-batched-discovery`, and the agent-fabric
   vision's `trusted-cooperation-with-economical-evidence`: prefer the simplest
   reliable cooperation contract within established OS/identity and endpoint
   boundaries. Extra hardening needs a concrete threat or failure and
   proportionate benefit—not a hypothetical equally privileged hostile local
   peer, and never slowness that breaks the reliability it claims to protect.
   Reject excessive per-call guards, defensive uncached refreshes without
   failure backoff, multi-hop shell wrapper chains on hot or polling paths,
   unbatched N-per-item spawns, and coarse locks held across slow I/O, Git, or
   subprocesses. Reject distributed positive-proof chains, remote
   proof-of-death censuses, and cross-network atomicity fences where
   caller-supplied deduplication keys, duplicate-request tolerance, and live
   rediscovery achieve reliable convergence. Keep useful freshness, ownership
   and integrity checks; do not turn routine authorized IPC into a redundant
   attestation chain. This principle does not waive any binding invariant or
   authorize removal of an existing safeguard.

## Design invariants (binding contracts)

Invariants are **must-always-hold contracts between a vision and the code** — the
narrow set of properties a change may never quietly break. They are the enforceable
core of the principles above; a reviewer checks a change against these.

- **Promotion prepares app footprints; Manager owns installation management.**
  Main and local pinned-Dev/frozen-WIP promotion use the same materialization
  and version-composition owner to produce wholly-copyable app directories.
  Manager orchestrates their copy, dependency staging and full setup without a
  working Worktrees installer. Embedded code is vendored into its consumer;
  shared IPC providers have separate setup/version lifecycles and are invoked
  through neutral binstubs and IPC, never implementation imports. Staging
  publishes no active selection or neutral redirects. See
  [application footprints](../../visions/installer/application-footprints/README.md)
  and the [receiving plan](../../efforts/active/source-managed-runtime-installs/app-footprint-transition.md).
  Existing source mechanisms are adoption evidence, not exceptions to this target.

- **Separate application versions from state lifetimes.** New application
  footprints use the common application hierarchy and can coexist with legacy
  installs until explicit global-command activation. Version code/setup inputs
  remain immutable after construction. Durable configuration/state lives outside
  slots; only disposable state owned exclusively by one executing version may
  occupy that slot's separate `state/` directory. No successor depends on that
  disposable state, and the exception does not waive live-slot retention.
  See [clean-break state boundaries](../../visions/installer/application-footprints/README.md#clean-break-layout-and-state-lifetimes);
  repository relocation remains separately scoped.

- **Python belongs to the project installation, not ambient PATH.** Each
  independently installed Python project declares its interpreter requirement;
  its setup owner uses `uv`-managed Python to construct the environment.
  Bootstrap/helpers establish their own declared foundation before running
  Python-dependent code. Every app launcher resolves `uv` from PATH and
  delegates Python selection to it, without assuming any installed Python
  directory, including uv storage.
  Installed commands reach their declared project environment without
  rediscovering system/user Python, and status/ordinary launch never download
  an interpreter. Different project requirements coexist; no global Python
  upgrade or mandatory sibling service is implied. Preserve OS execution policy,
  package admission and process custody. See the
  [managed-Python install contract](../install-contract.md#project-owned-managed-python).
  (Serves *Vision installer* `uv-managed-python` and *Vision
  plugin-services* `setup-owned-python-prerequisite`.)

- **Explicit runtime replacement is independent of the incumbent.** Apply
  [authoritative runtime replacement](../../visions/installer/README.md#authoritative-runtime-replacement):
  incoming authenticity/readiness and complete current selection define
  installation success; old recovery, custody/provenance, capabilities, stale
  fences and retirement are not manual-update vetoes. Preserve user state and
  session keepers, inhibit automatic updates only, and revalidate current
  generation/central role at each optional delayed cleanup mutation. Current
  legacy restrictions are adoption gaps, not permanent design exceptions.

- **Circumstantial hooks preserve event-time responsibility.** Instruction
  injection is a circumstance-based skill, not a replacement startup snapshot.
  Acquire reusable input-bound facts, evaluate the current trigger cheaply and
  intervene contextually. Each hook names its purpose, exposure/freshness,
  scoped acknowledgement and invalidation, violation versus dependency outcomes,
  agent-readable recovery, bounded retry cost and inner/outer deadline plus
  owned cleanup. Default to fail open when absent/broken backing suite prevents
  ordinary evaluation, retaining inspection and recovery. Exceptions require a
  documented protected action/prerequisite, positive applicability from available
  trusted inputs independent of missing helpers, bounded errors and reachable
  recovery; suite absence is not applicability proof. Preserve confirmed policy
  violations and unknown lifecycle outcomes
  and one active implementation per event through any transition. See
  [circumstantial hook contracts](circumstantial-hook-contracts.md). (Serves
  *Vision harness-guidance* `circumstance-based-intervention`,
  `reusable-facts-current-decisions`, `bounded-actionable-hook-failures` and
  *Vision agent-worktrees* cooperative write-guard responsibility.)

- **CLI and service contracts tolerate declared version skew.** A changed
  independently deployed boundary declares contract support separately from
  package versions against the executable runtime or running peer. Preserve
  strict CLI parsing; expand receiver support before migrating callers and
  retire old forms only after the supported upgrade/rollback window. Prefer
  owner-internal config enforcement over unnecessary new prerequisite RPCs.
  See [service-contract-evolution](service-contract-evolution.md). (Serves
  *Vision plugin-services* `version-skew-tolerant-contracts` and
  `interoperate-across-version-skew`.)

- **Distributed operations rely on deduplication keys and duplicate tolerance,
  not cross-network atomicity.** Across multi-part networked boundaries (local
  daemons, SSH transports, remote Session Hosts, containers, CodeSpaces, and
  peer bridges), perfect cross-boundary atomicity and distributed positive
  proofs of remote absence or death are non-starters. Anti-retry safety uses
  caller-supplied deduplication / idempotency keys together with receiver
  tolerance for parallel and duplicate requests (converging concurrent
  create/ensure calls, deduplicating matching keys while queueing distinct
  concurrent submissions, and keeping stop and reattach idempotent), backed by
  live rediscovery from durable target registrations rather than indefinite
  fail-closed locks.
  (Serves *Vision agent-fabric* `trusted-cooperation-with-economical-evidence`,
  *Vision plugin-services* `crash-tolerant-service-recovery`, *Vision
  session-hosting*, and *Vision agent-bridge*.)

- **Coordination state machines have single state owners, explicit quiescence,
  and non-forced conditional parking.** In `agent-bridge/core_v2`, only
  `SessionActor` (`actor.py` / `actor_lifecycle.py`) mutates `_state`, and
  foreground turn-idle (`status == "idle"`) is never equivalent to parkability:
  `quiescent` requires `status == "idle"`, not stopping, connected liveness, no
  in-flight prompt/tool/continuation, and all eight async obligation classes
  (`reattach_pending`, `adopted_turn`, `active_background_tasks`,
  `active_background_shells`, `active_schedules`, `active_subscriptions`,
  `pending_queue`, `pending_interaction`) absent, with startup reattach never
  clobbering durable `RUNNING` to `IDLE` before Host confirmation. In
  `agent-dispatch/core_v2`, only the `TaskStoreV2` store layer mutates
  `tasks.status`, `auto_suspend_on_idle` gates on quiescence with non-forced
  `if_quiescent=true` parking and restores `STARTED` on HTTP `409`, and neither
  `core_v2` package imports sibling internals or retired custody/fencing
  modules. Structural boundaries are enforced by
  `tools/check-state-machine-boundaries.py` and
  `tools/promotion_unit_tests/test_state_machine_boundaries.py`; see
  [`state-machine-coordination.md`](state-machine-coordination.md).
  (Serves *Vision agent-bridge*, *Vision agent-dispatch*, and *Vision
  agent-fabric*.)

- **Communication silence and process lifetime are separate clocks.** Services,
  CLIs and tools use a short communication deadline renewed by every received
  target update, including events a consumer does not semantically handle, and
  an independent, very long process deadline with substantial disruption grace.
  Nested preparation streams progress end-to-end rather than buffering it into
  a completion summary. Silence alone is not execution failure or cancellation,
  replacement or replay authority. See
  [progress and timeout contract](progress-and-timeouts.md). (Serves
  *Vision plugin-services §Features/progress-aware-service-and-tool-operations*.)

- **Allocation and embodiment retain one execution workspace.** The ground
  layer allocates space without a session; bridge composes that allocation
  with embodiment or accepts an existing sessionless workspace. Queue lanes
  and code targets do not replace its selected execution repository. Logical
  creation identity survives retries separately from prompt-delivery identity.
  Owned remote allocation is coordinated from the originating worktree;
  allocation requires the receiving workspace and durable originating
  responsibility. Exact claim linkage is asynchronous, not an agent-startup gate.
  SSH and adopted Gateway routes share this owner boundary, without mandatory
  reverse connectivity or a second Bridge/Dispatch allocator.
  See [workspace allocation and session acquisition](workspace-allocation-and-session-acquisition.md).

- **No shared-infrastructure dependency by default.** A plugin service is
  installable and reachable using only what its *own* installer deployed. It
  must never *require* an external reverse proxy, tunnel, mesh, load balancer,
  or service registry. One explicit exception is a
  [`managed-companion-runtime`](managed-companion-runtime.md): an optional
  heavyweight capability that is inert without its declared trusted supervisor
  and never masquerades as the plugin's ordinary standalone runtime. (Serves
  *Vision plugin-services §Non-Goals/no-shared-infrastructure-dependency* and
  §Features/`delegated-heavy-companion-runtime`.)
  The explicit integrated coordination profile is an additional scoped
  exception for adapters to an adopted fleet-manager product, not permission to
  add hidden supervisors or dependencies to existing standalone services.
  Integrated roles retain one lifecycle implementation, immutable activation,
  provenance and effect-side authority fencing.
- **Endpoints are collision-free by construction.** Two plugin services — and the
  same service across the Windows/WSL boundary — cannot independently claim one
  active endpoint. Deconfliction is structural, not a human-maintained fixed-port
  table or per-platform offset. A constrained reverse-listener candidate may be
  occupied; it cannot be advertised without actual exclusive custody, and
  unavailable authorized capacity remains unavailable. (Serves
  *§Behaviors/collision-free-endpoints*.)
- **Endpoints are discovered, not assumed.** A client resolves a service's current
  endpoint from the service's own runtime state; there is no ambient constant a
  mismatch can silently break. (Serves *§Behaviors/endpoint-discovered-not-assumed*.)
- **Local-first exposure.** A service is machine-local by default; reaching beyond
  the host is an explicit opt-in. (Serves *§Behaviors/local-first-exposure*.)
- **Minimal network exposure.** A service prefers a transport that opens no
  network port at all (OS-native socket/pipe) over a loopback TCP port, *even one
  bound to `127.0.0.1`*; when a port is unavoidable it is OS-assigned and
  discovered, never fixed; a boundary is crossed by an opt-in tunnel over an
  already-trusted transport, never a new inbound port. (Serves
  *§Behaviors/minimal-network-exposure*.)
  The narrowly scoped
  [constrained reverse-SSH grant exception](service-transport.md#constrained-reverse-ssh-listener-grants)
  permits a retained actual server bind from an already authorized finite
  loopback set when OS-assigned allocation cannot be narrowly authorized.
  It does not relax local endpoint defaults, permit forwarding-policy widening
  or promise capacity when every authorized candidate is occupied.
- **Deploy through the pipeline, never edit the deployed copy.** Source lives in
  the repo; changes reach a runtime only via the installer + version bump. Editing
  `~/.copilot/installed-plugins/…` or a runtime dir is forbidden.
- **Marketplace provenance qualifies every installation-owned artifact.** Plugin
  name and version alone never select a runtime, mutable state, service, endpoint,
  provider, project-adoption record, or lifecycle claim. An operation inherits a
  validated installation context from its attributable payload/runtime or receives
  an explicit management context; missing or mismatched provenance fails closed.
  (Serves *Vision plugin-services/installation-cells*; see
  [`marketplace-installation-cells.md`](marketplace-installation-cells.md).)
- **Runtime installs are immutable and versioned.** An installer never mutates a
  runtime venv in place. A new version is built into its **own** directory beside
  the old one and the active version is published by an **atomic** `current-version`
  **marker file** (on Windows there is no junction at all — a reparse point was
  blocked by RedirectionGuard/WinError 448 on managed devices; POSIX keeps a
  `venv`/`.venv` symlink into the active slot, but the marker is authoritative); a
  running service keeps serving its own immutable files until it is cut over or
  retired, and rollback is a marker rewrite,
  not a rebuild. Concurrent live versions are reconciled by best-effort handoff
  or bounded cold takeover +
  shared routing/port state, never by racing to overwrite one install — so a
  concurrent-update corruption (duplicate/broken daemons) cannot happen by
  construction.   Realized by the versioned-runtime primitive (`versioned_runtime.py`), whose one
  canonical source is `libs/versioned-runtime/versioned_runtime.py` (vendored
  byte-identically into each plugin's `scripts/` by
  `tools/sync-versioned-runtime.py`),
  it is the **default** for every Python runtime and **enforced** by
  `tools/check-install-contract.py` in CI (a runtime that skips the layout fails);
  it is **always versioned** on both OSes -- the `AGENT_<NAME>_VERSIONED` /
  `COPILOT_EXT_NO_VERSIONED` opt-out and the legacy in-place-venv fork are retired.
  (Serves *Vision plugin-services §Behaviors/immutable-versioned-runtime*; tracked
  in dotfiles #581.)
- **A version bump ships the change.** Every plugin change adds a changefile in the
  same PR (see `docs/pipelines.md`); the promotion pipeline applies the actual
  version bump when it consumes that changefile. An un-changefiled plugin
  change is silently ignored by the marketplace.
- **Runtime installation is independent of plugin loading.** Explicit
  installation/maintenance selects and prepares the runtime; session-start,
  first-use and skill readiness paths discover compatible installed capability
  or report its absence, not install or stamp it. Components remain independently
  installable without a mandatory Manager. (Serves *Vision plugin-services
  §Features/self-provisioning-runtime*.) The old
  [`runtime-self-provisioning`](runtime-self-provisioning.md) realization remains
  documented as legacy transition until the independent installer is qualified;
  this revised invariant does not claim current code has already migrated.
  An explicitly configured optional
  [`managed-companion-runtime`](managed-companion-runtime.md) retains its
  delegated installation authority: enabling the lightweight connector does
  not provision the capability, and only its trusted owning supervisor may do so.
- **Shared-data locks guard short state transitions, never slow work; repeated
  scans cache and back off.** Never hold a shared-state, record, or SQLite
  critical-section lock across subprocess execution, Git commands, network I/O,
  or directory walks: snapshot inputs under a short lock, compute lock-free,
  and commit atomically (or with CAS) so background reconciliation cannot
  starve hot-path hooks or interactive callers into `state-lock-busy` failures
  or timeouts. Dedicated singleton, cutover, and installation ownership leases
  (per [`graceful-daemon-cutover`](graceful-daemon-cutover.md)) remain separate
  lifecycle-serialization primitives and do not share or block hot-path state
  locks. Repeated discovery, runtime slot resolution, and status sweeps reuse
  TTL + mtime/generation-invalidated snapshots, batch N-per-item lookups into
  one map read, avoid multi-hop shell wrapper chains on hot or polling paths,
  and back off persistently failing or timing-out targets rather than spinning
  CPU or flooding logs. (Serves *Vision plugin-services*
  §Behaviors/`proportionate-cooperation-safeguards`,
  §Features/`consolidated-session-hooks-and-batched-discovery`, and *Vision
  agent-worktrees* §Derived status.)

- **Every runtime command is payload-attributable.** Every runtime-bearing
  marketplace plugin declares all agent-facing commands in
  `payload-invocation.json` and commits the generated POSIX/PowerShell/CMD
  shims. Static command catalogs and `$SESSION_STATE/.local/bin` launchers are
  materialized by `agent-worktrees`' single consolidated `sessionStart` pass
  (`session_catalog_consolidator.py`), and genuine dynamic per-session writers
  (`scripts/write_session_guidance.py`) execute concurrently inside
  `session_dynamic_guidance.py` rather than registering separate per-plugin
  `bootstrap-check`, `register-*`, or `write-session-guidance` `sessionStart`
  hooks. Static prose names logical commands, never another plugin's direct
  path; missing or ambiguous ownership never falls through to `PATH`. Core
  `agent-*` runtimes additionally participate in the installation-cell coverage
  enforced by `libs/payload-invocation/tests/test_agent_plugin_coverage.py` and
  `tools/test_session_start_consolidation_e2e.py`. See
  [`runtime-agent-plugin.md`](runtime-agent-plugin.md).
- **Enabled machine-gated runtimes are never silently omitted.** Each enabled
  `runtimeScope: machine-gated` plugin publishes a bounded, plugin-owned
  installer/readiness module manifest or an explicit decline. Discovery
  qualifies module identity by validated marketplace installation provenance,
  resolves only payload-local scripts or declared payload commands, validates
  the complete dependency graph before mutation, and leaves execution and
  whole-run policy to an optional consumer. The plugin remains independently
  installable without that consumer. See
  [`installer-readiness-modules.md`](installer-readiness-modules.md).
- **Initial command context stays static.** A session command glossary contains
  exact attributable invocation data and, at most, stable bounded pivots such
  as machine/repository names. It never snapshots worktrees, sessions, leases,
  health, or live agents; fast-changing resources are queried through the mapped
  command at the point of use.
- **Repo mutation is an adopt-only power.** `install`/`update` act on
  **machine-local** state only — they may migrate local config *schema* and *warn*
  on a stale/deprecated repo convention, but never alter a repo's committed config
  or inject its git hooks, and never change user *behaviors*. Only `register`/`adopt`
  mutates a repo (taking user preferences); since you adopt only repos you own, the
  power is confined to owned repos by construction. (Serves *Vision plugin-services
  §Features/install-adopt-boundary*.)
- **Config schema is backward-migratable within a bounded window.** A machine-local
  config's schema evolves by **migrate-by-rewrite** (an explicit `schema_version` +
  ordered `vN -> vN+1` migrators applied on read and persisted on install/update),
  never by an unbounded legacy-tolerant loader. The `vN -> vN+1` chain stays
  unbroken for at least the last version or two, **enforced by checked-in
  prior-version fixtures** that must migrate to current and load — so accidental
  backward-incompatibility cannot land, and a breaking change is a deliberate,
  fixture-updating act. (Serves *Vision plugin-services §Behaviors/install-leaves-repos-unaltered*;
  see [`config-schema-migration.md`](config-schema-migration.md).)
- **Primitives below, orchestration above.** A lower fabric layer exposes a
  **mechanism** (e.g. "launch a session in a worktree"); the **policy** that
  composes it into a workflow (e.g. a handoff: continuation + claimable delegation
  record + successor cutover + verify + retire) lives in a **higher** layer — never
  baked into the primitive's owner. A layer must not draw a higher layer's
  orchestration concern inward. (Serves *Vision agent-fabric
  §Behaviors/handoff-orchestrated-above-primitives*.)
- **Handoff takeover is successor-acknowledged and predecessor-preserving.**
  Persist the baton before launch; candidate startup never moves the head;
  explicit successor consumption checkpoints and acknowledges before
  succession/head/title changes; predecessor retirement is last and requires
  the originally observed process creation identity. A failed or unacknowledged
  successor leaves the predecessor and stored baton recoverable. (Serves
  *Vision agent-fabric §Features/delegate-and-hand-off*; see
  [`context-handoff-lifecycle.md`](context-handoff-lifecycle.md).)
- **A handoff seed is a locator, never the baton.** The full-fidelity
  continuation has exactly one durable home. The startup seed is bounded,
  single-line, and carries only a task lead, the canonical consume action, and
  one short opaque recovery locator. It contains no executable source, shell
  command, quote-sensitive recovery text, or installed path, so terminal
  rendering, shell quoting, and process argv never become the storage channel. (Serves *Vision agent-fabric
  §Behaviors/context-pressure-is-a-continuity-signal*; see
  [`context-handoff-lifecycle.md`](context-handoff-lifecycle.md).)
- **Cross-plugin payload argv remains data.** A payload-only orchestrator
  resolves a sibling command only inside its own provenance-checked marketplace
  installation cell. If it must enter the sibling's runtime directly, it uses
  that payload's authoritative runtime resolver, then launches exact argv
  without ambient `PATH` choosing the payload/runtime, shell source
  interpolation of user-controlled arguments, shell-to-native re-serialization,
  cwd/PYTHONPATH import shadowing, or locale-dependent text encoding. First-use
  provisioning has a separate installation-sized timeout.
  (Serves *Vision plugin-services/installation-cells* and
  *agent-fabric/delegate-and-hand-off*; see
  [`context-handoff-lifecycle.md`](context-handoff-lifecycle.md).)
- **Durable coordination identity precedes ownership.** When a project requires
  an external state root, every claim/lease/resource producer resolves the
  qualified owner's versioned coordination readiness before its first mutation
  or external side effect. Known compatible rejection fails closed; teardown
  and read-only inspection remain available; optional peers degrade only when
  absent or incompatible. See
  [`state-root-coordination.md`](state-root-coordination.md). (Serves *Vision
  agent-fabric* resource claims, leasing, and accountability.)
- **Lifecycle logging is durable, fail-silent, parity-equal, and joinable.**
  High-level worktree/session lifecycle events go through the single
  `activity.log_event` writer (or its `activity-log` binstub) into the durable,
  self-pruning **activity log** — never a hand-formatted line, and never a write
  that can raise into the flow it observes. The Windows and POSIX launchers emit
  the **same** marks at the same points (a one-platform mark is a parity defect),
  each flow stage that can fail emits symmetric **start + end** marks, and one
  launch flow is tied together by a **`launch_id`** stamped on every record so a
  trace is reconstructable across process boundaries rather than guessed by
  timestamp. Verbose detail stays out of the coarse activity log; command traces
  needed for later investigation use the existing diagnostic retention and
  discovery owners rather than relying on ephemeral setup files.
  (Serves *Vision plugins/agent-worktrees* — owns the event log + lifecycle
  hooks; see [`lifecycle-activity-logging.md`](lifecycle-activity-logging.md).)
- **Session discovery never sweeps the state root.** Linking a worktree to its
  Copilot session(s) resolves subfolders of the session-state root by **exact
  session id** (via the worktree session registry), never by enumerating the
  directory. A full sweep is quarantined to one explicit, user/agent-initiated
  **backfill/recovery** verb; normal operation (`list`, status, finalize, resume)
  must never iterate the state root — otherwise per-worktree enrichment degrades to
  O(worktrees × total sessions). (Serves *Vision picker §Features/programmatic-parity*,
  *§Behaviors/live-not-snapshot*; see
  [`session-state-access.md`](session-state-access.md).)
- **Drop-in registries are non-blocking and doctorable.** A malformed, missing,
  stale, disabled, or ambiguous `*.d` contribution can disable only itself:
  every other valid entry still loads, the live desired set forgets entries that
  are no longer valid after an authoritative scan, an indeterminate scan keeps
  last-known state, and the consumer emits aggregate-bounded warnings with stable
  reasons. The consumer's doctor surface reports exact
  entry/target/remediation; routine discovery never deletes state, and auto-fix
  is allowed only with a consumer-issued ownership receipt plus an immediate
  file-identity recheck. (Serves *Vision plugin-services
  §Features/self-auditing-drop-in-composition* and
  §Behaviors/stale-drop-ins-are-inert-and-legible*; see
  [`drop-in-registry-hygiene.md`](drop-in-registry-hygiene.md).)
- **Query current facts at the point of use.** A short plugin rule gives
  the expected CLI and purpose. Prefer a bounded, non-mutating owner query
  over a session copy. Name the unrecoverable fact or machine consumer
  before adding a launch record.
- **Indispensable launch evidence never relies solely on `sessionStart`
  `additionalContext` composition.** Multi-hook `additionalContext` aggregation
  is empirically unreliable -- sessions have been observed where no
  contributor's output reached the model at all, not just a last-writer-wins
  loss. A required exact-session record must be delivered through a
  plugin-rule pointer plus an output-free `sessionStart` hook
  side effect that writes session-scoped content to
  `~/.copilot/session-state/<sessionId>/instructions/<plugin>/<topic>.instructions.md`,
  which the pointer instructs the agent to read; the hook itself always emits
  `{}`. Direct plugin-owned `additionalContext` output remains the preferred
  fully dynamic path once native host composition is proven at the supported
  version floor across fresh, resume, non-interactive, and ACP launches -- only
  then should a plugin add it, and only as a declared, scanner-visible
  contract, never as an undeclared "redundant" supplement alongside the
  exact-session file. (Serves
  *Vision harness-guidance §Features/concise-context-kernel*,
  *§Behaviors/ambient-delivery-fails-open*; see
  [`session-scoped-dynamic-guidance.md`](session-scoped-dynamic-guidance.md).)
- **Static plugin-owned policy ships as plugin rules, never as projected
  copies.** Policy that must apply before any skill is chosen is an
  always-applied `rules/<topic>.mdc` plugin rule that the host loads with the
  plugin. Do not copy it into consumer checkouts, keep checked-in selectors or
  reviewed fallback bodies, or rewrite it per session. Only indispensable
  computed launch records use the exact-session file above. (Serves *Vision
  harness-guidance §Behaviors/ambient-delivery-fails-open*; see
  [`worktree-scoped-dynamic-guidance.md`](worktree-scoped-dynamic-guidance.md)
  for the retired projection and its leftover-copy cleanup.)
- **A module extracted from a monolith never grows a reverse-import
  accessor back into it.** A sibling module calling back into the root it was
  just split from via a lazy `core()`/`_core()` accessor — kept only so a
  test's `monkeypatch.setattr(m, "<name>", ...)` against the root still takes
  effect — is a trap, not a shortcut: it makes every future split preserve
  the same indirection instead of actually decoupling anything. A genuinely
  shared helper gets a real shared-module home both siblings import
  directly; a test patches the module where a name is actually defined,
  never a historical re-export. See
  [`compatibility-root-decoupling.md`](compatibility-root-decoupling.md).

## Patterns

Focused deep-dives (each states: the problem, the standard approach, the rationale,
the exemplars, and the vision it serves):

| Pattern | Concern |
|---------|---------|
| [in-picker-device-authorization](in-picker-device-authorization.md) | Existing provider-owned device authentication through summary-conditioned actions and the shared nonblocking Manager modal; safety boundaries, SSH use and bounded candidate consumers |
| [runtime-agent-plugin](runtime-agent-plugin.md) | The complete “add an `agent-*` plugin” path: choose the smallest runtime shape, implement the cross-platform install contract, generate payload-local commands, wire attributable bootstrap/glossary hooks, write skills against logical commands, and add service/provider ownership without dynamic initial-context snapshots |
| [circumstantial-hook-contracts](circumstantial-hook-contracts.md) | Binding hook responsibilities and the plugin-delivered practical contract: fact exposure, event-time intervention, acknowledgement, failure/retry behavior and whole-path cleanup budgets |
| [hook-architecture](hook-architecture.md) | The runtime shape of every plugin hook: native shell (sh, PowerShell 5.1, cmd), a thin redirect to the installed binstub and version slot, reading files that services publish, fire-and-forget Python only, time budgets and the shrink-only allowlist enforced by `tools/check-hook-architecture.py` |
| [session-scoped-dynamic-guidance](session-scoped-dynamic-guidance.md) | Prefer scoped owner CLI reads. Preserve exact-session files for necessary launch evidence and existing machine readers. |
| [worktree-scoped-dynamic-guidance](worktree-scoped-dynamic-guidance.md) | Retired: static instruction projection is replaced by plugin rules; `agent-worktrees` only removes leftover generated copies from older releases |
| [context-handoff-lifecycle](context-handoff-lifecycle.md) | How a stored continuation becomes a successor-owned session without losing prompt fidelity, moving the head early, trusting a reused PID, depending on effort/knowledge state, or crossing an ambient/lossy command boundary |
| [telemetry-qos-engagement](telemetry-qos-engagement.md) | Proposed QoS/Engagement measurement semantics, OTel span/event/metric mapping, failure buckets and the source-owned event catalog; no runtime adoption claim |
| [consumer-telemetry-command](consumer-telemetry-command.md) | U0 command-consumer v1 contract: configuration, origin, JSONL framing, bounds, compatibility and source-owner/test scope; runtime adoption remains U1–U4 |
| [local-endpoint-discovery](local-endpoint-discovery.md) | How a service exposes a discoverable, collision-free, local-first endpoint — the anti-static-port pattern, incl. the rendezvous / port-mapping file |
| [service-transport](service-transport.md) | Which channel a service exposes — the transport ladder (stdio → OS-native socket/pipe → OS-assigned loopback → tunnel) and the named-pipe/UDS reality |
| [service-contract-evolution](service-contract-evolution.md) | Strict CLI syntax and versioned process/transport contracts: active-runtime support metadata, provider-first expand/migrate/contract rollout, additive config semantics and focused upgrade/rollback coverage |
| [service-lifecycle-supervision](service-lifecycle-supervision.md) | Least-privilege lifecycle tiers (user-mode ensure → scheduled activation → system service → container), stable register-once launchers, and cutover-safe updates |
| [versioned-singleton-manager](versioned-singleton-manager.md) | How a host's native service manager's own view of "is this service running" stays coherent across a spawn-new-retire-old cutover — a thin process the service manager tracks permanently, which claims every descendant (Linux subreaper / Windows Job Object), distinguishes a planned cutover handoff from a real crash via the daemon's own `active.json`, and updates itself in place (`execve` on Linux; a Task-Scheduler restart relayed through a short-lived bridge process on Windows) |
| [ephemeral-process-reaping](ephemeral-process-reaping.md) | Why detaching a process to survive its parent (SSH drop, env-var scoping, terminal close) removes the parent's own ability to clean it up, and how to pair it with a liveness-polling reaper (not just a graceful-shutdown hook) that fires on every death path |
| [process-slot-ownership](process-slot-ownership.md) | Managing background processes like memory-safe allocations — an owner-liveness tether (generation supersession + abandoned-passive reap) paired with a single-owner slot + debounce (the OS-level `single-instance-lease` + token election), so a role never gains a second live holder and never outlives its owner |
| [install-vs-adopt-boundary](install-vs-adopt-boundary.md) | Which lifecycle verb may mutate what — `install`/`update` is machine-local (schema-migrate + warn), while each explicit `register`/`adopt` command owns only its documented repo and/or user-state integration scope |
| [config-schema-migration](config-schema-migration.md) | How a machine-local YAML config gains an explicit `schema_version` + scripted `vN -> vN+1` migrate-by-rewrite (the vendored `config-migrate` primitive), applied lazily on read + eagerly on install/update, with a fixture-guarded backward-compat window |
| [a-la-carte-independence](a-la-carte-independence.md) | Standalone-first plugins that compose gracefully, incl. the provider-manifest registry pattern |
| [standalone-service-layout](standalone-service-layout.md) | Four-tier repo layout (`libs/`, `apps/<domain>/`, `services/<domain>/`, prose-only `plugins/<domain>/`) with consistent domain naming between host apps and containerized services, dual-layout migration rules, and decoupled `install/` entrypoints |
| [declarative-fleet-containers](declarative-fleet-containers.md) | Kubernetes-style `<knowledge-repo>/.copilot-extensions/fleet.yaml` manifest, rootless Podman + Compose v2 + Komodo/Periphery across Linux CDEs and Windows `<host>-wsl` MDBs, user-interactive vs. non-interactive auth with per-container `agent-vault` Gateway clients, uniform container-to-Gateway reachability, and the `service-federation/v1` envelope |
| [entity-relationship-model](entity-relationship-model.md) | The suite's ten tracked entity types (worktree, session, task, machine, agent, repo, project, bridge, container, codespace — nine durable, one transient), their owning plugin tier, and a diagnostic playbook mapping each cross-entity traversal question to its current CLI command — or its tracked gap |
| [state-machine-coordination](state-machine-coordination.md) | Single-owner `core_v2` state machines across `agent-bridge` and `agent-dispatch`: 4-state `SessionActor`, turn-idle vs. 8-class quiescence (`quiescent` / `if_quiescent=true`), state-gated sends & queued resume-while-stopping, `TaskStoreV2` single-owner transitions, conditional park `409` recovery, and AST/release-gate enforcement |
| [state-root-coordination](state-root-coordination.md) | How claim/lease/resource producers resolve a qualified owner's versioned durable coordination identity before side effects, while teardown stays available and optional peers degrade by compatible contract |
| [drop-in-registry-hygiene](drop-in-registry-hygiene.md) | How cross-plugin `*.d` registries keep routine sweeps non-blocking while making malformed, missing, disabled, ambiguous, duplicate, and stale contributions visible and safely cleanable through consumer-owned doctor commands |
| [historical-installation-cleanup](historical-installation-cleanup.md) | Explicit report-first historical detectors independent of incremental installation, with selected apply through existing resource-owner custody and no update prerequisite |
| [runtime-self-provisioning](runtime-self-provisioning.md) | How a plugin provisions its own runtime with no manual step and **no dependency on a sibling launcher** — the layered bootstrap (self-provisioning binstub → sessionStart auto-stamp → skill-driven readiness self-check) + toolchain self-acquisition (vendored uv, pip-index bridge), reaching confined envs (Copilot app, cloud agent) |
| [installer-readiness-modules](installer-readiness-modules.md) | How enabled machine-gated plugins publish attributable installer/readiness modules (or an explicit decline), how discovery joins settings to installation-cell provenance without cache/PATH assumptions, and how strict graph validation produces an execution-free deterministic plan |
| [cross-platform-parity](cross-platform-parity.md) | One behavior across Windows and Linux/WSL: shells, UTF-8, the WSL/Windows boundary, binstubs |
| [windows-background-process-launch](windows-background-process-launch.md) | How Windows background children and daemons remain invisible from consoleless parents without depending on Default Terminal behavior |
| [project-scoped-invocation](project-scoped-invocation.md) | Reach any layer against an explicitly named project (`--project`), CWD-independently, and the per-project `<repo>` binstub as a uniform `<repo> <layer> …` dispatcher over the agent-* fleet |
| [marketplace-installation-cells](marketplace-installation-cells.md) | Qualify runtime, state, lifecycle, invocation, composition, project adoption, migration, and uninstall by globally distinguishing marketplace provenance so same-named plugin suites coexist safely |
| [durable-vs-versioned-runtime](durable-vs-versioned-runtime.md) | When a plugin carries an expensive, warm, stateful runtime (heavy stack + loaded model) that must outlive routine service cutovers: a durable runtime + warm daemon on its own lifecycle, decoupled from the swappable versioned runtime, config-resolved + capability-matched per host |
| [uniform-runtime-resolution](uniform-runtime-resolution.md) | Exactly one way to resolve+spawn a versioned runtime's interpreter — marker → `last-known-good` → newest complete slot, junction-free, never a `venv`/`.venv` link, never a PATH python — reachable identically from a binstub, a service unit, a hook, and an agent, so no two callers ever bind different slots; the same discipline applies when a companion file relocates to a new plugin — sweep every caller, not just the cutover site |
| [graceful-daemon-cutover](graceful-daemon-cutover.md) | Installer-driven best-effort handoff: prefer shared `zdd` health/route/drain, allow bounded identity-checked cold takeover for incompatible or failed handoff, and require retriable consumers plus crash-tolerant durable recovery; existing graceful adoption is not proof of the fallback |
| [session-state-access](session-state-access.md) | How worktree↔session discovery stays O(worktrees) at any history size: resolve session-state by exact id via the registry, quarantine the unbounded directory sweep to one explicit user/agent-initiated backfill/recovery verb |
| [lifecycle-activity-logging](lifecycle-activity-logging.md) | How worktree/session lifecycle events stay a reconstructable trace: the durable-coarse activity log vs. the ephemeral-verbose setup log, one fail-silent writer, cross-platform parity, symmetric start/end marks, and a per-launch `launch_id` correlation key |
| [codespace-repo-provenance](codespace-repo-provenance.md) | How a provider plugin defines a CodeSpace venue's **repo provenance** (vessel→product `workspace_repo` → the agent's `/workspaces/<product>` checkout + ACP cwd) and its in-venue plugins, via agent-codespaces' two convention-discovered manifest fields — `codespaceConfig` and `codespacePlugins` — so the golden path works with **no control-plane repo or user-level pointer** |
| [work-coalescing-singleton](work-coalescing-singleton.md) | How many callers of the **same cheap, idempotent, shareable** work fold onto one warm, refcounted daemon instead of fanning out one worker per caller — the generalized `hook_ipc.py` wire protocol, the boot-wait/request-deadline timeout budgets, the ref-count/linger idle-exit algorithm, and the always-correct inline fallback, applied to agent-worktrees' resident classify/list accelerator and agent-mcp's per-`(host, server)` multiplexer |
| [cold-spawn-latency-budget](cold-spawn-latency-budget.md) | Measured Windows cold-start cost per process kind (`node`/`python`/`powershell`/`pwsh`/warm-daemon-IPC), why hook *count* (not body size) drives `powershell.exe` spawns, why concurrent batches spike tail latency non-linearly, and the priority order for cutting cost: merge sibling hook entries, route through `work-coalescing-singleton` first, prefer a native wire-protocol client over a second cold interpreter, and optimize extension time-to-ready rather than chasing a language swap |
| [immutable development generations](mutable-dev-slot.md) | Frozen non-editable source-hashed venvs; exact healthy reuse, current-identity supersession, best-effort bidirectional handoff and bounded cold takeover; preserves claim restore targets and labels editable behavior as legacy |
| [vendor-pointer](vendor-pointer.md) | How a duplicated payload surface stays DRY on `dev` yet ships self-contained on `main`: file-pointer stubs for mirrored docs, `uv`-editable canonical references for shared libs, direct canonical source lines for the shared installer engine, and the promotion-time copy-and-rewrite tools that turn each dev-time reference back into shipped local content |
| [dev-main-promotion-pipeline](dev-main-promotion-pipeline.md) | The reusable, repo-portable template for this repo's own `dev`→`main` split: a stable zero-review `main` gated by content-shape (not identity) rather than a redundant second review, a changefile-driven version-bump system, the wholesale-tree-replace promotion mechanic, and the two ruleset misconfigurations that jammed it in production and why |
| [github-actions-workflows](github-actions-workflows.md) | Keeping CI within GitHub's 20-job / 5-macOS concurrency cap: mandatory PR `concurrency:` cancellation, changed-files subsystem path scoping, warm cached OS job consolidation, minimizing serial `needs:` hops within trust boundaries, lean `workflow_run` cascades, and mechanical enforcement via `tools/check-workflow-hygiene.py` |
| [compatibility-root-decoupling](compatibility-root-decoupling.md) | Why a reverse-import accessor back into a module you just extracted from (kept only so tests can keep monkeypatching the original root) is a trap that self-reinforces against every future split, and how to migrate off it incrementally: a real shared-module home for genuinely shared helpers, tests that patch at the definition site, retired per-name instead of a mass rewrite |

The **runtime deploy contract** (venv + binstub + manifest, `uv`, marketplace-vs-
runtime split) is its own established pattern doc:
[`install-contract.md`](../install-contract.md).

## See Also

- Intent: [`visions/plugin-services/`](../../visions/plugin-services/README.md) —
  the plugin service model these patterns realize.
- Reality: [`architecture.md`](../architecture.md) — the as-is topology, ports,
  and install map.
- Contribution: [`AGENTS.md`](../../AGENTS.md), `CONTRIBUTING.md`, and the
  `copilot-extensions-maintainer:contributing-to-copilot-extensions` harness skill (routes design work here).
