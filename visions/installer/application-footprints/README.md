# Manager-Owned Application Installation

- **Subject:** promotion-produced, independently usable application footprints
- **Scope:** leaf
- **Status:** Active
- **Last revised:** 2026-12-17
- **Reality docs:** [`docs/install-contract.md`](../../../docs/install-contract.md) ·
  [`fast application installation`](../../../docs/patterns/fast-application-install-and-cutover.md)

## Purpose & Intent

An application installs and updates through one coherent flow, independent of
the development checkout, Copilot plugin payload and a working Worktrees
installation. Worktree Manager owns generic installation management;
applications supply a complete setup surface and their own domain readiness.
An installed version stands on the exact prepared inputs that produced it.

## Concepts & Components

- **Source footprint:** a raw development tree (such as `dev`, a pull-request
  branch, or a developer worktree) with unmaterialized library pointers. A
  source footprint is input to promotion, never a direct install-source.
- **Promoted footprint:** the output produced by running promotion on a source
  footprint — wholly-copyable application directories plus their declared
  dependency/version inputs. A remote promoted ref uses verified published
  release wheels when available (preserving
  [runtime-assembly's governed client-source fallback](../../plugin-services/runtime-assembly/README.md#governed-client-source-fallback)
  from those verified promoted inputs when release assets are unavailable); a
  local promoted-footprint folder carries its locally-produced wheels alongside
  the promoted tree. A promoted footprint is the **only** valid install-source.
  Even when direct-sourcing from `main`, Copilot plugins are still sourced from
  a **local promotion footprint** — a Manager-owned local promoted checkout or
  clean mirror of `main` (without `.git` or `.changefiles`) — through the exact
  same local-footprint marketplace registration and per-worktree overlay path as
  a locally-produced promotion.
- **Machine-local promoted-footprint override:** an uncommitted per-machine
  setting (or explicit bootstrap invocation input) that redirects the suite's
  standing install-source to a local folder holding a valid promoted footprint
  instead of remote `main`.
- **Worktree-leased deployment override:** a temporary, time-bounded,
  worktree-owned override — tracked as an explicit worktree claim — that lets an
  active development worktree take control of a host's local deployment via an
  alternate staging footprint without modifying the host's standing override.
- **Manager installation orchestration:** finite selection, dependency ordering,
  copy, staging and activation, separate from the optional interactive UI.
- **Application setup:** one version's self-contained preparation and full
  installation contract, usable by the bootstrap and Manager alike.
- **Embedded code dependency:** first-party code materialized into a consuming
  application by promotion for execution in that consumer's process.
- **Shared IPC component:** an independently installed and versioned provider,
  reached through its version-neutral commands and IPC, never imported as the
  consumer's implementation code.

## Features

### manager-owns-installation-management

Manager owns the generic install/update flow rather than delegating ownership
to Worktrees. Worktrees is an application consumer, not a bootstrap prerequisite
or incumbent that must be repaired before other apps can install.

The finite bootstrap can establish Manager itself through the same application
setup contract without an existing Manager service, interactive UI, Copilot
session or healthy legacy runtime. Independent component setup remains usable;
one owner does not imply a mandatory resident installation daemon.

### promotion-produced-copyable-footprints

Promotion transforms a **source footprint** into a **promoted footprint** —
complete, wholly-copyable application directories including vendored copies of
their embedded first-party code. Only a validated promoted footprint is a valid
install-source; installation copies the selected directories wholesale and
refuses any raw source footprint rather than chasing development indirections
or assembling code from a replaceable plugin payload.

Promoted footprints arrive through two symmetric forms that share one
installation contract:

- **Remote promoted ref:** `main`, an ancestor of `main`, or another branch
  that received a promotion snapshot. Bootstrap and update check out that
  promoted ref, pull its verified pre-built wheels from published releases
  (preserving governed client-source assembly from those verified promoted
  inputs when release assets are unavailable), and materialize a Manager-owned
  local promoted marketplace tree from that verified `main` commit so Copilot
  plugins still load from a local promotion footprint rather than a separate
  global remote-marketplace registration.
- **Local promoted-footprint folder:** a local directory holding a valid
  promoted footprint — either a checkout of a promoted ref or a directory into
  which the machine owner periodically publishes local promotion snapshots from
  a development checkout. Local promotion handles all vendoring, assigns
  distinguishable local versions without mutating tracked source version files,
  and emits the wheels alongside the promoted tree so installation consumes
  those local wheels rather than remote release assets.

Both forms share one Copilot plugin registration contract: every managed
anchor and worktree points `extraKnownMarketplaces.copilot-extensions` in its
untracked, git-excluded `.github/copilot/settings.local.json` to the active
local promotion footprint (either the Manager-owned `main` mirror or the
configured local-promotion/leased folder), and existing worktrees dynamically
repair that file on launch, sync, bind, onboarding, migration, and update.
Once all machines are on the new footprint and switched to local registrations,
the global `copilot-extensions` marketplace registration can be uninstalled and
live agents restarted cleanly onto the local footprint.

Refreshing a local promoted-footprint folder is the machine owner's separate
responsibility, decoupled from bootstrap and update; a host may run a
continuous rolling local-promotion loop from development trunk balanced by
post-update health checks and automatic rollback rather than a slow
pre-promotion suite. Publication into that target folder is atomic so concurrent
installs never observe a partial tree. Local output never claims public release
attestation, and installed generations never follow later edits in the source
checkout.

### worktree-leased-local-deployment

To test or disperse an urgent local change before it reaches trunk, an active
worktree may temporarily take control of a host's local deployment under a
**time-bounded, renewable lease** (capped in duration — e.g. up to 24 hours)
tracked as an explicit worktree claim. The worktree publishes a valid promoted
footprint from its branch into an alternate staging folder, posts the lease
marker, and triggers local updates against it without mutating the machine's
standing override. Single-holder exclusivity prevents another worktree or a
rolling local-promotion loop from clobbering the leased deployment while valid.
Once released or expired, subsequent updates ignore the lease and automatically
reconverge onto the machine's standing install-source, while live-process
retention protects active sessions until retired staging footprints drain.

### staged-then-selected-application-setup

A version's setup prepares its declared managed-Python environment and selected
inputs before activation. Staging changes only that candidate, not the current
version, neutral commands, live service registrations or active mutable state.

Full setup establishes the app's required configuration/readiness and coherent
version selection with neutral app/global command redirects. Successful
incoming startup commits roll-forward for a service app; writing a marker alone
does not establish that result. Repeat setup is idempotent and preserves
compatible state and healthy owners.

### dependency-ordered-ipc-components

Shared runtime providers are explicit installation dependencies with their own
setup/version lifecycle. Manager installs and stages required providers before
consumer full setup. A provider needed by that setup is also compatibly selected
and ready before invocation; staged code alone is not a reachable service.

Consumers invoke version-neutral binstubs and communicate through IPC, not
imports of provider implementation or access to a provider's private
environment. Promotion keeps these edges distinct from embedded code libraries.
Independent consumer removal cannot invalidate another live dependency.

### clean-break-layout-and-state-lifetimes

Installed apps occupy a common suite-owned application hierarchy, distinct from
legacy per-tool footprints. Old and new code can coexist without changing which
installation receives commands; global command activation is an explicit
boundary, not a staging side effect.

Version code and setup inputs remain immutable after construction. Configuration
and data that must survive updates belong outside version slots, scoped to the
application and its rightful owner. A version may keep only its own disposable
execution state in a clearly separated slot-local state directory: disk caches
and temporary databases are examples, not stores required by a successor.
Concurrent versions neither share that disposable state nor gain authority to
write the same durable data merely because their code coexists.

Repository configuration and worktrees converge on a separate repository
namespace within the same hierarchy. Application replacement does not require
moving every existing repository or repurposing marketplace delivery identity.

Single-footprint ownership invariants govern how apps and contributions compose
on a host:

- **Apps within the same footprint are tracked together** under one cohesive
  footprint boundary rather than straddling legacy and new application roots.
- **`*.d/` contributions (such as `registrar.d/`) must have owners within the
  same footprint:** suite drop-in registries accept only owners belonging to
  the active suite footprint, never loose sources outside the suite.
- **Harness-side contributions go through `repos.yaml` registrations** (not
  loose external `*.d/` drop-ins), keeping repository-level adoption anchored
  to canonical registry entries.

## Behaviors

- **Promoted-only install-source:** Remote promoted refs and local
  promoted-footprint folders converge on one promoted-footprint contract;
  raw source footprints are refused before installation.
- **Unified local plugin sourcing:** Direct `main` sourcing and locally-produced
  promotions both serve Copilot plugins from a local promotion footprint through
  the same pure-schema `.github/copilot/settings.local.json` overlay and
  dynamic existing-worktree repair, rather than relying on a global remote
  `copilot-extensions` marketplace registration.
- **Consistent wheel resolution:** Remote promoted refs consume verified
  pre-built wheels from published releases when available (retaining governed
  client-source assembly from verified promoted inputs when release assets are
  unavailable); local promoted-footprint folders consume the locally-produced
  wheels emitted alongside them.
- **Atomic local publication:** Updating a local promoted-footprint folder
  publishes complete snapshots atomically so concurrent bootstrap or update
  runs never read a half-written footprint.
- **Leased takeover with automatic reversion:** A worktree-leased override
  supersedes the machine's standing install-source only while unexpired and
  claimed; on release or expiry, the next update restores the standing source
  automatically without leaving permanent host drift.
- **Source-independent installation:** a copied app remains installable and
  runnable when its original checkout or plugin payload is unavailable.
- **Explicit outcomes:** missing prerequisites, dependency readiness and partial
  activation are visible, not success-shaped fallback to a legacy installer.
- **Separated durable state:** version replacement does not discard
  configuration, secrets, databases, sessions or protected connectivity.
- **Disposable means version-owned:** losing an inactive version's private
  execution state does not lose user data or prevent update/recovery. Live
  process ownership still protects its slot from premature retirement.

## Non-Goals / Boundaries

- **Source footprints are never valid install-sources.** Neither bootstrap,
  Manager update nor a repository suite declaration installs directly from an
  unpromoted `dev` commit, pull-request branch or worktree without first
  producing a promoted footprint.
- Not a new builder, dependency resolver, execution queue or service supervisor;
  reuse the canonical owners and their admitted inputs.
- Not permission to import a shared IPC provider because it was historically
  called a library, or to turn every embedded utility into a resident service.
- Not public release approval for local WIP, automatic source mutation or
  authority to install on a host merely because a footprint exists.

## See Also

- [Installer parent vision](../README.md)
- [Runtime assembly](../../plugin-services/runtime-assembly/README.md)
- [Release pipeline](../../release-pipeline/README.md)
- [Canonical receiving effort](../../../efforts/active/source-managed-runtime-installs/README.md)
