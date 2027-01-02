# Visions — copilot-extensions

**Extend Copilot's reach: multi-repo, multi-machine, multi-agent,
multi-harness and multi-surface.** The [agent fabric](agent-fabric/README.md)
defines those outcomes. [Native convergence](native-convergence/README.md)
removes duplication, not reach. [Harness guidance](harness-guidance/README.md)
should make that reach discoverable without deciding the agent's strategy.

The **standing north star** for this repo: what its plugins, services, and
shared systems are *ultimately meant to be*. A vision is pure **should-be**,
revised **in place** (Git is the history), and **intent-level** — it states
*what* should be true and leaves *how* to the work that realizes it. It is not a
spec and not a status tracker.

The canonical vision pattern is governed by the **`envisioning`** skill (from
the `visions` plugin this repo ships); this page adds only the repo's local
bindings. Copy [`TEMPLATE.md`](TEMPLATE.md) to `visions/<path>/README.md` to
author a new one.

## How visions relate to the other constructs

| Construct | Question | Tense | Home |
|-----------|----------|-------|------|
| **Invariants** | "What boundaries must *never* break across re-derivations?" | standing floor | [`docs/INVARIANTS.md`](../docs/INVARIANTS.md) |
| **Vision** | "What should this *ultimately* be?" | should-be (standing) | `visions/` (revised in place, `<=200 lines`) |
| **Compatibility** | "What legacy shims are allowed *only* during migration?" | transitional | [`docs/COMPATIBILITY.md`](../docs/COMPATIBILITY.md) |
| **Effort** | "What are we doing now?" | should-be (a campaign) | a driver/control repo, or this repo's adopted `efforts/` |
| **Doc** | "How does it *actually* work?" | is (truth) | `docs/`, per-plugin `docs/` |
| **Issue** | "What discrete thing?" | to-do | GitHub issues on this repo |

**Efforts are carved from a vision's delta vs. reality** — diff the vision's
should-be against the reality docs (and code), file the misalignments as issues
that *cite the vision item*, and group them into an effort. The vision itself is
never edited to record that cycle; it changes only when the **intent** changes.

## Vision index

| Vision | Scope | Subject |
|--------|-------|---------|
| [release-pipeline](release-pipeline/README.md) | leaf | **Source-owned continuous releases** - the development commit is the durable release and artifact identity; generated main is its qualified view, with independent integrity and atomic-publication evidence and hourly-or-faster delivery of pending changes. |
| [main-owned-workflow-control](main-owned-workflow-control/README.md) | leaf | Assurance-preserving workflow consolidation, supported execution placement and measured review headroom; narrow owner-governed release control survives promotion while ordinary implementation follows reviewed Dev validation. |
| [harness-guidance](harness-guidance/README.md) | leaf | **Harness guidance ownership and delivery** — repositories own local identity and invariants, plugins own concise generic ambient policy, skills own task-time procedures, operator policy remains portable, and context use is attributable and budgeted. |
| [plugins/efforts](plugins/efforts/README.md) | leaf | The **durable planning and continuity layer** — repositories explicitly adopt effort-backed work, reviewed plans execute in waves, worktrees remain responsible until the effort completion gate, handoffs stay compact, and cross-repository ownership follows validated target capability. |
| [plugin-services](plugin-services/README.md) | branch | The **independently installed service model** — plugins are bounded connectors and knowledge, runtime installation/maintenance has an explicit owner, and components remain à la carte; optional integrated releases preserve native readiness, selective/atomic activation and compatibility where commands run. |
| [vault](vault/README.md) | leaf | **Vault service** - credential lifecycle and durable authentication transaction authority, stateless Manager presentation, explicit browser/native interaction, footprint-registry multi-repo cache sweeps with default-vault/fail-closed single-entry scoping, standard central Fleet deployment and independent local use with optional trusted federation. |
| [plugins/agent-mcp](plugins/agent-mcp/README.md) | leaf | **MCP bridge (`agent-mcp`)** — config-driven stdio/HTTP/CLI MCP bridge and resident multiplexer with owner-repo tracking and per-repo adapter duplication, machine-hoisted bare `agent-vault` default-vault resolution, and sanitized `PATH` propagation from the invoking Copilot launch. |
| [plugin-services/installation-cells](plugin-services/installation-cells/README.md) | leaf | *(Superseded)* **Marketplace installation cells** — retired in favor of one `~/.copilot-extensions/` footprint per OS user + `PATH`-first binstubs (`$COPILOT_EXTENSIONS_HOME` for test isolation). |
| [plugin-services/runtime-assembly](plugin-services/runtime-assembly/README.md) | leaf | **Runtime assembly & artifact admission** — verified immutable assembly with exact authority-owned locks and an explicit governed client-source fallback. Promotion requires verified artifact availability before merge; artifact consumption remains optional for install/update of an already-selected verified source release. Neither path bypasses package policy or uses a public runtime fallback. |
| [plugin-services/disposable-runtimes](plugin-services/disposable-runtimes/README.md) | leaf | **Disposable supporting runtimes** - remove noncritical tooling while preserving durable work, sessions and actual machine-management connectivity; credential relays remain disposable, and one local banner explains maintenance and vetoes automatic recreation. |
| [installer](installer/README.md) | branch | The standalone **Installer & Configurator** bootstraps, validates, updates, and repairs a harness and hosts the optional worktree/agent control plane without becoming a plugin runtime dependency. |
| [installer/application-footprints](installer/application-footprints/README.md) | leaf | **Manager-owned application installation** - source footprints versus promoted footprints (the only valid install-source), copyable apps, machine-local promoted-footprint overrides and rolling local promotion, time-bounded worktree-leased local deployment overrides tracked as claims, local vs. release wheel resolution, isolated staging, coherent activation and independently installed IPC dependencies. |
| [installer/configurator](installer/configurator/README.md) | leaf | The **Configuration workbench** hosts plugin-owned backstage panels, read-only composed settings, machine-local controls, and explicit source-delta requests through agent-dispatch maintenance workers. |
| [installer/supplementary-installables](installer/supplementary-installables/README.md) | leaf | **Supplementary repository installables** - effective plugin and repository contributions use the centralized installation system, locked application construction and installed first-use commands across packaging ecosystems. |
| [agent-fabric](agent-fabric/README.md) | branch | The layered **agent coordination fabric** — how many Copilot agents across worktrees, machines, CodeSpaces, and containers are spun up, discovered, delegated to, communicated with, and recovered as one legible whole. |
| [plugins/agent-chat](plugins/agent-chat/README.md) | leaf | **Shared agent conversations** - durable channels, independent reading, explicit membership, native subscriptions and template-backed container delivery through existing fleet/Komodo lifecycle, without replacing work or execution authority. |
| [agent-fabric/agentic-factory](agent-fabric/agentic-factory/README.md) | branch | **Conversational intent-to-outcome composition** — a small planning front door delegates to portable workers and durable tasks, with specialized portfolio oversight and explicit operator control through canonical authorities. |
| [agent-fabric/agentic-factory/agent-topology](agent-fabric/agentic-factory/agent-topology/README.md) | leaf | **Portable topology dispatch** - a conversational allocator retains native-owner assignments, routes same-owner follow-ups, places temporary work and reconciles meaningful minimum role coverage within explicit authority. |
| [agent-fabric/agentic-factory/worktree-stewardship](agent-fabric/agentic-factory/worktree-stewardship/README.md) | leaf | **Explicit handover and consent-based stewardship** — continue a scoped worktree or graduate intent to durable work, preserve decisions and acceptance, sequence dependencies, fence human takeover, and retire only verified completed responsibility. |
| [agent-fabric/agentic-factory/repository-topology](agent-fabric/agentic-factory/repository-topology/README.md) | leaf | **Composable repository roles** — independently combine harness, knowledge, and product repositories with qualified identity, canonical ownership, and scoped access and publication. |
| [agent-fabric/agentic-factory/operational-feedback](agent-fabric/agentic-factory/operational-feedback/README.md) | leaf | **Evidence-grounded operational feedback** — optional fleet judgments and services route accountable proposals through normal tasks and reviews without granting remediation authority. |
| [machine-fleet](machine-fleet/README.md) | branch | **Driver-based machine fleets** — shared conversational/CLI/web controls, resumable observation, extensible service API/UX surfaces and optional Gateway rendezvous; repeatable containerized role adoption through replaceable managers, with explicit authority, stateful placement and capacity ownership (child of agent-fabric). |
| [machine-fleet/gateway](machine-fleet/gateway/README.md) | branch | **Declarative Fleet Gateway** — repository-owned role slots and API/UX namespaces, authenticated outbound service channels, coherent live configuration, protected ingress adapters and thin hosting wrappers. |
| [machine-fleet/gateway/ssh-bootstrap](machine-fleet/gateway/ssh-bootstrap/README.md) | leaf | **Inbound-first Gateway SSH bootstrap** — a standalone attended handoff, single-enrollment public membership and automatic authorization/profile convergence before and after full onboarding. |
| [machine-fleet/loadouts](machine-fleet/loadouts/README.md) | leaf | **Composable fleet loadouts** - contributed role/slot templates, knowledge-owned named-machine composition, multidimensional capacity fitting and confirmed, bounded end-to-end outfitting; optional first-class Actions runner capacity. |
| [machine-fleet/declarative-containers](machine-fleet/declarative-containers/README.md) | leaf | **Declarative fleet containers** - Kubernetes-style knowledge-repo manifest for service roles and persistent containers, rootless Podman + Komodo/Periphery across Linux and WSL hosts, user-interactive vs. non-interactive auth with per-container Vault Gateway clients, uniform container-to-Gateway reachability, and consistent app/service federation. |
| [session-hosting](session-hosting/README.md) | leaf | **Provider-neutral Copilot session hosting** — execution rigs own launch, interaction, observation, reconnection, cutover, and retirement while durable agency/worktree state remains independent of TMux, PSMux, CLI, ACP, SDK, App, or third-party hosts. |
| [plugins/agent-remote-driver](plugins/agent-remote-driver/README.md) | leaf | **Copilot Driver core app** - independently installed or quickly hoisted execution and native-session connector, replacing the Bridge session extension; owns Session Host and mux independently of Manager, with one ACP-compatible broker for headless and headed execution. |
| [native-convergence](native-convergence/README.md) | branch | **Native-construct convergence** — how the harness converges onto Copilot CLI's *own* native constructs (worktrees, workspaces, session boundary, catalogued projects, source/worktree roots, cloud steering over the agent-host protocol): delegate the primitive, align vocabulary + layout, ride native identity/steering, keep the durable value the CLI lacks — never regressing a capability, never hard-depending on an unreleased construct. |
| [plugins/agent-worktrees](plugins/agent-worktrees/README.md) | branch | The durable **worktree-lifetime agency authority** — repository/worktree identity, relationships, head and succession, claims, obligations, asserted disposition, and source-control completion, independent of whichever provider hosts the interactive Copilot process (child of agent-fabric). |
| [plugins/agent-worktrees/worktree-data](plugins/agent-worktrees/worktree-data/README.md) | leaf | **Durable worktree data** — shared owner-qualified discovery, checkout-independent retention, domain-owned lossless exports and revision-bound archival without transferring live authority. |
| [plugins/agent-worktrees/checkout-hydration](plugins/agent-worktrees/checkout-hydration/README.md) | leaf | **Reversible checkout storage** - release stopped, clean checkouts while retaining branches and agency; recover through a nearby catalog and hydrate before ordinary entry. |
| [plugins/agent-worktrees/local-marketplace-redirection](plugins/agent-worktrees/local-marketplace-redirection/README.md) | leaf | **Local marketplace source redirection** — replace opted-in remote declarations on one machine without overriding pins, operator edits, or paired-checkout boundaries. |
| [plugins/agent-worktrees/status-monitor-singleton](plugins/agent-worktrees/status-monitor-singleton/README.md) | leaf | *(Superseded)* **Status-monitor singleton correctness** — implementation mutex mechanics folded into `docs/patterns/process-slot-ownership.md` and `plugins/agent-worktrees`. |
| [plugins/agent-worktrees/continuous-reclamation](plugins/agent-worktrees/continuous-reclamation/README.md) | leaf | **Continuous worktree reclamation** - fair, bounded, authority-scoped collection across registered repositories, preserving responsibility and foreground responsiveness. |
| [plugins/agent-worktrees/pull-requests](plugins/agent-worktrees/pull-requests/README.md) | leaf | The **complete, provider-neutral pull-request capability** — author-side and reviewer-side operations, durable shared transition subscriptions, repo addressing independent of local checkout, and a conformance-tested mock provider (child of agent-worktrees). |
| [plugins/agent-pull-requests](plugins/agent-pull-requests/README.md) | leaf | The **first-class PR plugin and service** — session-scoped local CLI for PR authorship and reviewing, local-to-fleet cached/throttled reads with direct-read backup, direct session-scoped writes with cache refresh hints, and fleet-level long-running observation, subscriptions, and native stale-PR author reminders. |
| [picker](picker/README.md) | leaf | The **Worktree Picker** — the interactive terminal *front door* for viewing, joining, and creating a project's worktree-backed agents, and the fabric's unified presentation surface; **delivered by the optional Installer & Configurator control-plane** (child of agent-fabric). |
| [venue-pivots-ux](venue-pivots-ux/README.md) | leaf | **Capability-honest CodeSpace and fleet-Container presentation** — shared columns/grouping, durable-title/activity grammar, claims/worktree/session relations and provider-owned lifecycle actions; Open/New-venue embodiment and the inverse supervised-worker view with Inspect/Send message/Watch/Show venue actions (child of agent-fabric, sibling of picker). |
| [mux-companion](mux-companion/README.md) | leaf | The **Mux Companion** — a purpose-first dialog and same-window Sidecar with live agenda/subway history, owner-qualified push observations, claims/topology and evidence-grounded input/compaction warnings; optional Manager presentation consumes the Driver-owned Mux-bind seam (child of agent-fabric). |
| [plugins/agent-bridge](plugins/agent-bridge/README.md) | leaf | The **coordination layer** — hosts, addresses, observes, messages, resumes and hands off sessions across projects and venues, with host-selected receiving support, explicit preference authority, compatible reuse and safely evolving version-skew contracts (child of agent-fabric). |
| [plugins/context-handoff](plugins/context-handoff/README.md) | leaf | The **policy owner for continuing a Copilot agent's work across a context-window boundary** — escalating pressure response, continuity of work and mandate across successors, seamless cutover, operator-configurable policy, always-visible communication, and auditable succession, independent of whichever hosting provider (or none) realizes the cutover (child of agent-fabric). |
| [plugins/agent-dispatch](plugins/agent-dispatch/README.md) | branch | The **delegation layer** — durable tasks, atomic claims, registered supervision, recipe-driven loops, worktree identity, recorded outcomes, and visible recovery (child of agent-fabric). |
| [plugins/agent-modules](plugins/agent-modules/README.md) | leaf | Specification-driven module development: bounded agents, pure decisions, independent behavioral audits and versioned application composition (child of agent-fabric). |
| [plugins/agent-dispatch/reviewer](plugins/agent-dispatch/reviewer/README.md) | leaf | The **cooperative reviewer loop** — one task/worktree/session lineage per target review, declarative PR modules, revision-driven resume, required verdicts, and bounded verdict latency/retries (child of agent-dispatch). |
| [plugins/agent-dispatch/task-outputs-and-review](plugins/agent-dispatch/task-outputs-and-review/README.md) | leaf | **Contract-bearing task conversations** — formatted and structured output, independent confirmation, durable history/drafts, compatible completion-publication recovery, affirmative steering delivery and new follow-ups without reopening completed tasks. |
| [plugins/agent-dispatch/tasks-pane-ux](plugins/agent-dispatch/tasks-pane-ux/README.md) | leaf | **Independent Tasks and Maintenance pivots as disciplined operator surfaces** — category-selected retrieval, retained audit access, phase colour reused from the Worktrees palette, an explicit task↔worktree cross-link, a shared prominent-artifacts surface, a Worktree Status card, and a task menu (steer, charter, reset, pause, force-stop, abandon) plus a visible Registrars configuration view (child of agent-dispatch). |
| [plugins/agent-codespaces](plugins/agent-codespaces/README.md) | leaf | The **CodeSpace venue provider** — provisions GitHub Codespaces for a repo, sets them up to run agents headlessly, reaches them over one secured transport, lends the host's identity via the credential relay (borrow-not-bottle), presents them to the fabric under the one coordination contract, and stewards them as a **finite, budget-bounded, shared pool** — leased, reused, state-tracked (in-use/idle/clean/stale), stale-cycled, and telemetry-captured (child of agent-fabric). |
| [plugins/agent-containers](plugins/agent-containers/README.md) | leaf | The **local-container venue provider** — provisions repo-shaped container agents under one fabric contract while separating trusted-development fleets from restricted low-trust sandboxes whose credentials, filesystem, network, tools, and resources are bounded by construction (child of agent-fabric). |
| [venue-parity](venue-parity/README.md) | leaf | **Venue parity** — one dispatch core in agent-bridge with **thin, symmetric venue transports** (`agent-codespaces`/`agent-containers`) that differ only in lifecycle, GitHub-token bootstrap, and cold-boot/idle; same model/skills/cwd/auth/monitoring and scoped relay contract over the selected shared SSH or adopted Gateway channel; local containers as the first-class repro/hardening harness (child of agent-fabric). |
| [remote-interactive-sessions](remote-interactive-sessions/README.md) | leaf | **Remote interactive sessions** — a human-attended, muxed Copilot CLI session in a remote venue is a first-class peer of a local one: an explicit, per-request CLI mode of the existing Session Host, bound through worktree-keyed reservation rather than ambient self-registration, launched symmetrically by any venue provider over the venue-parity transport (child of agent-fabric). |
| [cli-default-bridging](cli-default-bridging/README.md) | leaf | **CLI-default bridging** (Draft, pre-validation) — whether muxed CLI presentation through Copilot Driver's common Session Host broker should become the default, pending extension presence, lifecycle, blocked-interaction and driver-exclusivity proof; factoring the broker does not itself change mode defaults. |
| [host-resource-providers](host-resource-providers/README.md) | leaf | **Host resource providers** — any plugin can register a named, locally-reachable capability (browser control, local config, etc.) that a coordinated session can request through one discoverable, ensure/release-shaped contract, generalizing the credential relay's proven pluggable-source shape beyond credentials (child of agent-fabric). |
| [agent-index](plugins/agent-index/README.md) | leaf | The portable **indexing & semantic-search engine** — meaning-based retrieval over a harness repo's own code, docs, issues, PRs, and commits, ingested as a *good citizen* of managed upstreams; the reusable core a richer search product builds on. |
| [clean-room-validation](clean-room-validation/README.md) | leaf | **Clean-room validation** — turning every install/bootstrap/provision/behave claim into a hard PASS/FAIL on a disposable fresh machine: two tiers (programmatic/CI-able + agent-eval under literal mode), the solo self-sufficiency contract, a scenario matrix (solo → combinations → assembled, ×with/without the worktree base) the suite is measured against as it grows, and a turn-key assembly acceptance gate. |
| [test-portfolio](test-portfolio/README.md) | leaf | **Test portfolio effectiveness** — a contract-mapped, evidence-bearing, tiered, host-safe, and budgeted set of tests that maximizes assurance density rather than raw test count. |
| [coverage-guided-ci](coverage-guided-ci/README.md) | leaf | **Coverage-guided CI test selection** — a durable, trunk-earned coverage baseline drives diff-scoped test targeting for ordinary changes, degrading to a curated smoke fallback whenever that evidence is stale, absent, or coverage debt has saturated it, with the baseline reliably locatable and commit-correlated after every trunk-gate run. |
| [plugins/agent-logger](plugins/agent-logger/README.md) | branch | Portable **session intelligence and chronicling** — evidence preservation, digests, catalogs, attributable accounting, fleet aggregation, and objective daily records; reusable backend capabilities for independent consumers. |
| [plugins/agent-logger/session-intelligence](plugins/agent-logger/session-intelligence/README.md) | leaf | Complete session/process-log evidence, all-session digests and accounting, structured work-item associations, assignable daily aggregation, and shared backend contracts independent of consumer UX. |
| [telemetry](telemetry/README.md) | branch | **Portable telemetry** — common OpenTelemetry-compatible hooks and structured logging, composed harness-owned sinks, operation-scoped enrollment, bounded content-free export, and independent machine-health heartbeats. |
| [telemetry/scoped-adoption](telemetry/scoped-adoption/README.md) | leaf | **Scoped telemetry adoption** - one sink policy across participating apps, knowledge and machine usage preferences, inherited driving origin, explicit exclusions and truthful producer coverage. |
| [telemetry/machine-heartbeats](telemetry/machine-heartbeats/README.md) | leaf | **Machine health heartbeats** - hourly seven-day health and diagnosed-error history, shared through an optional out-of-band carrier with explicit freshness and outage uncertainty. |
| [plugins/agent-machines](plugins/agent-machines/README.md) | leaf | **Machine state and maintenance (`agent-machines`)** — declarative machine-state reconciliation, report-first footprint and config-evolution doctoring across local machines and harness repositories, and an optional carrier-backed per-machine mechanical maintenance queue (`maintain`) with integrity-checked bundles, write-once receipts, and explicit operator authority. |
| [user-state-carriers](user-state-carriers/README.md) | leaf | **User-state carriers** - optional user-owned synchronization, including OneDrive, for selected deliverables, encrypted Vault artifacts, health broadcasts, nonsecret portable preferences, and inert per-machine maintenance bundles and receipts. |
| [process-telemetry](process-telemetry/README.md) | leaf | *(Superseded)* **Process telemetry** — consolidated as Layer 1 process provenance inside [`telemetry`](telemetry/README.md). |
| [process-registry](process-registry/README.md) | leaf | *(Superseded)* **Process Registry** — superseded by [`telemetry`](telemetry/README.md) and daemon instance leases. |
| [ci-failure-remediation](ci-failure-remediation/README.md) | leaf | **Automated CI-failure remediation** — a red trunk validation run gets detection + deduplication and a bounded, reviewed fix attempt through the repo's own ordinary contribution path, with an intent-preserving triage discipline (never mechanically forcing green) and escalation whenever that judgment can't be made confidently. |
| [documentation](documentation/README.md) | leaf | **Adopter documentation** — progressive, capability-honest guidance for assembling a harness, authoritative owner references, portable examples, and change-coupled maintenance. |

<!-- Add rows as visions are authored. A per-plugin vision lives at
     visions/plugins/<name>/; a cross-cutting capability vision at
     visions/<capability>/. -->

## Local conventions

This is the repo's **addendum** to the canonical pattern. It specializes only
the bindings below; it does not restate the core (see the `envisioning` skill).

### Organization

Two placement lanes, depth = specificity:

- **Cross-cutting capability visions** live at the top level:
  `visions/<capability>/` (e.g. [`visions/plugin-services/`](plugin-services/README.md)).
  Use these for intent that spans plugins — the service model, the install
  contract, the credential-relay trust model.
- **Per-plugin visions** mirror the code layout: `visions/plugins/<name>/`
  (e.g. [`visions/plugins/agent-bridge/`](plugins/agent-bridge/README.md)). Use these when a vision maps
  1:1 to a single plugin, so the vision↔`plugins/<name>/docs/architecture.md`
  diff is straightforward.

A **branch** README (a folder with children) is a lean map that links its
children; a **leaf** README is concrete. Decompose liberally — push a component
that is its own subject down into a child vision rather than inlining it.

### Schema & repository authorities

Use the core section set (Purpose & Intent · Concepts & Components · Features ·
Behaviors · Non-Goals / Boundaries · See Also, plus the optional non-authoritative
Provenance). No repo-specific renames or additions.

This repository's standing cross-cutting invariants live in
[`docs/INVARIANTS.md`](../docs/INVARIANTS.md), and its active transitional
migration bridges vs. retired paradigms live in
[`docs/COMPATIBILITY.md`](../docs/COMPATIBILITY.md).

### Issue & effort linkage

- **Tracker:** GitHub issues on `ThomasMichon/copilot-extensions`. Per the
  repo's contribution rules, **claim a stretch with an issue first** (search
  open issues, then take or comment on one). Cite the vision item precisely,
  e.g. *"advances Vision plugin-services §Behaviors/collision-free-endpoints"*.
- **Public-artifact rule:** issues and commits are world-readable — keep them
  generic (no downstream-private names or context), per `AGENTS.md`.
- **Efforts:** this repo has adopted an in-repo `efforts/active/<slug>/` tree
  (see [`efforts/active/`](../efforts/active/)); the vision→reality delta is
  carved into **GitHub issues** here and grouped into an in-repo **effort** that
  cites the vision item it closes. Where a private driver additionally runs the
  work, that driver's plan may **link back** to the public issue/effort.
- **Reality docs:** a vision's *See Also* points at the architecture/README that
  records what *is* (chiefly [`docs/architecture.md`](../docs/architecture.md),
  [`docs/install-contract.md`](../docs/install-contract.md), and per-plugin
  `docs/`). Keep those links live when docs move.

### Cross-repo sequencing

This repo is **PR-required** with a `pr-self-merge` profile. A vision revision
that also drives implementation elsewhere lands through its PR before any
unreviewed direct change in a related repository. Completion-only markers may
follow implementation.

This sequencing policy is intentionally retained in the stable
`visions:cross-repo-sequencing` owner region in `AGENTS.md`. The marker makes
the always-on compatibility/fallback explicit and idempotently reconcilable;
future plugin injection may shrink it through that same marker, but must not
silently remove the ordering invariant.
