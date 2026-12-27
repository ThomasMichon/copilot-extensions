# Manager-owned application footprints

[Back to the effort](README.md) · Tracking: #12905 ·
[Verbatim operator snapshot](inception-transcript.md#manager-owned-app-footprints-and-local-promotion)

## Current objective and scope

Move generic install/update management from `agent-worktrees` to
`worktree-manager`. Keep Manager as the reference without making completion of
its deepest handoff case a prerequisite for coverage of other apps. Extend the existing
promotion and installer machinery; do not build a parallel dependency resolver,
queue or lifecycle engine.

Use the [app portfolio manifest](portfolio-manifest.md) for the next work unit.
Apply the [startup and recovery order](../../../visions/installer/README.md#apps-start-and-recover-before-they-hand-off)
across the whole installable roster. First exercise each selected command or
daemon from its incoming slot, without the outgoing executable. Next withhold
only recoverable state and prove usable recovery by default; measure rebuild
time and source work on representative data. Only then make an outgoing
export, migration or daemon handoff the subject of qualification. Historical
handoff evidence remains useful but cannot mark an untested startup row done.
The same app can expose a live read, a client, a cache writer and a service.
Record them separately when their state or validation differs.

Finite tools select the current build at entry and retain it until exit.
No live handoff is needed when the call has a guaranteed end time and holds
CWD only in the calling worktree, the user's home root, or its own version
slot. Verify that bound and CWD before classifying a call as finite; an
unbounded mode is not covered merely because its entry point is a CLI.
Selection redirects new calls, not existing ones. Reclamation waits for exit.
Verify PR tool installation without starting a service. Live cutover belongs
to long-running services expected not to terminate, including the separately
installed `agent-pull-requests-service`.

| Worktrees entry | Update behavior |
|---|---|
| `list`, `create` | Let the invocation finish on A. Select B for subsequent calls; B does not terminate A's call. |
| `embody` | The finite launcher exits after creating the mux session. Updating the launcher must not terminate or recreate that session. |
| `copilot` | Prefer a thin `.sh`, `.cmd` or `.ps1` front door that hands the terminal to `tmux attach -t <session>` or `psmux attach -t <session>`. No application daemon cutover is needed for an attachment. |

Reclaiming an unused slot is distinct from B retiring a predecessor daemon.
Neither switching the selector nor a call's expected deadline proves exit.

For an independently admitted standalone Manager release, the footprint
producer checks the release manifest against the pristine source payload
before adding deployment metadata. It passes the verified root wheel and
its complete native dependency set to the existing profile and footprint
writers. The resulting slot can be copied and checked by the regular
Manager construction reader without creating an environment or selecting a
version. A missing dependency must fail before a footprint is published.
This preparation step does not replace bootstrap, setup or recovery.

The initial capture cleared review and merged in #12908. The operator
subsequently selected Worktree Manager itself as the reference, through
Manager-owned orchestration, complete Main/pinned-Dev/frozen-WIP footprints,
real install/update qualification and reviewed, CI-passing, merged delivery.
Every owned implementation PR remains owned through actual merge and source
worktree finalization; opening a PR is not completion.

Existing promotion, vendoring, execution, component, native and deployment
owners retain their scope, evidence, reservations and holds. Reconcile concrete
overlaps before editing their source. Host/fleet rollout, credentials/access
changes, unrelated app conversion and bulk repository relocation are excluded.
Vault remains a footprint example; audit Manager's actual dependencies rather
than inferring a Vault/SSH dependency from the example.

## Required model

### Promotion produces the installable unit

- **Source footprint vs. promoted footprint (intent amendment, 2026-12-09).**
  A **source footprint** is a raw development tree (`dev`, a PR branch, or a
  developer worktree) and is **never** a valid install-source. Running
  promotion turns a source footprint into a **promoted footprint**, which is
  the **only** valid install-source; bootstrap, Manager update and repository
  suite declarations must refuse raw source footprints before installation.
- **Repository pin boundary.** A consuming repository's
  `.copilot-extensions/config.yaml` may pin only refspecs that resolve to a
  **promoted footprint** (`main`, a `main` ancestor, or a branch that received
  a promotion snapshot) — or a **registered repository name** resolving to a
  local promoted-footprint folder — never a `dev` commit or PR branch.
- **Machine-local promoted-footprint override.** An uncommitted per-machine
  setting (and explicit bootstrap input) may redirect the suite install-source
  to a **local folder** holding a valid promoted footprint (either a checkout
  of a promoted ref or a directory updated atomically with local promotion
  snapshots). Without that override, bootstrap and update resolve the remote
  promoted ref and pull pre-built wheels from GitHub Releases (preserving
  governed client-source assembly from those verified promoted inputs when
  release assets are unavailable); with that
  override, they install from the local folder and consume the locally-produced
  wheels emitted alongside it. Keeping that local folder refreshed (e.g.
  periodically promoting a local `dev` checkout and then running update) is the
  machine owner's separate responsibility, decoupled from bootstrap and update.
- **Unified local plugin sourcing for direct `main` (intent amendment, 2026-12-17).**
  Even when a `selector=new` host sources directly from `main` rather than a
  locally-produced promotion, Copilot plugins are still sourced from a local
  promotion footprint (`~/.copilot-extensions/main-marketplace` — a verified,
  clean promoted checkout/mirror of `main` without `.git` or `.changefiles`,
  coordinated via `.main-marketplace.rw.lock` and `main-marketplace-state.json`).
  `plugin_resolve`, `agent-worktrees`, `agent-bridge`, and `installation-context`
  consume it through the exact same `PromotedMarketplaceOverride` and
  pure-schema `.github/copilot/settings.local.json` overlay path as a local
  promotion override. Existing worktrees repair `.github/copilot/settings.local.json`
  dynamically on launch/resume, `compose-plugins`, `worktree_sync`,
  `bind-session`, background `SessionStart`, fresh onboarding, footprint
  migration, and `worktree-manager update` / `agent-worktrees refresh-promoted-overlays`
  across every registered project and `worktree`/`knowledge`-class repository.
  Once all machines are on the new footprint, the fleet cutover sequence is:
  (1) confirm every machine resolves its local promotion footprint (`main-marketplace`
  or explicit local-promotion override), (2) sweep/repair `.github/copilot/settings.local.json`
  across every existing worktree, (3) uninstall global `copilot-extensions`
  plugins and marketplace registration, and (4) perform a coordinated restart
  of live agents.
- **Single-footprint tracking and contribution ownership (intent amendment, 2026-12-17).**
  (1) Apps within the same footprint are tracked together rather than split
  across legacy and new roots; (2) `*.d/` contributions (for example
  `registrar.d/`) must have owners within the same footprint — loose sources
  outside the suite are not admitted; and (3) harness-side contributions go
  through `repos.yaml` registrations rather than loose external `*.d/` drop-ins.
- Main carries wholly-copyable `apps/<app>` directories. Its existing
  Dev-to-Main vendoring/materialization flow copies embedded first-party library
  code into every consuming app's `src`; installation does not chase Dev pointers.
  Embedding in `src` is the end state every app must reach before the default
  flip. *Side-by-side publication* below scopes the interim representation that
  the publication stage uses for apps that are not yet embedded.
- A pinned Dev commit or WIP on Dev runs that same promotion flow locally,
  producing an install-footprint folder before orchestration. Freeze the exact
  WIP inputs first; installed code never follows a mutable worktree.
- Local promotion handles all vendoring and assigns local output versions.
  Published releases retain their existing authority; local output does not
  claim release attestation or require edits to tracked source version files.
  The existing version owner must distinguish different immutable inputs,
  including different WIP snapshots, without a second version service.
- Manager consumes the prepared footprint, copies selected app directories
  wholesale into their version slots and uses their own setup frontdoors.
  Prebuilt wheels use one declared convention known to setup, not an arbitrary
  file whose presence silently overrides the project or dependency lock.

### Side-by-side publication of the legacy and new footprints

One promotion publishes both footprints; neither replaces the other.

- **Old (unchanged, default).** `plugins/<x>`, the standalone component
  directories and the root payloads promote exactly as today and keep serving
  the legacy installers. Nothing under `apps/` is read by a legacy path, and no
  legacy path reads `apps/`.
- **New (additive, opt-in).** Each declared roster app also emits
  `apps/<app>` from the promoted tree. The app name is the **prepared
  application identity** that the prepared-footprint pipeline already derives
  (`tools/local_install_profile.py`): the project name when it is one of the
  project's console commands, otherwise its first command. Published
  `apps/<app>` and a prepared footprint's `apps/<app>` (and so
  `<home>/.copilot-extensions/apps/<app>`) therefore share one root, with no
  identity migration. Examples: `worktree-manager`, `fleet-manager`,
  `agent-pull-requests-service` (component key `pr-service`),
  `agent-chat-service`, `agent-dispatch-service`, `agent-ssh-service` and
  `agent-index-service`. A project with no console command has no application
  identity yet: `index-engine` (`plugins/agent-index/server`) stays undeclared
  until its entrypoint is settled by its own owner.
- **Declaration.** A per-app `application-source.json` beside the source
  project's `pyproject.toml` (`{"schema": "copilot-extensions.application-source",
  "version": 1, "name": "<app>"}`) is the only switch. `name` must equal the
  prepared application identity of the project in that directory, which
  promotion discovers from the standalone component sources and the
  `plugins/*` projects rather than from a hardcoded list. Promotion iterates the
  declared apps in name order; an undeclared app emits nothing, so the roster
  converts in reviewable batches and a bad declaration stops promotion (`SKIP`)
  while an app that cannot yet be carried is omitted (`OMIT`) without blocking others.
  Manager's declaration is the first; its output is unchanged except for one
  added file, the installer qualification module that source-form staging needs.
- **Vendored libraries.** The emitter reads the already-materialized (Main-shaped)
  project, so promotion's existing reference materialization has already placed
  every first-party library the app uses inside the project, with no pointer that
  resolves back to Dev and no second vendoring implementation. Manager keeps its
  declared `first-party-core` group, which is embedded into
  `apps/worktree-manager/src` (the required model above). Every other app keeps
  its libraries as the contained transitive closure of its local path
  `tool.uv.sources`: each library directory is copied unchanged under the same
  relative path (plugin apps already carry vendored `libs/<lib>/` trees that
  reference one another), and the app's `pyproject.toml` is emitted unchanged.
  The closure is validated by the existing contained-source check, which refuses
  links, escapes, editable entries, file URLs and workspace mappings, so a
  relocated `apps/<app>` needs no sibling Dev tree.
  A service whose base dependencies name another application (the pr, dispatch,
  ssh and index services require `agent-pull-requests`, `agent-dispatch`,
  `agent-index` and `fleet-manager`) carries that application's source flat as
  one more contained library at `libs/<project name>`, together with the
  libraries it needs, deduplicated with the app's own copies and given the local
  path sources it requires. Only base dependencies adopt a sibling: an extra the
  app does not select is trimmed as before. The emitter refuses a sibling that is
  not an application project, an ambiguous name, an embedding application, a
  library that differs between the copies, and a base
  dependency reached only through a copied library's extras. Each refusal
  omits only that app (`OMIT`, nonfatal, nothing emitted or bound); a malformed
  vendor pointer in a carried sibling stays a fatal `SKIP`.
  **Scope of this stage.** This is the side-by-side publication step, not the
  embedding step: the contained closure is an interim representation of the same
  already-vendored code, and it does not amend the Required model. Embedding
  every app's libraries in `src` is a named follow-up,
  [#15456](https://github.com/ThomasMichon/copilot-extensions/issues/15456),
  that must land (and be proven per app) before the default flip. Embedding
  through the existing `first-party-core` group reads a per-project dependency
  group, so declaring it for an app also changes that app's legacy standalone
  build; the follow-up therefore derives the embedding at emission time or
  validates the legacy build separately, and this stage leaves legacy output
  untouched.
- **Contents.** `apps/<app>` is the Python application project only: `src`
  (with Manager's embedded libraries), the other apps' contained libraries,
  `pyproject.toml`, `README`/`LICENSE`, `setup.py` and its build helper when the
  source has them, declared packaged assets and the canonical `install.py` with
  its qualification module. Skills, agents, hooks, instructions and other
  plugin payload stay in the legacy `plugins/<x>`.
- **Versions.** The project's package version is unchanged. Promotion binds each
  emitted app to the promoted commit/tree through the existing `SourceIdentity`
  and `runtime_version` owner (`runtime-source.json`), so different promoted
  inputs, and different local-promotion WIP snapshots, get different versions
  without a new version service or any edit to a tracked version field.
- **Frontdoor.** Every app gets the generated `bin/setup.{cmd,ps1,sh}` and its
  per-command slot launchers from `setup_binstubs`/`slot_binstubs`, and its own
  declared Python.
- **Selection (Stage 1).** The existing machine-level opt-in,
  `~/.copilot-extensions/install-footprint` containing `new`, stays the only
  selector; no command option duplicates it. The legacy installers remain the
  default and are not removed. Manager's finite install tool reads that file
  before it plans anything from a promoted tree: a missing, `legacy` or
  unrecognised value refuses, so a machine that never opted in cannot reach the
  source-form path.
- **Consumer.** `worktree-manager-install <Main checkout> --source --stage
  --apply [--app <name>]...` copies each selected `apps/<app>` wholesale into
  `<apps-root>/<app>/versions/<runtime_version>` (the version recorded in its
  `runtime-source.json`) and runs the app's own `bin/setup` frontdoor with
  `--stage`. It reads only `runtime-source.json`, the app's own setup files and
  the same derived-path, size and no-symlink checks that prepared footprints
  get; it never orders dependencies, because a source-form app carries its own
  libraries. Each declaration must be the canonical source identity for that app
  (the same parser the runtime uses), and its package version must match the
  app's own `pyproject.toml`. Staging is idempotent: an existing slot is reused
  only when it still holds every file of the incoming app; an incomplete
  retained slot is refused before its setup runs.
- **Known gap.** The emitted source-form app stages today. Full setup also needs
  the retained Source/profile construction record (`application.json`, wheels
  and the profile lock) that prepared footprints carry, so the source-form
  consumer is stage-only (`--source --apply` without `--stage` is refused) and
  Manager's Stage-1 *activation* of a roster app goes through a prepared
  footprint (see *Activation source*).
- **Release-scope-exact emission.** The bound `runtime-source.json` digest is
  computed before promotion's release-scope projection, so the emitter copies
  only members the reviewed scope releases (no library `tests/`) and refuses to
  bind an app that contains anything outside it. The published bytes therefore
  always recompute to the digest they carry.
- **Activation source.** A source-form `apps/<app>` stages: Manager copies it
  into its slot and runs its own `bin/setup`. Activation still needs the
  retained Source/profile construction record (`application.json`, hash-pinned
  wheels and the profile lock) that prepared footprints carry, and the
  installer's qualification of that record is unchanged. A prepared footprint
  for a roster app is built by `prepare_frozen(..., published_applications=True)`
  from the same promotion that published `apps/<app>`: the slot source is the
  published app itself (verified against its bound identity, then overlaid on
  the project the build reads), not the legacy plugin project. The flag is
  opt-in, applies only to a composed source, and refuses an app that has no
  published `apps/<app>`; without it the build reads the legacy project as
  before.
- **Selector wiring.** The install and update entry points turn that flag on
  from the machine selector, through the one existing reader
  (`application_footprints.install_footprint()`, which shares
  `_require_opt_in`'s file handling): `new` makes Manager's `prepare_footprint`
  command and the harness-onboarding frozen-seed producer pass
  `--published-applications` to `tools/application_footprint.py` /
  `tools/bootstrap_manager_release.py`. A missing file or `legacy` keeps the
  command byte-for-byte unchanged; any other value is an explicit error naming
  the file; harness onboarding reads it before its first effect, so a malformed
  selector aborts before any registration, binding or producer run. A promoted
  tree without a valid `apps/<app>` for an opted-in app
  fails closed (the producer discards its own output, through footprint export
  as well as preparation, and reports when that removal is incomplete; the
  installed root is untouched). The published bytes bind to the *promotion source* commit, so a
  finalized Main checkout adopts them with the binding rewritten to Main's own
  commit/tree under an unchanged content digest (`adopt_published(...,
  bound=False)`), which is what lets the default Main channel self-update an
  opted-in machine. The rebinding is acceptable only because the digest checked
  first covers the complete application: adoption refuses any published content
  the digest skips (generated/cache directories, bytecode, `*.egg-info`,
  `build`/`dist` beside a `pyproject.toml`, a root `snapshot-provenance.json`),
  links, a missing/unparsable identity and a digest mismatch, so a Main-commit
  rebinding with an unchanged digest is the same bytes. Anything else fails
  closed and Main's legacy install is unchanged.
  Cost, compatibility and measurement of this wiring are stated in
  [install-contract](../../../docs/install-contract.md): the producer tools come
  from the same Manager runtime that passes the flag, so version skew yields the
  legacy install or a truthful argument error before any effect.
- **Process ownership.** The installer loads process ownership from a package
  root named `agent-procutil`. A published app that embeds its first-party code
  in `src` (worktree-manager) declares no such package, and the composition
  carries the library without project metadata. The preparation therefore builds
  that root, for its own duration, from the app's embedded `agent_procutil` and
  only when it is byte-identical to the composition's library (the license
  excepted); any difference refuses the preparation.

### Manager orchestrates; app setup realizes a version

Manager owns generic installation selection, dependency ordering, copy/stage,
activation and update. Worktrees is a consumer, not an installation prerequisite
or an updater that Manager must load or repair first. The finite bootstrap can
establish Manager through the same component setup contract without a resident
Manager, Copilot session or working legacy installer.

The bootstrap runs the whole update by invoking the finite orchestration tool
delivered with Manager. Only tools from that Manager installation reconcile
the control/knowledge repository pair's plugin configuration, derive the complete
required application/service closure and build the update roster. A successful
Manager repair followed by delegation back to a Worktrees/project-engine
controller is not this flow. Worktrees is one consumer in the roster.
The orchestration tool composes existing discovery, construction, setup and
lifecycle owners; the bootstrap script does not implement their algorithms.

The bootstrap sets no shims. Exercise each app's own install and invocation
paths with no marketplace, payload-local resolver or plugin-host environment.
Keep materializing a verified source pin distinct from requiring the
marketplace that once delivered the app. A failure at that boundary is an
app fix (Worktrees command publication is the first measured case), not an
invitation to set a compatibility variable or create a wrapper in bootstrap.

Preserve the complete staging barrier; run eligible apps concurrently within
each phase. On full setup, wait only for real dependencies and conflicting
publications. Finish other eligible work, retain individual success receipts
and known failures, distinguish an uncertain start from a confirmed exit,
and report which dependents were blocked. No partial result is suite success.
Manager is the carrier for those vendored tools, keeping bootstrap small rather
than introducing a running-Manager-daemon requirement.
Before obtaining that tooling, the bootstrap resolves the target source/ref
from registered projects and their configuration or the machine-side override,
using the canonical selection rules. Main is not an implicit replacement for
an explicitly resolved target.
The resolution determines which Manager version to install first. Only after
installing that selected Manager does bootstrap invoke its delivered finite
orchestration tool for the complete update.

The operator's proposed footprint is:

```text
<repo>/apps/<app>/
  pyproject.toml
  bin/setup.{ps1,sh,cmd}
  src/

<home>/.copilot-extensions/apps/<app>/
  versions/<version>/         # complete promoted app directory
    state/                   # only disposable, exclusively version-owned data
  state/                     # durable application state
  config/                    # configuration that survives version replacement
  <version-marker>
  bin/setup.{ps1,sh,cmd}       # version-neutral

<home>/.local/bin/
  <app-command>.{ps1,sh,cmd}   # version-neutral
```

The new flow specifically uses this application root rather than installing
new versions into `~/.agent-<app>`. Legacy and new footprints can coexist until
explicit full setup updates the global commands. Copying or staging the new
footprint must leave the old command destination unchanged; neither coexistence
nor activation implies deletion of the old tree or competing writers to its
durable state.

Version code, dependencies and setup inputs remain immutable after construction.
Configuration, secrets, sessions, databases and other state needed across updates
live outside version slots. Exclusively version-owned disposable disk caches,
temporary databases and similar execution state may use
`versions/<version>/state/`, not arbitrary files mixed into code. Losing that
directory must not lose user data or prevent update/recovery. It is not shared
between versions or a migration source required by a successor. Existing live
process/retention custody still prevents premature slot deletion.

The long-term repository layout is separate from application installation:

```text
<home>/.copilot-extensions/repos/<repo>/
  worktrees/
  config.yaml
```

This reuses the marketplace-cell hierarchy's organizational shape, not its
plugin identity or mutable-state selection. Capture the target now; moving
existing repositories/configuration is not required by the Manager reference
and needs its own owner-scoped migration.

Slot-local `setup --stage` internally uses PATH `uv` with the project's
declared Python. It prepares the candidate without updating the version marker
or neutral app/global redirects. It also leaves live services, registrations
and mutable active configuration unchanged.

Full slot-local setup performs the app's required setup/readiness and commits
the current version plus matching version-neutral app/global redirects.
Preserve [successful V2 startup as the roll-forward commit point](inception-transcript.md#successful-v2-startup-owns-roll-forward):
a pointer write alone is not service readiness, and an outgoing V1 cannot
reverse a committed incoming generation. Preserve the existing
[authoritative replacement](../../../visions/installer/README.md#authoritative-runtime-replacement)
and [foreground/service lifetime](update-service-lifetimes.md) contracts.

### Embedded libraries and shared IPC components are different edges

Promotion embeds code intended to execute in a consumer process. A separately
installed shared runtime component, such as SSH Manager, is instead its own
app/library installation with its own version and setup. Its implementation
is not vendored into or imported by consumers; consumers invoke the provider's
version-neutral binstubs and communicate only through IPC.

Manager resolves the declared install dependency graph and installs/stages each
required provider before a consumer's full setup. If that setup invokes the
provider, a compatible provider must also be selected and ready: staging alone
does not publish a neutral command or start a service. Do not work around this
by importing its code or reaching directly into its private version/venv.
Existing compatible providers can satisfy readiness without unnecessary restart.

## Pinned checkout staging

The checkout is the source of truth for first-party code and payloads. Matching
published wheels are build outputs of that source, not a second version
selector. An adopter-specific distribution archive is not an input. Record the
requested ref and resolved commit independently: repeating `--stage` uses the
pin, even if a branch or tag moved. Advancing is a distinct operation; stage
the new version alongside the old one.

> The Bootstrapper should always accept an override build via env var, just as it can accept an alternate repo or random source folder as an override via env var, too.

Resolve invocation overrides before installing Manager, including on an
already-pinned install. A local folder need not be a registered checkout;
freeze the caller-selected input before using it. A selected build must match
that source. Exercise the effective Manager version and wheel selection for a
non-default build with both repository and directory inputs. Missing or
incompatible overrides fail without selecting a default build, editing the
adopter's config, or activating the staged installation. Preserve the existing
transport-only meaning of `WORKTREE_MANAGER_BOOTSTRAP_REPO` and
`WORKTREE_MANAGER_BOOTSTRAP_REF`.

> If the bootstrapper is run against a commit which happens to be already-installed but no longer current, ideally it can validate those builds are still there, then re-stage and re-setup the existing builds, taking back over from whatever was active.

With B current, explicitly select previously installed A. Check each retained
slot against A's requested build/profile and existing setup readiness checks.
Reuse complete slots and UV environments; do not download or rebuild healthy
ones solely because B is current. A missing or damaged slot goes through normal
construction/repair from A's inputs before it can count as staged. `--stage A`
must leave B current. Full setup of the complete compatible A roster runs its
normal setup/cutover, verifies A's readiness and current commands, and retains
B's slot. Selecting older code does not restore an older copy of user data.

### Acceptance sequence _(agent-recommended)_

1. Select the ref before selecting Manager. Cover Main, a branch, a commit and
   an annotated tag, including a moved ref, unknown ref and machine override.
   Missing/conflicting inputs or unavailable matching wheels must not fall
   back to a floating revision or another installation.
2. From a cold isolated root with no Worktrees install, populate Manager's
   version slot, complete its UV environment from the admitted wheel closure
   and invoke its finite roster tool. Verify the selected commit, distribution
   versions, wheel identities and physical interpreter prefix.
3. Use the same entry to stage the required roster from a repository pair,
   including dependency edges and plugins without apps. Keep staged Dispatch
   tasks and Worktrees status apart from live stores; do not copy, initialize
   or migrate live data. Include failure partway through and a repeat.
4. Rehearse two actual Main promotions with the new bootstrap. Retain both
   slots, show that the first pin stays put until advanced and verify that
   staging publishes no live pointers/launchers or services. Record each
   SHA, artifact selection and outcome; a missing publication is not a pass.
5. Continue through the extracted-app inventory. Qualify the marketplace
   pointer switch only after the remaining checks pass. Runtime-state
   migration is separate from both staging and that switch.

## Receiving sequence _(agent-recommended)_

1. Review and merge this direction before app refactoring. Reconcile current
   promotion/installer/application owners and live overlapping PRs.
2. Move the finite generic installation orchestration under Manager, reusing
   canonical copy, execution and activation mechanics. Remove Worktrees as its
   bootstrap/management dependency; do not merely wrap the old installer.
3. Define the complete promoted app contract: authoritative project/Python/lock
   inputs, neutral command identity, setup and wheel convention, and separately
   declared IPC dependencies. Reuse existing version/source identities.
4. Produce equivalent footprints from Main, pinned Dev and explicit frozen WIP
   with the same promotion implementation. Keep local version assignment in
   generated outputs, not the mutable source tree or a public release.
5. Qualify Worktree Manager's real install and update through this path
   exclusively, reconciling its existing source owners. Include its actual dependencies
   and lifecycle; a CLI-only result does not qualify service/IPC behavior.
6. Alongside step 5, use the app manifest to qualify every remaining command
   and expected service role through bounded, owner-scoped slices. First
   cover independent startup across apps, then default recovery. Do not wait
   for Manager handoff or start portfolio-wide migration before those breadth
   gates pass. Keep historical evidence at its tested revision and scope.
7. Retire Main's root `worktree-manager/` dev-source copy in stages (#14501).
   `apps/worktree-manager` is the new-flow footprint, not a drop-in payload for
   the legacy entry: legacy `bootstrap.ps1`/`.sh` runs
   `scripts/runtime_install.py` from root `worktree-manager/` and needs its
   `libs/` siblings, `packaged-assets.json`, `bootstrap_inputs.py`/
   `bootstrap_update.py` and `bootstrap-uv.ps1`, which the app footprint does
   not carry. Path swaps are therefore not a conversion.
   - **Stage 0, inventory.** Record every reader of `main:worktree-manager/`:
     the bootstrap scripts, `tools/recover_source.py`, the Update Driver source
     selection, and consuming-harness bootstrap, update and clean-room
     readers. Adopters keep their own reader mapping. Ambiguous readers stay
     listed until an owner confirms them.
   - **Stage 1, opt-in.** Give each reader an explicit app-footprint selection
     that installs from `apps/worktree-manager` through Manager-owned setup,
     qualified by steps 4-5. The legacy root stays the default.
   - **Stage 2, default.** Flip the default only after the acceptance sequence
     and two rehearsed Main promotions pass. The legacy path stays readable.
   - **Stage 3, retirement.** Stop promoting root `worktree-manager/` only
     after the fleet's shipped updaters, recovery and harness bootstraps no
     longer read it. Older updaters that fetch Main must keep a usable root
     until then; removal is its own reviewed release-scope change.

Implementation choices, not extra operator requirements: reuse `uv.lock`,
`.python-version`, a slot-local physical `.venv` and the existing completion
record; prefer a simple shell-readable selection marker; generate thin
setup/application shims rather than hand-maintain copies. Manager invokes the
incoming slot's setup directly, not the neutral setup that still selects V1.
Keep durable configuration/data/cache outside immutable version code; confine
exclusively version-owned disposable state to the slot's `state/`. Preserve
existing installation identity, package/feed policy and process custody.

## Validation and completion _(agent-recommended)_

- [x] Initial request capture and governing visions cleared normal review in
  #12908; #12905 remains open for implementation, not closed by that capture.
- [x] Subsequent Manager reference/layout/state amendments cleared normal review
  before runtime realization in #12923.
- [ ] Main and local pinned-Dev/WIP promotion produce complete copyable app
  directories with correct vendored imports and distinguishable local versions.
  Source files remain unchanged; local outputs do not claim public release.
- [ ] With Worktrees absent or unusable, Manager can install/update the exemplar
  from a footprint without calling or importing Worktrees installation code.
- [ ] A source-concealed copied app stages using PATH uv and declared Python;
  no system-Python discovery, escaped source dependency or copied venv is needed.
- [ ] Staging and repeated staging preserve exact active pointers, neutral
  commands, configuration, registrations and service ownership.
- [ ] Legacy and new-root fixtures coexist before activation; staging preserves
  exact legacy global-command routing and full setup explicitly selects the
  new installation without deleting the old footprint.
- [ ] Runtime writes remain outside version code/setup inputs. Durable state
  and configuration survive replacement; slot-local disposable state is
  exclusively version-owned beneath `state/`, unshared and unnecessary to a
  successor or supported recovery. Retiring a slot respects live ownership.
- [ ] Required IPC providers stage before consumer full setup and are selected/
  ready before neutral invocation. Missing, incompatible or cyclic dependencies
  are explicit outcomes. Consumer code never imports provider implementation
  or uses its private slot as an alternate invocation path.
- [ ] Full V1 install, V2 staging, V2 activation, repeat, failure/recovery and
  supported reverse selection preserve state, exact command routing and actual
  service readiness where applicable. No legacy-installer fallback is exercised.
- [ ] Setup and every declared command preserve arguments/exit codes across
  supported shells. Native platform, OS-policy, caller-loss, service-retention
  and launch-performance controls remain with their existing owners/lanes.
- [ ] Source, release and authorized installed evidence remain separate.
  Completing one exemplar does not mark the portfolio or parent effort Done,
  authorize a fleet rollout or release another owner's obligation.
- [ ] **Promoted-footprint install-source contract (2026-12-09 amendment):**
  validate that bootstrap, Manager update and repository suite declarations
  refuse raw source footprints (`dev`/PR branches/worktrees) fail-closed;
  verify that a machine-local promoted-footprint folder override (or registered
  repo name) installs from that local folder using its locally-produced wheels
  without hitting GitHub Releases, while an unoverridden machine checks out the
  remote promoted ref and pulls pre-built GitHub Release wheels; verify atomic
  snapshot swaps into the target local folder and unchanged/advancing-cycle
  updates when the machine owner refreshes it from a `dev` checkout.

### Committed test strategy _(operator-adopted)_

The [operator adopted](inception-transcript.md#committed-test-strategy) this
plan after every roster app was converted and side-by-side publication merged.
The conversion's proof lived in scratch runners and hand-run batches, so
review twice found it covered older commits and onboarding was only emulated.
Each tier below becomes a committed, repeatable lane that runs against the
exact bytes promotion ships. One command serves local and CI runs.

Routing follows the [test portfolio discipline](../../../CONTRIBUTING.md#test-portfolio-discipline):
required pull-request CI and promotion stay unit-only. Multi-process,
installer and service lanes are non-required specialized workflows gated by
changed paths, or scheduled and manually dispatched qualification. None is a
promotion or publication prerequisite. Scheduled runs target the current Main
(the exact promoted `apps/` bytes); manual dispatch may name a candidate
revision.

Starting facts: hosted `windows-latest` native workflows already exist
(`worktrees-roster-native`, `bootstrap-update-native-acceptance`);
`validate-and-promote` freezes one candidate but only qualifies the installed
Manager, not the roster from `apps/<app>`; the
`~/.copilot-extensions/install-footprint` selector is profile-wide, not per app.

- [x] **T0, contract units on every PR.** Selector parsing (`new`, `legacy`,
  absent, malformed, symlink or reparse point, line endings). Every published
  app file is covered by its recorded digest; a mismatch or uncovered file
  refuses installation. Composed `plugins/` stays byte-identical to the
  previous output except for intended changes. A static cross-check proves
  every declared lifecycle step has an implemented receiver; it would have
  caught the earlier `agent-index`, `agent-chat-service` and
  `agent-pull-requests-service` gaps. The real-roster receiver scan runs as
  the `check-lifecycle-receivers.py` source guard on every PR. It accepts an
  explicit allowlist of the registration shapes used in-tree and fails closed
  on any other shape rather than modelling Python binding. Its synthetic
  negatives, the digest refusals (one assembly hash per app, so "uncovered"
  means content outside that hash) and the `plugins/` identity are units.
  _Merged: selector parity in #15635; digest coverage, `plugins/` identity
  and the receiver guard in #15665._
- [x] **T1, committed per-app conformance harness.** Promote the scratch
  runner to `tools/footprint_conformance.py --app <app> --tree <composed>`:
  stage, activate, start, health, an idempotent second start that reuses the
  running process, stop, settled cleanup receipts, then no residual processes,
  listeners or files. An isolation guard overrides the profile roots and
  fails when the real profile's `~/.copilot-extensions`, binstubs, scheduled
  tasks or login items change. Redirected roots do not isolate lifecycle IPC
  ([shared-host command safety](../../../docs/testing/the-turn-key-runner.md#shared-host-command-safety)):
  a start or stop can reach an existing service through a global endpoint
  without changing any watched file. Lifecycle calls therefore use
  fixture-private endpoints, and the harness records pre-existing service
  identities and proves they survive. An app whose private routing cannot be
  proved runs its lifecycle steps only inside a disposable OS boundary (a
  hosted runner or container); elsewhere it is reported as skipped, not
  passed. A non-required, path-filtered PR workflow runs the affected apps on
  Windows and Linux. A scheduled and manually dispatched workflow runs the
  full roster, sharded per app.
  _Merged: harness and `footprint-conformance.yml` in #15645. In #15685,
  disposable GitHub-hosted runners build with the seasoned public toolchain
  (managed machines stay governed and fail closed), and hosted Windows and
  Linux lifecycle passes for worktree-manager and budget-guidance. Local-run
  findings: #15671, #15672, #15674, #15675, #15676._
- [x] **T2, update and transition matrix (scheduled and manual).** Version A
  is the previous Main `apps/` tree and B is the current Main or a dispatched
  candidate, so no unreleased package is fetched. Cover A->B->A for one
  resident daemon, one service and one command-only app; legacy->new->legacy
  on one profile while legacy runs, with no duplicate daemon; and a second
  transition while the first still retires.
  Each case holds a subscriber across staging so idle shutdown cannot cause a
  false failure.
  _Merged: `tools/footprint_transition.py` and `footprint-transition.yml` in
  #15682. In #15695, hosted runners use the T1 toolchain path: A->B->A passed
  on hosted Windows and Linux for worktree-manager and budget-guidance, plus
  the overlapping transition. Scheduled `--main` runs stay neutral until a
  later promotion re-releases the A side with that toolchain option. A
  Windows cleanup race in overlap is #15704. Local isolated runs also passed
  A->B->A for agent-dispatch-service. Legacy->new->legacy for
  worktree-manager reports #15681 (two daemons after legacy->new) as a
  visible known defect, which stays open._
- [x] **T3, real cold bootstrap.** Run `install/new-footprint/bootstrap.ps1`
  and `bootstrap.sh` end to end on a fresh hosted runner and empty profile:
  refusal without opt-in, explicit opt-in, then a converging rerun. This
  replaces the emulated onboarding step. Bootstrap has no local-release
  source, so the lane qualifies the checked-out bootstrap entry and driver
  against the published Manager release; candidate Manager bytes stay with
  T1 and T2.
  _Merged: `new-footprint-bootstrap-acceptance.yml` in #15638 (prerequisites
  #15647, #15651); cold Windows and Linux lanes passed on the merged head.
  Follow-up: #15666._
- [x] **T4, real-machine dogfood (operator-directed).** Opt one operator-selected
  machine in, drill rollback to legacy with the legacy installation intact,
  then soak. Reserve the machine through its current owner first. The
  operator directed T4 and a fleet migration; the plan and status live in
  [Real-machine migration](#real-machine-migration-operator-directed).
  _Dogfood verified on the primary Windows host (2026-12-11): `footprint migrate`
  applied, rolled back to legacy, re-applied, and soaked for 14+ hours on
  `selector=new` without stopping the active Copilot session or SSH service;
  end-to-end `worktree-manager update --detach --json` exited `0` against
  promoted `main` (`7205323422b0`, `worktree-manager 0.12.5-dev1`,
  `agent-worktrees 1.38.6-dev1`), updating all 13 non-SSH applications under
  `~/.copilot-extensions/apps/` while keeping `agent-ssh` on legacy. Repeatable
  operator runbook merged in #16170 (`docs/footprint-migration.md`). Fleet
  migration remains in progress._

Cross-cutting: diagnose the undiagnosed Windows-local failures before local
runs are trusted (`test_promotion_unit_checkout_bytes`,
`test_runtime_application_binstubs`, `test_windows_cutover_identity`, Manager
`test_registered_checkout_readback`); keep known flakes in #15497, #15498 and
#11175 with no blind reruns. Pin each test's process tree by identity, start
helpers without console windows, keep real exit status and honor the test
containment that ends unowned daemons. Three apps took 776-1,055 s per sample,
so only the scheduled or manually dispatched lane runs the full roster.

Default-flip exit criteria _(proposal; the flip stays an operator decision)_:
T1-T3 pass on scheduled runs against several consecutive promoted Main
revisions on Windows and Linux; the T4 soak finishes with no rollback;
rollback to legacy is proven on a real machine; no conversion issue remains
open.

### Real-machine migration _(operator-directed)_

The operator [directed](inception-transcript.md#real-machine-migration) T4 on
their primary machine, then a careful fleet migration, and allowed every
operation except SSH to be suspended while it runs. The migration should also
become a repeatable step of the normal process, not a one-off.

Starting facts, observed on the legacy-only dogfood machine:

- There is no selector. Each app runs from its legacy root `~/.<app>`, which
  holds both version slots and durable state at its top level (session and
  task databases, configuration, registries). The suite directory already
  holds legacy per-project worktree state and the update driver.
- Commands reach runtimes through two routes: legacy global launchers in the
  user command directory, and the installed plugin payload launchers that
  session command catalogs name. Neither reads the selector, so opting in
  through full setup alone would run both footprints at once.
- On the new side each app's root is `apps/<app>`, bound through its declared
  root variable. App code keeps the same root-relative layout, except
  agent-worktrees, whose registry moves to `<suite>/registry` and project state
  to `<suite>/repos/<project>`. Nothing carries legacy state into those roots,
  so a newly activated app would start empty.
- New-side roots reject reparse points, so a junction cannot share state.
- Two records share `~/.copilot-extensions/maintenance.json`: the
  [install-contract sidecar](../../../docs/install-contract.md#maintenance-contract)
  and the conduct-guidance standby notice (`version`, `status`,
  `ownerSessionId`, `summary`, `startedAt`). The sidecar parser accepts
  version 1 and ignores unknown fields, so one combined record serves both.
- #15681: activating the new Manager over a running legacy Manager leaves
  two daemons. The legacy daemon hosts the operator's sessions, including the
  one that performs the migration.

Principle _(agent-recommended)_: one copy of the data is authoritative at a
time, with one writer. Every step is journaled and reversible, and the legacy
installation stays intact until the soak ends.

Sequence, as a Manager-owned `footprint migrate` with `--plan`, `--apply` and
`--rollback` _(agent-recommended)_:

1. **Plan (read-only).** Report the selector, staged versions, running legacy
   services and hosted sessions, and the per-app state map: durable files
   under each legacy root, excluding version slots, `current-version`,
   caches, logs and run files. For agent-worktrees the map also covers state
   outside its app root: the shared registries (mapped to `<suite>/registry`)
   and each registered project's resolved legacy state root (its
   `config.project_dir()`, such as `~/.<project>`, mapped to
   `<suite>/repos/<project>`), with its configuration and worktree records.
   Refuse when a target root already holds state this migration did not
   write.
2. **Enter maintenance** with one combined record: a token for the
   migration's own management commands and a standby notice for other
   sessions. SSH carriers and their services are never quiesced.
3. **Stage** every app into `apps/` (the new-footprint bootstrap's staging).
4. **Quiesce** legacy services except SSH. The legacy Manager daemon retires
   the way an in-footprint version change retires the outgoing daemon, so
   hosted sessions keep running (#15681).
5. **Drain writers.** Stopping services does not stop CLI commands already
   holding app state: Worktrees' `run` keeps its owner state across its child
   process and saves it afterward, and a standby notice cannot pause an
   in-flight command. _(agent-recommended revision: a process scan instead
   of per-app writer leases.)_ Apply waits a bounded time
   (`--drain-timeout`, default 120 seconds) until no process has its
   executable or command line under a legacy root being migrated (under the
   new roots, for rollback). App commands run an interpreter from a version
   slot under their root, so the scan needs no cooperation from app code and
   also sees commands that started before the migration. It excludes, and
   reports, the migration's own descendants, the launcher that started it,
   the SSH carriers, terminal-multiplexer session hosts under an app root,
   and the outgoing Manager daemon, which the switch retires. Any other
   ancestor under a migrated root, such as an `agent-worktrees run` that
   saves its owner record after its child exits, is a writer that cannot
   exit while migrate runs, so the plan refuses (`hosted-by-state-writer`)
   and the operator runs migrate outside it. A parent link counts only when
   the parent started no later than the child, so a reused process ID never
   hides a live writer as part of the migration's own tree. A process that
   outlives the wait, such as a `run` hosting a long child, makes apply stop
   before copying and report it (pid, executable, command line); apply then
   resumes what it quiesced and releases maintenance, with nothing changed.
   Separately, while the install-contract marker
   `~/.copilot-extensions/maintenance` exists (a completion notice left in
   `maintenance.json` after release does not count), launchers should refuse
   to start state-changing commands (read-only commands still run), so no new
   writer starts during the wait.
   _(agent-recommended revision:)_ Hosted Copilot sessions and their launch
   chain (multiplexer server, pane and launch-command shells, session host,
   the Copilot CLI, matched by the program its command line runs, since a
   self-updated CLI runs from a renamed image, and never by a launcher path
   that only appears among its arguments) are not holders: they follow
   the move (below). Before the drain, apply raises a write fence that
   holds live hook and CLI writers until the migration ends; a writer
   parked at the fence registers itself for that migration and its own
   process incarnation and is not counted.
6. **Copy** durable state legacy to new: an online backup for each database
   and a hash for each file, with every pair recorded in a journal under the
   suite root. Legacy files stay in place, unchanged. Details
   _(agent-recommended)_:
   - SQLite files, detected by their `SQLite format 3` header, copy through
     the online backup API from a read-only connection, which includes
     pages a crash left in the source's write-ahead log; other files copy
     byte for byte. Each source is hashed before and after its copy and the
     copy refuses if it changed; each target is staged in a private file,
     given the source's permission bits, then renamed. Created directories
     take their source directory's mode, so `0600`/`0700` secrets stay
     private in both directions.
   - A replaced database's own `-wal`, `-shm` and `-journal` files are moved
     into the journal directory before the rename, so stale log pages can
     never replay over the new copy and remain recoverable.
   - The journal is
     `<suite>/footprint-migration/<migration-id>/journal.json`, written
     privately. It records each pair (source, target, kind, SHA-256 before
     and after), anything moved aside, and skipped links. A `receipt.json`
     sits beside it.
   - Excluded as non-state: version slots, `current-version`,
     `last-known-good`, launcher and script directories, the psmux host,
     caches, logs, run, pid, lock, token and temporary files, backups,
     SQLite `-wal`, `-shm` and `-journal` sidecars (the backup already holds
     committed pages), virtual environments, installer lease directories and
     the generated per-session registries (`status-monitor*.d`). Other
     drop-in directories, such as agent-bridge's `providers.d` and
     agent-worktrees' `config.d`, are durable configuration and move.
     Installer-owned runtime scaffolding (`snapshots/`, launch scripts) is
     excluded from application roots only; project roots move whole.
   - Mappings cover every app and every project named by either footprint's
     registry or present under `<suite>/repos`, even when the legacy
     destination does not exist yet, so state first created on the new side
     is checked and can roll back.
   - A destination root, or any directory above it, that is a symlink or
     junction refuses the plan (`destination-indirect`), as do linked legacy
     app and project roots (`legacy-root-indirect`,
     `project-root-indirect`). Links nested inside a root are never followed
     and are listed in the plan. A directory that cannot be read refuses
     (`state-scan-failed`) rather than reading as empty.
   - The Manager daemon's own files (mux mapping and routing, picker
     sessions, update check) are not copied; the incoming daemon writes its
     own. agent-worktrees' `accounts.yaml` stays in place, because both
     footprints read it there.
   - A target-root state file that no earlier journal of this migration
     recorded, as source or target, is foreign state and refuses the plan.
     On a re-apply, a new-side file an earlier journal recorded but legacy
     no longer has (deleted on legacy since the rollback) is moved into the
     journal's `quarantine/` directory instead of surviving the switch.
7. **Switch.** Verify the copy against the journal first, then write the
   selector `new`, run each app's full setup (global
   launchers and services) except the SSH carriers, and route both legacy
   launcher kinds to the new root while the selector is `new`. The SSH
   carriers (`agent-ssh` and `agent-ssh-service`) keep their legacy
   installation, launchers and running service through apply, soak and
   rollback: the managed receiver refuses to take over a native-relay
   configuration (`native-relay-transfer-unsupported`), so activating the new
   service would drop relay-backed connectivity. The selector records them as
   a protected-connectivity exception that update and the launchers honor.
   They move only through their own qualified non-disruptive path, validated
   in both directions with a held SSH stream and a fresh connection.
   _(agent-recommended:)_ Once the switch has started the incoming services,
   a later failure never resumes the outgoing ones, which would leave two
   writer sets. A failed verify first runs the compensating switch back;
   only when that succeeds are the selector restored and the outgoing
   services resumed. If compensation fails, the journal stays `switched`
   with the error and nothing is resumed.
8. **Verify** each app's status and the session command catalog against the
   new roots, release maintenance and write a receipt.

Releasing maintenance removes the install-contract marker but does not delete
`maintenance.json`, because standby sessions treat a missing notice as no
change and stay paused. Release rewrites it as the matching completion notice
(`status: complete` with the same `ownerSessionId` and `startedAt`) after both
apply and rollback, and the next entry into maintenance overwrites it.
_(agent-recommended:)_ The enriched record and the notice are written as
private (`0600`) files. Release runs whenever a token was acquired, including
when enriching the record fails. The notice is published only if no other
owner entered in the meantime: if the marker is back, or the notice cannot be
created exclusively, the new owner's record is left alone and the result
reports `skipped-new-owner`.

Rollback reverses steps 7 and 6: enter maintenance, quiesce new services,
drain writers in the new footprint as in step 5, copy changed durable
state back by the journal (so work done during the soak is kept), restore the
selector and legacy launchers, and restart legacy services. The SSH carriers
never left legacy, so rollback leaves them running. Removing the new roots is
a separate cleanup after the soak. _(agent-recommended detail:)_ "Changed"
means a target whose hash differs from the journal's post-copy hash, or a
database whose write-ahead log holds pages. Files created under mapped state
directories since apply also copy back; files the apply found already present
on the new side do not. A file deleted on the new side is reported, never
deleted from legacy. Rollback writes its own journal naming the migration it
reverts, so a later apply accounts for both and the round trip repeats.

Lifecycle admission _(agent-recommended revision, #15927)_: every gated
launcher refuses invocations during user maintenance, including the
migration's own stop and start verbs, which is how the first real apply
failed. Each verb's child environment carries the migration's maintenance
token in `COPILOT_EXTENSIONS_MAINTENANCE_TOKEN`. The token is never on a
command line or in a log, and an inherited value is replaced or removed.
The shared installation-context resolution, in its Python and shell
implementations and every vendored copy, admits a call only when the
maintenance is active and the value exactly matches the live sidecar's
token. Everything else stays refused for the whole window. This was chosen
over two alternatives:

- An ungated path would duplicate the gate's footprint selection.
- Ordering maintenance around the verbs would open the window while the
  post-switch starts still run under it.

A gate older than this admission would still refuse, so two checks happen
before maintenance is entered:

- The plan refuses (`maintenance-admission-unsupported`) when an installed
  gate under an app's root or its payload lacks the admission. Update the
  legacy applications before applying.
- Stage refuses a footprint (files or wheel members) whose gates lack it, so
  `--ref` must include the fix.

Daemons that a start verb launches inherit the token. Admission re-reads the
active sidecar, so the token admits nothing after release.

Step receivers _(agent-recommended revision)_: stage, quiesce, switch,
unswitch, keep, resume and verify stay injectable hooks; the real ones call
the Manager's own entry points.

- **Stage** acquires the Manager's configured source and ref (or `--source`,
  `--ref`) and prepares the footprint with the same producer that update
  uses, under the migration journal, while the migration holds maintenance;
  `--footprint` stages an already prepared one (a dogfood before promotion).
  It stages each legacy-installed application, plus the apps that share a
  staged app's root, through `application_footprints.install(stage=True)`.
  The plan refuses when the footprint does not publish an installed
  application (`stage-apps-missing`, which would leave it writing legacy
  roots), would stage an SSH carrier, or when git, the preparer or the setup
  shell is missing.
- **Quiesce** stops each running service holder through its global launcher's
  lifecycle verb, in reverse start order: `agent-dispatch _stop-coordinator`,
  `agent-index stop`, `agent-vault stop` (exit 1, already stopped, is
  accepted). _(agent-recommended revision, #15927:)_ A vault service started
  with `--configuration-root <root>` starts again as `agent-vault
  --configuration-root <root> start`; a native default owner, or a command
  line naming no root, starts plainly. Only services whose stop ran (or whose
  stop failed with an unknown outcome) are restarted by resume or keep, and
  a failed quiesce records them as `stopped` and `uncertain`.
  _(agent-recommended revision: the status monitor is retired, not
  waited for.)_ The Worktrees status monitor has no stop verb, so quiesce asks
  a monitor whose `status-monitor-routing` record names its exact process
  identity to shut down through its token-authenticated control surface. One
  still running after a 150-second grace, or one no record names, is
  terminated through a handle bound to that recorded identity, never by PID
  alone; without an identity (macOS) nothing is signalled and the drain
  waits. The switch starts the selected footprint's monitor
  (`status-monitor-restart`). Nothing else is force-killed. Every other
  holder is an operator step the drain waits for, named in the plan and the
  receipt:

  | Holder | What ends it |
  | --- | --- |
  | `picker` and its `picker-streamer` | close the Picker window |
  | `bridge-daemon` | before `--apply`, end the bridge sessions, then `agent-bridge service stop`; migrate does not run it, because it ends every hosted bridge session, and Bridge commands are refused during the window, so a daemon still running stops the drain before the copy |
  | `bridge-carrier` | ends with its bridge session |
  | `dispatch-supervisor` | stop its scheduled task or service, start it afterward |

  _(agent-recommended revision, operator steer "don't stop active
  sessions":)_ Hosted sessions are no longer holders, so the plan no longer
  asks the operator to exit them; the plan lists them (`hosted-session`) and
  any parked at the fence (`fence-waiting`) for information.

  The bridge daemon names no root on its command line, so it is attributed
  to a footprint through the pid and port-lock records in its root. On
  Windows an Index daemon can run from a shared base interpreter the same
  way, so it is attributed through the PIDs in its root's `active.json`
  (active and previous) and `run/endpoint.json`.
- **Switch** first snapshots every global launcher the staged applications
  publish (all suffix variants) into the journal's `launchers/`, then
  activates the staged applications (`install(stage=False)`, which runs each
  slot's setup and, since #15732, retires the outgoing Manager daemon once
  the incoming one serves), then starts the stopped services through the new
  launchers. Rollback restores the launcher snapshot the applied migration
  recorded (on POSIX each file's mode as well, even when its bytes already
  match, and verification compares the mode), runs
  `worktree-manager mux-daemon ensure` through the restored
  launcher, retires the app-footprint daemon (`retire_outgoing`) and starts
  the services. The legacy `runtime_install.py` is not needed: restoring the
  launchers is the legacy route back, and it is absent on the dogfood
  machine. Verbs and setup run with the hosting session's pinned roots and
  interpreter removed, together with the runtime locations installation-bound
  callers pin (routing, run, socket, pipe, PID, log and task names, such as
  `AGENT_DISPATCH_ROUTING_DIR`/`_RUN_DIR`); operator data-directory overrides
  stay. They log to the journal's `services.log`.
- **Unswitch** stops what the switch started, plus any incoming service found
  running, since activation can start services itself. A stop
  acknowledgement does not prove the writer exited (Dispatch acknowledges
  before its server exits), so unswitch then drains the incoming roots with
  the drain timeout; a writer still running fails compensation and **Keep**
  takes over. When activation had
  begun, it then restores the outgoing launchers while the incoming footprint
  is still selected, so a failed restore lands in the compensation-failure
  path (the incoming selection is kept, its launchers are put back and
  **Keep** starts its services) instead of leaving the outgoing selection
  routed through incoming launchers. After the selector switches back, the
  Manager daemon is handed back under the outgoing selection, since
  `retire_outgoing` acts only for the selected footprint; a failed hand-back
  is journaled (`handoffError`) and named in the receipt. **Resume** then only
  restarts what quiesce stopped. **Keep** (switch committed, outgoing not
  resumed) starts the stopped services through the incoming launchers. Every
  start is attempted for every service; the failures are reported together.
  A failed comparison of the incoming state after the launchers are restored
  also keeps the incoming selection. A failed selector switch back is read
  back: still incoming keeps, already outgoing resumes, and an unreadable or
  unknown selection fails closed (`uncertain`): services stay stopped,
  maintenance stays held, the journal records the roster, and the result and
  receipt give the exact recovery steps. When keep
  leaves services stopped, its journal records them (`restart`) and the
  advised rollback starts them too; if that rollback must keep the legacy
  footprint in turn, the roster stays in its keep start list and its own
  journal, and the advised re-apply starts what it still owes. A stop that
  fails or raises keeps the stops already confirmed in the receipt.
- **Detached runner.** Quiesce restarts services the invoking session may be
  using, and a state-writing host of the invoker (such as `agent-worktrees
  run`) holds migrated state until it exits.
  `--apply --detach` (or `--rollback --detach`) runs the plan's checks in
  the invoker, ignoring only its own `hosted-by-state-writer` refusal, then
  starts the same command as a durable detached runner (a resident
  `spawn_daemon` launch admitted as `worktree-manager-footprint-migrate`:
  the Windows WMI launch, `setsid` on POSIX, so a caller's tree kill or outer
  Job does not end it) with the hosting session's roots
  removed. The runner waits for its invoker to exit, migrates, and writes
  `progress.log`, `state.json` and `receipt.json` under
  `<suite>/footprint-migration/runner/` (an earlier run's files move to
  `runner/history/`). The receipt records the selector read after the run and
  names what was stopped and started, the operator steps the drain waited
  for, notes such as the vault restarting locked, and the command that goes
  back. Its advice is derived from the recorded steps and that selector (an
  unreleased maintenance record, a failed restart and a completed migration
  whose release failed are each reported as such; so is a drain timeout whose
  restart failed, which leaves the services down). A progress-log write
  failure disables the sink and is reported (`progressError`); it never
  stops recovery. `--status` reads it. The
  runner's PID is recorded with its start time at spawn, so a reused PID never
  reads as a live runner. A second `--detach` refuses while a runner is alive.
  A launch whose child may survive a failed spawn cleanup is reported as
  `launch-uncertain`, keeping its run ID and PID, and blocks another launch
  until that runner is gone. When the failed spawn never learned the child's
  PID, the reservation outlives the invoker: the child records its own
  identity under the launch lock, or the operator runs `--settle-launch`,
  which refuses while a process carrying the run ID or the recorded runner
  still runs and withdraws the run ID, so a late child migrates nothing.

Live sessions follow the move _(agent-recommended revision, operator steer
"don't stop active sessions"; supersedes stopping and relaunching hosted
sessions)_. A hosted session keeps the environment it launched with: its
hooks call `~/.agent-worktrees/bin/resolve-runtime.{ps1,sh}` by path, and it
inherits roots (`AGENT_RT_ROOT`, `WORKTREE_MANAGER_ROOT`) and the Manager
engine argv. Version slots are excluded from the copy and legacy is only
read, so pinned code can stay where it is; what has to move is which state
roots that code writes. Instead of ending sessions, the migration moves the
entry points they call:

- **Forward.** After quiesce, apply replaces the legacy agent-worktrees
  resolvers (`bin/resolve-runtime.ps1` and `.sh`) with the staged
  footprint's follow-aware copies and journals the originals and both hashes
  (`forwarding.json`). The forwarded resolvers stay after the apply.
  Rollback, and an apply that ends before its switch, restore the
  originals, refusing to overwrite a file whose hash changed after it was
  forwarded; a problem is reported by verify.
- **Fence.** Before the drain, apply writes
  `<suite>/footprint-migration/fence` (owner PID, expiry, migration ID).
  While the owner lives and the fence has not expired, a follow-aware
  resolver waits up to 60 seconds and a hook up to 5 (a hook runs inline in
  the session's tool call, so it skips its bookkeeping rather than stall
  it). Each waiter registers under `fence-waiters/<pid>` with the fence's
  migration ID and its own start time, so the drain excuses only that
  incarnation while that migration's fence is up, never a reused PID or a
  stale registration. A caller still fenced after its wait resolves nothing
  for that call rather than write a side the copy already read or a
  selection still being verified. _(Agent-recommended revisions from
  review:)_ a fenced resolver returns a distinct result, so the CLI front
  doors (`bin/agent-worktrees`, the payload launcher) exit 75 rather than
  provision or fall back to a `PATH` interpreter, and managed-session
  lookup finds no interpreter for that call. _(Agent-recommended revision,
  #15943:)_ the forward plan refuses (`front-door-not-fence-aware`) unless
  every installed AW door honors the fence: the extensionless and `.ps1`
  doors and any `agent-worktrees.sh` (legacy installs none; an app-footprint
  activation writes one) carry the fence marker, and the `.cmd` hands off to
  the `.ps1` beside it. A rollback checks the apply's recorded legacy doors,
  publishes them before its fence and moves activation-only doors aside.
  Hook processes run payload
  scripts under a shared interpreter whose image and command line name no
  migrated root, so each takes a writer lease
  (`<suite>/footprint-writers/<pid>.<start>`, an empty file removed when the
  process exits; the start uses the census's units) before its first
  resolution reads the fence. The drain counts a live leased incarnation as
  a holder unless it is a registered fence waiter, and the apply prunes
  leases of exited processes only after the fence is up. Only the first
  resolution in a process waits; a later one that finds the fence up
  resolves nothing at once and the process stays a holder until it exits.
  Manager commands, engine operations and
  `source set`/`reset` are admitted the same way (a command still fenced
  exits 75; an engine operation fails). Apply renews the fence at least
  every 30 seconds while it copies and checks it still holds before the
  switch and before publishing; a lapsed fence fails the apply before
  anything is switched. From that last check until the migration ends, a
  background heartbeat in the migration process extends the fence (keeping
  its waiters) at least every 30 seconds, so it stays up through the switch,
  verification and any compensating switch back however long activation
  takes; renewal failures after that point are reported in the result
  (`fenceRenewalErrors`), since the switch can no longer be withheld. The
  fence is lowered when the migration ends. The migration's own lifecycle
  verbs carry its ID (`COPILOT_FOOTPRINT_FENCE_OWNER`) and are not fenced.
- **Publish.** Before it commits the selector, apply writes
  `selected.json` (schema `copilot-extensions.footprint-follow`: the
  migration, direction and each state-root pair), so an interruption at any
  point leaves either the old selector or the new selector with its record.
  Rollback republishes it with its own migration. A kept switch republishes
  only a missing record or one naming another migration.
- **Follow.** While `selected.json` exists, the `install-footprint`
  selector alone decides the direction: the forwarded resolvers, the hook
  runtime, the Python nudge fallback and the Manager map an inherited path
  under an unselected root to its selected root, so a reverted switch or a
  rollback maps back without rewriting the record, and an unreadable or
  unknown selector maps nothing. Mapped paths include
  the runtime root (so the resolver picks the selected footprint's
  slot), project state paths, `WORKTREE_MANAGER_ROOT` and the engine argv,
  which then runs the selected root's engine or refuses with "restart this
  session" when that root has no complete runtime. Runtime code paths
  (version slots) never map, and `AGENT_RT_FOLLOW=0` opts out.
- **Launcher root pins** _(agent-recommended revision, from the second
  dogfood apply)_. The generic `~/.local/bin` app launchers that activation
  writes bake the selected root but read the app's root variable first
  (`WORKTREE_MANAGER_ROOT`, `AGENT_WORKTREES_ROOT`,
  `AGENT_DISPATCH_INSTALL_DIR`, ...). A session launched before the switch
  inherits the legacy root, whose slots have another layout, so the
  launcher ran a slot that does not exist. All four forms (`.ps1`, `.cmd`,
  `.sh`, extensionless) now ignore an inherited value naming the app's
  legacy default root or any root under `~/.copilot-extensions/apps/` and
  use the baked root; any other explicit root (an isolated test root) is
  honored. On Windows the match ignores case and separator spelling; on
  POSIX it is exact, so a case-distinct custom root stays explicit. A
  launcher with no `HOME` still honors an explicit root. The retained
  legacy Manager launchers likewise ignore an
  inherited root under `~/.copilot-extensions/apps/`, so a session started
  while the new footprint was selected keeps working after a rollback that
  restores them. Rollback restores the exact launcher bytes taken before the
  apply, so a machine that migrated with an older Manager regains doors
  without that check. `WORKTREE_MANAGER_ENGINE_ARGV` needs no launcher
  mapping (the selected Manager follows it to the selected engine), and
  `AGENT_WORKTREES_CONFIG_ROOT` names the harness configuration, not a
  runtime root.

Long-lived processes that are not sessions (Picker, the status monitor,
daemons and services) keep their receivers or operator steps as above.

Runbook _(agent-recommended)_, one machine at a time:

1. `worktree-manager footprint migrate --plan`: review the state map, the
   forwarding report, the operator steps and the refusals. Resolve every
   refusal except a `hosted-by-state-writer` for the host of this session.
   A `maintenance-admission-unsupported` refusal means the legacy
   applications must be updated first. End bridge sessions and run
   `agent-bridge service stop` now; Bridge commands are refused once the
   window opens.
2. `worktree-manager footprint migrate --apply --detach --drain-timeout 600`,
   then close Picker as listed. Hosted sessions keep
   running. The drain gives up after the timeout with nothing copied.
3. `worktree-manager footprint migrate --status` until the outcome is
   `applied`; then `agent-vault unlock`.
4. Verify: `--plan` now proposes the rollback with no foreign state, each
   app's status works, and a live session's next hook writes land under the
   new roots.
5. Rollback drill: `--rollback --detach`, check `--status` and the legacy
   footprint, then `--apply --detach` again.
6. Soak on the new footprint. Remove the legacy roots only after the soak.

Fleet: after the dogfood soak, migrate each machine over SSH with the same
runbook, one at a time, and stop the rollout at the first machine that
fails; that machine rolls back. The SSH carriers keep running throughout. As
a process step, the plan runs read-only during updates while the selector is
absent; apply stays explicit until the default flip, after which update
performs it.

Known gaps _(agent-recommended)_:

- Following covers agent-worktrees' resolvers, hooks and Python nudge
  fallback and the Manager's root and engine. Other applications' vendored
  resolvers, the legacy bin's copies of hook scripts, the native hook-facts
  reads of a worktree's bind-nudge time and project root, the sessionStart
  step that reads `current-version` inline, and code already loaded in a
  running process (including resident extension modules) do not follow
  until the session restarts. Inherited peer pins
  (`AGENT_CONFIGURATION_CONTEXT`, `AGENT_WORKTREES_CONFIG_ROOT`,
  `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`) keep naming legacy roots until then.
- The follow-aware scripts must reach sessions in the plugin payload before
  a migration; forwarding covers only the legacy resolvers. An installer
  update after the apply may rewrite a forwarded resolver; the restore then
  refuses rather than overwrite it.
- The fence fails closed: a caller still fenced after its wait does nothing
  for that call, and the fence now also covers the switch and its
  verification. The resolver's 60-second wait can exceed a hook's own
  timeout. A waiter whose start time cannot be read (macOS) registers
  without one and is counted by the drain; a lease without a start time
  counts whichever live process holds its PID. Every hook process creates
  and removes a lease even when no migration runs, and a hook killed on
  POSIX leaves its lease until an apply prunes it. The Python nudge
  fallback does not find a worktree created after
  the migration (it does nothing for it).
- Late single-writer writes from a launch attempt that started before the
  migration are not swept into the new roots after its session exits.
- A sessionStart can start a legacy status monitor after quiesce; the drain
  waits for it. A monitor that ignores its shutdown request is terminated
  after the grace, and on macOS it is an operator step.
- Staging bypasses update's driver custody and generation selection, and
  automatic maintenance is not blocked from running concurrently. Activation
  stages again before it activates.
- Applications outside the migrated set stay legacy; copied runtime records
  (pids, sessions) are stale until their owners rewrite them.
- OS autostart registrations (Windows scheduled tasks, HKCU Run values via
  `StartupApproved\Run`, and Linux/WSL systemd user units/timers) naming
  migrated application roots are held (disabled without deleting) during
  quiesce, recorded in `~/.copilot-extensions/footprint-migration/registrations.json`,
  and re-enabled only for the footprint that ends up selected on switch,
  unswitch, keep, or resume (#15967); SSH carrier registrations are never
  touched, and re-provisioning fresh autostart on the new footprint after a
  hold is a follow-up. CLI calls may re-ensure the dispatch coordinator; a
  verb timeout ends only its wrapper.
- The service and operator-step classifications match command lines; they
  are inferred from the dogfood machine's process census.
- The runner's interpreter lives in the Manager slot it started from.
- `--settle-launch` identifies a surviving child by the run ID on its command
  line, so it assumes same-user command lines are readable.
- Index attribution reads only the root's default routing and run
  locations; an operator-overridden `AGENT_INDEX_ROUTING_DIR` or
  `AGENT_INDEX_RUN_DIR` is not followed.
- An `uncertain` hold is recovered by hand from the printed steps.
- A vault start still owed from an earlier kept journal does not know the
  stopped service's configuration root, so it starts plainly.
- Daemons launched by a lifecycle start verb inherit the maintenance token
  in their environment; it admits nothing after release, and stripping it
  in the launchers would need the shared payload-invocation templates.
- After a rollback on a machine whose legacy Manager launchers predate the
  pin check, a session started while the new footprint was selected keeps
  `WORKTREE_MANAGER_ROOT` (and the engine argv) naming the new root:
  restart it, or clear both variables. Launch sites (terminal launch, the
  mux daemon) do not scrub inherited root pins from the sessions they
  start; the launchers' own check is the mitigation.
- On the app footprint, configuration owners resolve the app-footprint
  agent-worktrees peer and registry readers read `<suite>/registry`
  (#15957). agent-mcp's data home still follows `AGENT_MCP_INSTALL_DIR`
  (default `~/.agent-mcp`) while the migration copies its state to
  `apps/agent-mcp`; the agent-bridge and agent-dispatch data homes and
  registry readers are not yet checked the same way. agent-ssh keeps its
  legacy peer (protected connectivity). The app-footprint agent-worktrees
  slot refuses to report a configuration owner while the selector is
  legacy, so an app-footprint caller resolves an owner only after the
  switch commits.
- An inherited `AGENT_CONFIGURATION_CONTEXT` for the default registry follows
  the selected footprint using its published migration root map. Only the
  registry cell and an exact mapped repository-machine root change; checkout
  paths, repository identity and namespaced context remain unchanged. Rollback
  uses the same map in reverse. An unconfirmed transition does not authorize
  reads from the opposite footprint.

- [x] Fix #15681: activation retires a running legacy Manager daemon (#15732).
- [x] Legacy global and payload launchers honor the selector (forwarding shims
  and follow-the-move routing landed in #15868, #15999, and #16105; bare
  project launchers open the Picker TUI on `selector=new`).
- [ ] The selector's protected-connectivity exception keeps the SSH carriers
  on legacy; their own non-disruptive migration (held stream and fresh
  connection, legacy->new and new->legacy, relay-backed included) follows.
- [ ] Launchers refuse to start state-changing app commands while the
  maintenance marker exists (follow-up #15920–#15925; the migration's
  process-scan drain does not depend on it).
- [x] The migration's own lifecycle verbs are admitted by its maintenance
  token, the vault restarts with its configuration root, and resume starts
  only services whose stop ran (#15927, #15928).
- [x] `footprint migrate` with plan, apply, rollback, journal and the combined
  maintenance record (#15771, hardened in #16006, #16052, #16097, #16114,
  #16150, #16161), including read-only `--plan` pre-checks for Windows
  scheduled-task ACLs and fresh payload-root resolution over stale legacy
  `payload-dir` records.
- [x] Real stage, quiesce, setup, restart and verify hooks replace the
  refusing ones: staging under the migration's maintenance token, service
  stop and start receivers, full source-form setup and Manager retirement
  (#15681), with the detached runner and its receipt (#15806).
- [x] Live sessions follow the move _(operator steer "don't stop active
  sessions"; replaced journaling, stopping and relaunching hosted sessions)_:
  forwarded legacy resolvers, the write fence, the published follow record,
  and follow-aware resolvers, hooks and Manager (#15868).
- [x] App launchers ignore an inherited legacy or app-footprint root pin, and
  the retained legacy Manager launchers ignore an app-footprint pin (#15940).
- [x] Configuration owners and registry readers resolve on the app footprint
  (agent-mcp, agent-machines, agent-index, agent-logger), and an app-footprint
  owner accepts a legacy session's delivered configuration context from the
  same installation cell (#15964, resolving #15957).
- [x] Legacy-footprint forwarding shims and `selector=new` updates (#15999,
  #16161, #16171): gated, idempotent, reversible shims in legacy entry points
  (`~/.<app>/versions/<v>/`, `~/.agent-worktrees/bin/resolve-runtime.*`, stale
  `~/.local/bin` doors) installed on forward switch and refreshed by
  `worktree-manager update` while `install-footprint == "new"` (opt-out via
  `--no-legacy-shims` / `COPILOT_FOOTPRINT_LEGACY_SHIMS=0`, byte-identical
  rollback removal); `runtime_preflight` uses the new-footprint provider roots
  (#16161) and `update_runtime` verifies app-footprint global launchers
  directly instead of legacy command-binding records (#16171), proven live
  with `worktree-manager update --detach --json` exiting `0` across all 13
  non-SSH applications on promoted `main` (`7205323422b0`).
- [x] Repeatable migration process step committed to repository documentation:
  [`docs/footprint-migration.md`](../../../docs/footprint-migration.md) and
  cross-links from bootstrap, footprint, and reference docs (#16170).
- [ ] Follow-ups: other applications' resolvers and the remaining legacy
  hook entry points follow; inherited peer pins map; a launch-attempt sweep
  reconciles late writes after a pre-migration session exits (#15920–#15925).
- [x] `agent-dispatch-service` and `agent-dispatch` state split confirmed and
  exercised during live dogfood migration.
- [x] Dogfood: apply, use, rollback drill, re-apply, 14+ hour soak on the
  primary Windows host, plus live `worktree-manager update --detach --json`
  exit `0` on `selector=new` (`7205323422b0`), with active Copilot session
  and SSH service preserved throughout.
- [x] Fleet migration _(complete 2026-12-16: all 10/10 fleet hosts — 7 Windows
  hosts including Windows ARM64 on uv-managed Python 3.12, plus 3 POSIX/WSL
  hosts covering ARM64 WSL2, x86_64 WSL2, and x86_64 Linux container — are live
  and verified on `selector=new` with rollback `--plan` `ready: true`, zero
  live Copilot sessions stopped, and SSH preserved throughout)_:
  - **Hardening fixes landed and promoted during the fleet wave:** #16312
    (maintenance-admitted `agent-index` stop/restart from `$HOME`), #16316
    (O(1) exclusion of disposable `manager-source/` and `runtime-sources/`),
    #16324 (exclusion of transient project `telemetry/{spool,runtime,hook-runs}`
    and `.mux-link-cache-*`), #16326 (classifying
    `agent_worktrees.normalized_backend` as hosted), #16331 (preserving
    `agent-index` `["server", "store"]` host extras), #16411 (excluding
    disposable `managed-runtimes`/`mr` and `engine` trees), #16425 (automatic
    pruning of disposable legacy runtime debris), #16434 (uv-managed Python
    3.12 / `cpython@3.12.16` enabling binary-only ARM64 wheels), #16449 and
    #16460 (stateless `agent_mcp` relative `--config` resolution via verified
    process CWD + Windows venv trampolines), #16546 (activation ordering of
    `agent-vault` after `agent-worktrees` when both activate together,
    per-attempt `keep()` qualification after failed start callbacks, confirmed
    missing-context Vault exit-3 skip without poisoning `unswitch()`, parsed
    POSIX `agent-bridge` daemon classification, and `agent-pull-requests`
    catalog coverage), and #16552 (bounded transient HTTP 429/5xx wheel-feed
    retries with capped `Retry-After` and validated numeric HTTP status
    propagation).

### Trial self-maintenance loop and target auto-update architecture _(operator-directed, 2026-12-16)_

With all 10 fleet hosts running on the unified application footprint, the
remaining path to flipping the default and notifying downstream harness
consumers has four explicit stages:

- [ ] **Active trial reliability loop (in progress):** Host maintainers monitor
  every new-footprint update across all 10 fleet hosts during soak. Any update
  failure for any reason is diagnosed locally, filed as a tracked issue, and
  dispatched for repair until consecutive fleet-wide update cycles complete
  without manual intervention.
- [ ] **Pre-switch-flip preflight hardening:** Land the remaining migration
  preflight checks surfaced by the 10-host stock-take and design review:
  1. Producer-aligned governed package-feed check (using the selected
     producer's exact child environment and working directory, without printing
     index URLs or weakening public-adopter paths).
  2. Exact-pin `uv` Python capability probe (accepting a locally installed
     exact interpreter or reporting when an older `uv` catalog lacks the pinned
     platform build, without downloading or self-updating during `--plan`).
  3. Volume-grouped disk-space floor check (state inventory plus staging
     overhead, rechecked before copy).
  4. Read-only WSL guest-identity preflight via the canonical guest resolver.
- [ ] **Front-page README switch-flip (held on separate branches):** Clear,
  self-evident **Install and Update** front-page `README.md` drafts are staged
  on separate branches in `ThomasMichon/copilot-extensions`
  (`docs/new-footprint-frontpage-readme-draft`) and the consuming harness
  repository. Merge and flip the default only on explicit operator direction
  once the trial loop proves the new-footprint install is healthy and
  self-maintaining.
- [ ] **Target end-state — fleet 2–4 hour self-promoted `dev` auto-update:**
  Switch every machine in the operator's fleet onto Manager-owned automatic
  updates (`worktree-manager automatic-updates` provider primitives +
  `tools/local_promoted_footprint.py` constant-target self-promotion from
  committed `origin/dev`) on a 2–4 hour interval, with transactional
  `--restore` rollback and scheduled `--prune-only` retention.
- [ ] **Target end-state — default pinned "blessed" release for consuming
  harnesses:** Specify a pinned blessed `copilot-extensions` version in the
  consuming harness repository's committed configuration so ordinary consumers
  install and update to a verified release by default, while fleet hosts keep
  their explicit local self-promoted `dev` override.
