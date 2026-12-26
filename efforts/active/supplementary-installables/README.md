# Supplementary Repository Installables

## Goal

Implement the [supplementary-installables vision](../../../visions/installer/supplementary-installables/README.md):
the existing centralized installation system manages tools, services and
applications directly authored by adopting repositories and their selected
plugins, without another installer. Discovery follows the effective,
source-current plugin roster and conventional registrations; installation
extends the modern locked-uv, wheel-first complete-application path through
Worktree Manager's existing owners.

- **Slug:** `supplementary-installables`
- **Repo:** copilot-extensions
- **Branch(es):** independent, serial per-slice PRs against `dev`
- **Created:** 2026-12-24
- **Status:** Active
- **Vision:** [Supplementary installables](../../../visions/installer/supplementary-installables/README.md) (all features); [Runtime assembly](../../../visions/plugin-services/runtime-assembly/README.md); [Installer](../../../visions/installer/README.md#authoritative-runtime-replacement)
- **Umbrella issue:** #17273
- **Related:** [Source-Managed Runtime Installs](../source-managed-runtime-installs/README.md) W1 names Manager-owned downstream-installable discovery and leaves declarations repository-owned; this effort supplies those declarations and their handler.

## Guiding Intent

An adopter contributes declarations and application-specific behavior, not a
dependency resolver, wheel builder, launcher generator, updater or supervisor.
Supplementary components use the same preparation, cache, slot construction,
binstub, readiness and publication owners as first-party applications, stay
attributable to their source and lifecycle owners, and remain usable without a
running Manager or Copilot session. Discovery never authorizes installation;
the selected configuration and an explicit installation action do.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Driving worktree | Plan, upstream slices, PR stewardship | managed copilot-extensions worktree |
| Adopting harness (downstream) | Real consumer: Python tool, service and a non-Python desktop app | its own private effort; one-way reference to this effort |

## Coordination

- **Topology:** independent per-slice PRs against `dev`.
- **Host (owns PRs):** driving worktree.
- **Handoff:** downstream adoption consumes released slices; it never forks the handler.

## Context

- The modern application path: `worktree_manager.application_footprints`
  (plan/select_generation/install of `footprint.json` + `apps/<app>`), the
  installed input producer `tools/local_install_source.py --prepare-applications`
  (shipped as Manager `runtime-input-provider` assets), `runtime_application_project`,
  `runtime_application_install`, `runtime_application_binstubs` and the
  explicit-request driver. See the [application contract](../../../docs/patterns/fast-application-install-and-cutover.md).
- `[tool.copilot-extensions.python-projects]` already declares repository
  project locations and `[tool.copilot-extensions.application]` declares
  setup/start callbacks. Both are packaging/source discovery, **not**
  installation authority.
- `worktree_manager.repository_suite_roster.plan` composes a worktree's
  effective settings (`SETTINGS_RELS`, including local overrides and the
  knowledge overlay grafted by `agent_worktrees.knowledge_overlay`) but skips
  every non-suite marketplace. That composition is the roster seam.
- `service.yaml` (`agent_worktrees.services._parse_service_yaml`) already has an
  `extensions:` namespace; plugin-owned files conventionally live at
  `<plugin>/scripts/service.yaml`. Registrations extend this, not a new registry.
- Detailed contract and phase design: [design.md](design.md).

## Request

The operator asked to implement this vision end to end through the existing
upstream owners; the public-safe verbatim capture, including the reviewed
installation trigger policy, is in [request.md](request.md).

## Scope Approvals

- Source implementation, focused tests, isolated/contained validation and
  PR delivery are in scope. No production host rollout, elevation, global
  configuration change, new standing service/schedule, or default-channel
  change is authorized by this effort. A reviewed plan is not deployment
  authority.

## Plan

Details per phase: [design.md](design.md#phases).

### Phase 0 — Plan
- [x] Land this effort and claim the umbrella issue.

### Phase 1 — Registration contract and roster planner
- [x] P1a: `extensions.installable` v1 in `service.yaml` + repository contribution manifest; strict parser with explicit outcomes. [design](design.md#registration-contract)
- [x] P1b: `worktree_manager.supplementary_roster.plan`: one composed plugin selection -> canonical source binding -> committed registration bytes, plus repository manifests; qualified identity, precedence, disabling, dependencies, applicability, conflicts. [design](design.md#roster-planner)

### Phase 2 — Install handler on the modern path
- [x] P2a: Adopter-commit admission mode in the canonical producer, packaged in the Manager input provider. [design](design.md#install-handler)
- [x] P2b: Canonical exporter + `application_footprints` stage/activate; namespace reservation; receipt; explicit `install`/`status`/`which`; warm reuse of qualified ready generations; busy-only convergence.
- [x] P2c: Service applications: app-owned setup/start/readiness via `[tool.copilot-extensions.application]`; single installation owner ([design](design.md#service-ownership)); staged != ready.

### Phase 3 — Update integration and scoped retirement
- [x] P3a: After managed-anchor sync, the update derives the roster and installs the required supplementary set; failures stay per-installable.
- [x] P3b: Receipt-scoped retirement only for validly absent/disabled registrations; malformed/unavailable sources retain installations.

### Phase 4 — Packaging-neutral boundary
- [x] P4a: Document and test a thin Python packaging adapter that carries prebuilt non-Python artifacts and their lifecycle faithfully. [design](design.md#packaging-neutral-boundary)
- [x] P4b: Installation-aware tool guidance: docs and a skill-facing resolution contract (resolve installed or report absence + install command).

### Phase 5 — Adoption fixes
- [x] P5a: An unavailable or malformed source blocks only installables whose dependency closure touches it; `plan`, `install`, `converge` and `which` report it per installable. [design](design.md#roster-planner)
- [x] P5b: Batched, cached committed reads with a constant Git-process count per plan.
- [x] P5c: Producer project requirements (version agreement, key/name, build backend, build requirements) are `malformed` at planning time.
- [ ] P5d (follow-up, #17408): Evaluate building other PEP 517 backends through the governed toolchain.

## Validation Plan

- [x] V1: Parser/roster unit tests: disabled, local override precedence, unknown/malformed/unavailable sources, duplicate/conflicting identities, dependency cycles, platform exclusion.
- [x] V2: Isolated-root end-to-end: missing runtime -> `which` reports absence -> explicit install -> installed CLI runs from its slot (not source).
- [ ] V3: Warm reuse (no producer/uv resolution on unchanged inputs), changed source and changed lock inputs each produce a new generation; timed cold/warm/changed entry points recorded. Warm reuse is tested; changed-input generations and recorded timings remain (#17408).
- [x] V4: Concurrent install requests converge on one installation.
- [x] V5: Error paths: producer failure, setup failure, readiness failure are attributed to phase/owner; no replay; staged-only never reported ready.
- [ ] V6: Service fixture: setup/start/readiness via app callbacks; config/data preserved across update and retirement. Callback ownership and configuration preservation are tested; a service start/readiness fixture remains (#17408).
- [x] V7: Packaging-neutral fixture: non-Python artifact carried by an adapter installs, runs and retires.
- [x] V8: Downstream adopter consumer check (tracked privately; result summarized here without naming it).

## Proposal

See [design.md](design.md).

## Journal

### 2026-12-24 — Kickoff
- Effort created from the landed vision (#11806, vision issue #11803 closed).
  Deduplicated: no existing implementation, issue or effort beyond the
  related Source-Managed Runtime Installs W1 seam.

### 2026-12-25 — Downstream consumer check findings (P5)
- A downstream adopter's trial found that one remote-marketplace plugin
  blocked every installable, that planning spawned a Git process per file
  read (minutes on a large repository), and that producer requirements and
  an unsupported build backend surfaced only during installation. P5 fixes
  the first three; other build backends are deferred to a follow-up.

### 2026-12-26 — P1-P5 landed; consumer check passed
- Landed: P1 #17284, P2a #17289, P2b #17291, P3 #17328, P4 #17343, P5 #17376.
  P2c needed no new code: app-owned setup/start/readiness already come only
  from `[tool.copilot-extensions.application]`, and staged installs are never
  reported ready.
- V8: the downstream adopter was re-validated against `dev` with its real
  committed settings, in a throwaway clone with a temporary install root.
  - `plan` reports a plugin-owned tool as required and a `uv_build` app as
    unsupported.
  - `install` built the tool; a second `install` reused it.
  - `which` resolved the installed launcher.
- Remaining work is in #17408: other build backends (P5d), qualified ids for
  malformed rows, separate `unresolved` kinds, and the open parts of V3 and V6.
  The effort stays Active until those are resolved or transferred.
