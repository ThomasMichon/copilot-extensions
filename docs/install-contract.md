# Install Contract

Every plugin in this repo installs its runtime the **same way**. Because the
Copilot CLI marketplace pulls each plugin's payload **independently**, each
plugin's install flow must be **completely self-contained** — there is no
shared install module resolved at install or runtime. Shared primitives such as
`versioned_runtime.py` are **vendored in byte-identically at authoring time**
(from a single canonical source, kept in sync by a repo tool) rather than
resolved from a common location, so each installed plugin still ships everything
it needs. This document is the reference, and
`tools/check-install-contract.py` enforces conformance (run it
explicitly while developing; publication validation belongs in CI, not a
git `pre-push` hook).

For Python acquisition and application-launcher dispatch, the
[project-owned managed-Python contract](#project-owned-managed-python) is the
normative target. Later descriptions of PATH/launcher Python discovery,
signed-system-base selection, direct-interpreter application launch or
ordinary first-use runtime provisioning record legacy adoption, not exceptions
for new/migrated launchers. Their independent
generation selection, isolated argv, OS-policy and process/removal-custody
requirements remain binding.

## Authoritative replacement and completion

The [Manager-owned application-footprint vision](../visions/installer/application-footprints/README.md)
adds the forward packaging and setup boundary: promotion produces whole-copy
app directories, local Dev/WIP preparation assigns local output versions, and
Manager orchestrates dependency staging and app setup rather than depending on
Worktrees installation code. Slot-local `setup --stage` selects nothing; full
setup establishes actual readiness, selection and neutral app/global commands.
Shared IPC components are separate installations, not consumer imports.
The [receiving plan and verbatim snapshot](../efforts/active/source-managed-runtime-installs/app-footprint-transition.md)
retain pending conversion/qualification. Current native installers, generated
`install` entries and import-based shared implementations below are legacy
adoption for this boundary; this documentation does not change their code or
weaken their independent safety and durable-state contracts.

### Automatic disposable-debris reclamation

Whole-footprint retirement of superseded legacy `~/.agent-*` installations
remains an explicit, dry-runnable maintenance action (`footprint` / `cleanup`).
Separately, normal `agent-dispatch` retention (`ManagedRuntimeRetention.cleanup()`)
and successful non-context-bound `worktree-manager update` runs perform bounded,
fail-closed, non-fatal reclamation of strictly disposable runtime/installer
debris:

- Abandoned `managed-runtimes` / `mr` `.deleting`, `.staging`, and `.failed`
  residue tracked by bucket-entry observation time (persistent
  `.materialize-*.lock` files are never unlinked).
- Superseded Manager `runtime-sources` / `manager-source` preparation caches
  outside active `.construction-leases` and past the preparation window
  (persistent `*-leases` directories are never removed).
- Orphaned retired `snapshots/<version>` directories revalidated and detached
  under `versioned_runtime` construction/retention/publication ownership.
- Moved-aside `.venv.legacy-*` / `venv.legacy-*` / `current.legacy-*`
  directories with no live process consumer or launcher reference.
- Unreferenced legacy `managed-runtimes` schema-v2 cells (on `selector=new`,
  preserving `.retention/selections`, live/foreign/process-group leases, local
  launch receipts, and cross-domain transition-group snapshots) and retired
  legacy `agent-index/engine` slots (honoring `versioned_runtime` canonical
  references, selectors, `dev`, and newest-complete-slot fallback).
- Unreferenced vendored `tool/` directories only when an external `uv` is on
  `PATH`, the directory holds solely vendored `uv`/`uvx` binaries, and no
  launcher, service script, engine launcher, or shim backup references it.

Every pass refuses symlinks and Windows reparse points/junctions, enforces
entry-count and monotonic wall-clock budgets across scanning and removal, keeps
shared locks free of directory walks and recursive deletes, preserves protected
SSH carriers and durable user state, and surfaces deferred filesystem errors
without failing updates.

Manager's separate `worktree-manager-install` frontdoor consumes an already
prepared explicit application set, copies whole version slots, stages the
complete selected dependency closure and then invokes full setup in dependency
order. It uses the canonical finite Update Driver and source-snapshot/process
owners, not a Worktrees installation. Its
[command and footprint contract](../worktree-manager/README.md#prepared-application-installation)
records the read-only default, new app-root selection and failure boundaries.
This initial consumer is not complete promotion/Manager-reference adoption;
the receiving effort retains those pending gates.

The built-in Manager provider registration is a regenerable, versionless
discovery card. It names the stable binstub and a constant compatibility
floor, not a selected slot or a content proof. The installer reconciles
the card after selector publication, while still holding the frontdoor
leases, and warns if it cannot refresh it. The card itself is not a
transactional target or an ownership proof.
Doctor reports a missing, stale, or foreign-owned card as a separate
diagnostic without marking the installed core unavailable.
Uninstall uses private, root- and generation-bound publication evidence for
the exact shared files the installer created. Matching versionless launcher
bytes and a discovery card cannot prove that those files still belong to that
installation. Missing or foreign cards are preserved and do not block
withdrawal of otherwise proved commands.
Worktrees derives the Manager installation root from its own selected
layout (or an explicit root override) for slot lookup, resident Picker
attachment, and mux status and discovery. Registration that pins a slot
under the selected Manager's `versions` directory is refused.
Application installations also require the standard
versionless profile binstub; legacy registrations retain custom command
support and the existing minimum-version health check.
When the profile binstub ignores an inherited footprint root, including a
sibling under the profile's `apps` directory, its baked root must match the
selected Manager installation.
Application update admission binds to the selected root rather than the
card, including when discovery is unavailable. Multiple built-in
advertisements for that application remain advisory; alternate provider
changes still invalidate the update's selection. Automatic updates that follow
the profile leave that root unpinned so the live update policy still applies.
Bootstrap verifies the selected package and independently attributable bytes
for every command it may replace. Explicitly selected alternate providers
are not replaced.

An application Manager is repaired through the Manager application update
owner with prepared inputs. Worktrees refuses raw-payload recovery for a
selected application instead of replacing its frontdoor with a legacy one.
When bootstrap can still verify the selected application and its launchers,
it hands the ordinary update to that application rather than installing the
raw bootstrap payload. Unverified application repair still requires prepared
inputs. Native frontdoors leave final admission and discovery-card repair to
that installer; they do not treat a damaged canonical card as an alternate
provider or count it as a second legacy alias.
An explicit bootstrap repair with live Update Driver custody can settle an
unresponsive incoming mux daemon from an interrupted publication. It checks
the recorded route, slot, launch arguments and native process identity under
cutover custody, rechecks health immediately before termination, and requires
confirmed exit before recovering selectors. For a healthy incoming daemon,
the owner can archive an exact exited cutover's record and finish publication
without restarting it. A record with a predecessor needs an explicit
no-drain flag; legacy records without that flag retain their drain evidence.
Stateful or unproven cutover records remain fenced.
Unattended updates and ambiguous ownership or health do not authorize a stop.
Rollback restores owned shared and root-local launchers from transaction
journals without relying on the interrupted slot still being complete.
An unacknowledged route change preserves those journals for the next update.
The transaction identity survives retries that open a fresh selector workspace.
Older installers refuse journals with this new binding; use the updated
installation owner to settle an in-flight publication before downgrading.
The project publisher records its own PID and native birth before changing
the installation. A separate attempt-bound marker precedes installation
effects. An explicit retry can archive unclaimed staging under the claim lease
or staging claimed by an exited child with a durable construction-settlement
record. It rechecks a root-bound publication before probing the shared launcher
and can settle an exited publisher that never crossed the effect boundary.
Writing a rollback preimage does not authorize any frontdoor or daemon change;
the effect marker must follow that preimage but precede the change.
Attempts that may have made changes still require journal-based recovery. Commit and verified
recovery record the outcome in the private workspace before retiring launcher
journals. That receipt can finish a later retry after journal removal but
before workspace archival. Unconfirmed exit or missing outcome evidence fences
staging rather than authorizing another publication.

On Windows, Manager frontdoor publication creates new user-profile command
and provider directories with the token user as owner and a protected
DACL. File staging uses the same policy for forward publication and
transaction restoration, without inheriting the elevated token's default
owner or the parent DACL. This applies only to declared frontdoor outputs;
existing directory permissions and machine-scope destinations are not
rewritten. Existing ownership proof and real access failures still apply.
When Windows bootstrap needs to acquire `uv` at its default user-profile
bin path, it prepares missing directories with that ownership policy
and pins that destination for the vendor installer. Custom install locations
do not require or modify the default bin path. Bootstrap refuses destinations
that cannot be represented on Windows PATH before running the installer.

**Preparing the Manager footprint.**

The repository tooling entry `tools/application_footprint.py` prepares the
Manager reference through the existing promotion/composition, wheel and
application-profile owners, then exports the complete locked project into
`<output>/footprint/apps/worktree-manager`. Its `footprint.json` is directly
consumable by `worktree-manager-install`. The output contains relative wheel
inputs, declared Python and generated `bin/setup.{ps1,cmd,sh}` forwards to the
canonical slot-local install entries; it contains no copied environment or state.
The exported footprint can move independently of the preparation tree.
Manager's setup/runtime resources, lifecycle archive and launcher generator
come from its verified first-party wheel, not mutable tooling-checkout helpers
or helper bytes in a reused profile. Output paths are normalized before
preparation/export receipts are returned.

For a bare commit pin, omit `--branch` and `--main-head` to select by ancestry
in the fetched `origin/main` and `origin/dev` histories. Automatic mode requires
a full commit ID and a non-shallow clone. If both histories contain the commit
or neither does, select an explicit mode instead; no branch is guessed.

For explicit selection run the entry with the repository's prepared tooling Python and PATH `uv`,
supplying `--source-checkout`, `--source-commit`, `--main-head`, `--branch`,
and a new `--output` outside the selected checkout. `--branch main` or `dev`
retains the existing preparer's clean standalone-checkout and fetched-branch
admission. `--branch wip --dev-head <full-commit>` explicitly selects a frozen
commit descended from that fetched Dev seed. It supports a managed worktree as
an object source, but never includes its uncommitted or untracked bytes.
Commit intended WIP inputs first; neither the selected commit nor the Main/Dev
seeds can be abbreviated or implicit. The canonical local composition/version
owner assigns output versions without changing tracked source declarations.

`--timeout` supplies one finite preparation/export deadline, defaulting to 600
seconds and capped at 7200. Existing package/feed, interpreter and process
policies remain in force. Output JSON names the exported `footprint`; preparation
diagnostics go to stderr. Preparation performs no installation, active selection,
registration, global-command change or service startup. A failed attempt never
replaces a previous result. By default it retains its owned output; with
`--published-applications` it instead removes the output directory it just
created, and retains it (reporting that on stderr) only while a child's native
cleanup is unconfirmed or removal is incomplete. This repository-tool
adapter does not make the legacy default install from `apps/`; #12905 retains
that boundary. A machine whose `~/.copilot-extensions/install-footprint` selector
is `new` makes the Manager preparation and frozen-seed entries pass
`--published-applications`, so the slot source is the promoted `apps/<app>` and
a tree without a valid one fails closed with nothing left behind; an absent or
`legacy` selector changes nothing, and a malformed one is an error.

*Cost of the opt-in.* Published-application preparation runs once per
install, update or onboarding (operator-initiated or the existing self-update
cadence), never on a hook or polling path, inside the producer child that
already runs under the caller's finite `--timeout` deadline. It adds, per
selected roster app, one pass over the published `apps/<app>` tree to refuse
links and content the digest skips, one assembly digest over the same files,
and one copy over the project the build reads (Manager alone is about 1,900
files; the full roster is about 14,000). It adds no subprocess, network or Git
work and holds no shared-state, record or SQLite lock; installation ownership
stays with the existing dedicated lease. Nothing is cached across runs because
each tree's identity is verified fresh; failure is a refusal that removes the
preparation output, not a retry loop. Measure it by running the producer
(`tools/application_footprint.py`) twice on one frozen commit and composed
tree, with and without `--published-applications`, repeating each several
times and comparing median wall time; the added work is deterministic in the
file count of the selected apps.

*Compatibility.* The flag crosses no independently deployed boundary: Manager
passes it only to producer tools it ships itself
(`_runtime_assets/scripts/runtime-source-tools`, or the same checkout's `tools/`
in source development), never to fetched or latest-payload code. The selected
Manager runtime therefore always carries a producer that accepts the flag; a
Manager that predates this change never passes it and a producer that predates
it still rejects unknown syntax strictly, so skew yields the legacy install or a
truthful argument error before any effect. Rolling Manager back reverts caller
and producer together and leaves the selector file inert. The output JSON, exit
codes and legacy default are unchanged. Readiness, current selections,
retirement, the incumbent's recovery/provenance/fence veto, and state and
session preservation under
[authoritative runtime replacement](../visions/installer/README.md#authoritative-runtime-replacement)
are untouched: only the *source* the slot is prepared from changes, and an
unqualified source refuses before any slot is created.

The canonical intent is
[authoritative runtime replacement](../visions/installer/README.md#authoritative-runtime-replacement).
This section is its normative installer contract, not a declaration that all
existing installers comply. Per-component descriptions below record current
mechanisms; legacy refusal/recovery descriptions do not redefine the target.

The [foreground-update and independent-service-startup intent](../visions/installer/README.md#foreground-update-and-independent-service-startup)
also governs this target. Ordinary updates and finite helpers are caller-owned
and cancellable; accepted service setup/start, required persistent wrappers and
runtime retention transfer to an independent lifecycle owner. Cancelling an
update or readiness wait cannot kill that accepted work or daemon tree.
Single-writer custody and durable outcomes remain required, but do not imply
an ordinary detached whole-update worker. Existing background-driver mechanisms
below are current adoption descriptions, not proof this target is implemented.

An explicit/manual update installs admitted incoming runtime code independently
of incumbent recovery, graceful/ZDD support, old ownership/custody/provenance,
maintenance banners and stale installer transactions/queue fences. Such evidence
may select reuse or limit cleanup, never veto the new installation. KillSwitch
and maintenance inhibition apply only to automatic requests, including scheduled,
sessionStart and Manager-launch preparation; explicit update retains those
preferences without being suppressed by them.

Old-runtime/footprint recovery and migration are optional optimizations, not
permission to install. Necessary state-preserving application-data/schema
migrations remain part of safe incoming readiness; failed migration is a real
incoming readiness failure, not a reason to discard a preserved database.

Success requires every requested incoming runtime ready, all required central
services running the incoming generation, and every applicable current-version
pointer, route, launcher and service/task registration selecting it. Do not
report whole-set success for queued work, staging alone, Manager alone or an
unhealthy selected candidate. Incoming authenticity/admission, real build,
authentication, permissions, I/O and health failures remain honest failures.
The incoming installer coordinates concrete conflicting writes by bounded
internal wait/join or replacement so explicit update proceeds. A recorded or
running old writer, missing custody or an old serialization protocol cannot
create persistent denial, indefinite queuing or a separate operator-recovery
prerequisite. Actual OS I/O/permission failures remain failures; owner metadata
alone is not one.

Incoming construction uses fast copying, the canonical pure UV/wheel-backed
physical environment and simple app setup before cutover. Do not repeat source
fingerprint/admission checks as installation-start or installation-success
gates. Existing source selection, package/feed policy and real copy/build/setup
failures remain with their current owners; this is not permission to execute
unauthenticated inputs or suppress an actual error.

Service replacement is kill by default; handoff is an optional reliable path.
Without reliable handoff, force-stop the addressed outgoing central service and
its owned daemon tree before incoming startup. Otherwise allow one bounded
handoff attempt, then force-stop that tree if it does not settle. The attempt
and cutoff share the existing caller deadline; wrappers cannot restart the
budget. Old state locks, handoff/schema failures and drain delays cannot block
incoming startup. Preserve durable application data and necessary incoming
state compatibility. Transfer or exclude conflicting work before incoming
mutable serving work, without indefinite old-lease waiting.
Independent artifact/registration cleanup neither gates success nor rolls back
a healthy incoming generation. A delayed cleanup fallback is not a substitute
for this activation-time cutoff, and no periodic resident reaper is required.
At each mutation, revalidate native
identity, installation, explicit central-service role and then-current selection,
including registrations: delayed cleanup must never kill a future or reselected
generation. Session hosts/keepers, session-owned Bridge/agent processes,
foreground clients and protected connectivity are excluded, including children
of a central service. Unprovable retirement is skipped and reported separately.
Never sweep by interpreter name.

The shared installer instance backstop is separate from central-service
retirement. It reconciles only the addressed runtime root and never requests
process termination. An expired instance that is still live remains held;
another installation's record and artifacts are not cleanup candidates.
Observed-exit artifacts retain their existing exact-ownership checks. Missing
scope or a legacy helper without termination-policy/runtime-scope support defers
this optional cleanup before effects, preserving installation success without
falling back to a global sweep. Bash adapters do not accept capability markers
or reconciliation functions inherited from their caller: both are cleared in
the existing private subshell before loading the addressed helper. A failed
clear or missing helper-owned declaration defers cleanup, retaining the caller's
bindings. Healthy installation-cell replay uses the validated cell root, not
the legacy default directory.
The count limit bounds all scanned records,
including foreign-root records; each runtime scope has its own progress cursor
so interleaved installers cannot advance past another installation's work.
Python and native wrappers share that cursor namespace (case-normalized on
Windows), the existing collection lock and the time bound. Unscoped lifecycle
collection retains the legacy global cursor.
Explicit lifecycle-owner cleanup and lease supervision remain separate.

Runtime code, old daemon generations, stale installer transactions and owned
launchers/registrations are replaceable; configuration, credentials, repositories,
worktrees, sessions and databases are not. This is not factory reset. The
[architecture adoption boundary](architecture.md#replacement-lifecycle-target-and-current-adoption)
records remaining gaps. Every installer/update effort and bug-fix review must
cite this contract and state which completion/preservation controls it exercises;
passing legacy refusal tests alone does not establish conformance.

The canonical ordinary construction session preserves predecessor names through
the same kernel-backed retention protocol even when an old entry is not an
installed directory.
That reference pin prevents cleanup; it does not qualify the entry as a runtime.
Ordinary runtime/candidate retention remains strict by default, including
completed-content admission. Fresh construction never rewrites the invalid
predecessor merely to obtain a lease.

The [installation footprint reference](installation-footprint.md#installer-equivalent-repair)
maps artifacts and failed/refused installer subtasks to their existing owners.
Within authorized repair, canonical configuration/launcher/registration and
stale-state repair is not runtime-code monkey-patching; current installer
unavailability does not categorically prohibit installer-equivalent restoration.
Authentic selected inputs, preservation, publication/ownership boundaries and
actual consumer verification remain required.

The independently maintained wheel-first transition has a
[per-application support and cutover guide](patterns/fast-application-install-and-cutover.md)
and a [canonical ideal-flow/app-tracking map](../efforts/active/source-managed-runtime-installs/wheel-first-contributors.md).
They distinguish environment staging, candidate readiness, activation and
release; they do not claim that every app already implements the target flow.
Existing plugin-native installation remains supported during the migration.

Complete-application publication uses the existing path-scoped launcher leases
in addition to the installation root's selector lease. Installations sharing a
command directory serialize comparison, replacement and rollback; startup
completion rechecks those commands under the same path custody. Canonical local
composition discards inherited Git selectors, while intentionally supplied
temporary-index overrides remain local to their owning operation.

Worktrees' source-application startup completes its deployment manifest through
the original command owner's existing lifecycle publication lease, after monitor
readiness. Its Source/profile identity remains separate from legacy payload
fingerprints, which remain unknown when unavailable. Failed startup or changed
selection leaves the reservation incomplete. Reusing the same completed,
owner-validated selection does not rewrite deployment evidence or acquire new
management authority. This bounded publication path does not establish the
whole-set replacement or installed-adopter acceptance above. Legacy development
release uses its retained lifecycle bootstrap without first discovering a removed
payload. Its retained-owner check recognizes both direct-slot and nested `.venv`
interpreters, preserving completion and command-ownership validation. Namespaced
release still resolves its authorized installed payload.

## Native closed-wheel inputs

The Windows native recipes accept `WheelProfile`, `WheelDirectory`,
`WheelPython` and `WheelUv` together for installation/update/provisioning
(`init` where that is the recipe's existing action). Manager's Python entry
uses the corresponding `--wheel-profile`, `--wheel-directory`,
`--wheel-python` and `--wheel-uv` options.
MCP's POSIX `init.sh` accepts that same option quartet for `install`, `init`
and `provision`, with absolute paths and its existing nested `.venv` layout.
It forwards the original options across marketplace self-staging.
Without explicit wheel inputs, its existing source path remains unchanged.
The Bash construction provider accepts the wheel form after its existing
nine positional arguments and delegates to the same payload's Python
`--native-session` owner. Old positional callers are unchanged; an older
payload that does not support the new options must not be sent them.

These are construction inputs, not release/feed approval or a Source
association. The caller admits the selected release, complete dependency
closure, actual target and applicable local restrictions. A Source-qualified
payload still requires its real `--install-source` association; raw wheel
inputs cannot replace or manufacture it.

The complete profile and inspected wheel bytes participate in the immutable
generation and payload hash. Construction is offline, no-index, no-deps,
no-build and hash-required. The existing native owner retains the candidate
through health, activation, command/manifest publication and settlement;
service cutover, task policy, disabled holds, data and recovery keep their
existing owners. MCP keeps its nested environment; Manager remains independent.
The closed-wheel invocation retains only `UV_CONCURRENT_INSTALLS`,
`UV_CONCURRENT_DOWNLOADS` and `UV_CONCURRENT_BUILDS` from UV's ambient settings,
so callers can bound resource parallelism without changing the retained input
closure. Other UV settings, pip/Python overrides and active-environment routing
are removed; the fixed offline, hash-required invocation remains authoritative.
The existing single-command transaction remains unchanged. Resource controls
do not bound every UV blocking worker, and splitting installation requires
separate qualification of interpreter startup hooks in incomplete environments.
Bootstrap readiness recognizes the completed profile generation rather than
mistaking it for package-version drift. Package comparisons strip the generated
profile suffix; recovery still requires an exact current/last-known-good
selection instead of choosing a dependency profile by hash order.

Native wheel construction may supply an optional ordinary Python health-callable
name alongside its health module. The canonical candidate engine invokes it
before completion, including reuse health; omission preserves module-only health.
The adapter passes a name, not executable Python or an expression.

Unchanged startup reads the existing selector, bounded constructor receipt,
deployment manifest, completion marker and interpreter presence. The package
identity, exact profile/closure, selected extras and manifest construction hash
must agree with that completed generation. Each observation rereads this evidence:
changed or missing evidence, package/profile changes and Source-qualified payloads
invalidate the hint. It does not enumerate or hash payload/dependency trees, prove
serving health, or admit construction from a receipt. Explicit installation still
checks the actual retained payload/wheel bytes and installed health, including when
reusing the selected healthy `.repair` or `+repair` generation.

Unsupported native capability/dependency profiles may use only the caller's
permitted ordinary fallback. A failed native installation or changed retained
input is an actual failure, not permission to hide it with a source rebuild.

Manager's [current-footprint Main self-update](../worktree-manager/README.md#current-footprint-main-self-update)
selects published first-party wheels through the existing release/source/profile
owners before native construction. It retains the prior root and flat version
slots rather than adopting the application footprint. Release reads require the
executing engine's strict scoped-credential contract; unsupported older engines
retain source installation without an unscoped release request. Missing supported inputs
remain distinct from failed admission or construction; bootstrap and other
caller families retain their separately tracked conversion gates.

## Manager first-party artifact and retained hosts

Manager's wheel-first target embeds its selected in-process first-party library
core, resources and notices in one Manager wheel. Third-party runtime dependencies
remain ordinary exactly locked distributions with normal package metadata and
the existing approved-source, compatibility and origin checks. Independent tools
and service hosts retain their actual external boundary; imported process-helper
and client libraries remain first-party core.

Preserve authoritative static source/wheel metadata and the complete third-party
closure after embedding first-party code. Separate build-time first-party inputs
remain permissible, but neither a ZIP of separate wheels nor installing those
libraries beside Manager proves this target. The existing native artifact/profile
association and final installed-content checks remain authoritative; do not
introduce alternate metadata, dependency receipts or a second build pipeline.
See the [application pattern](patterns/fast-application-install-and-cutover.md#manager-first-party-core-and-retained-hosts).

Artifact membership and process lifetime are independent. Default survival uses
the existing original-generation bootstrap and native retention lease, not a
per-library service, permanent environment or copied venv. Preserve interpreter,
completion and process identity through execution and eventual retirement, without
turning outgoing retirement into an incoming readiness gate. An already-created
virtual environment is not a relocatable artifact.

These are target requirements, not claims that current Manager artifacts or all
host entry points already implement them.

Manager's embedded wheel uses a separate application environment. The existing
retained-wheel profile verifier rejects actual payload-file collisions involving
Manager before construction, without changing other application profiles.
Consolidated-core selection and its requirement
to retain every first-party wheel are unchanged; incompatible coinstallation
refuses instead of omitting or relabeling required inputs. Unbundled historical
artifacts without overlapping payloads retain the existing checks. This admission
does not establish installed readiness, serving or rollout.

Runtime installation and communication compatibility are separate contracts.
For a new or changed CLI/service boundary, apply
[service-contract-evolution](patterns/service-contract-evolution.md): publish
versioned support metadata with the owning immutable runtime slot, distinguish
it from package/build versions, and resolve the contract of the actual selected
runtime or running daemon. A newer payload or a staged slot never establishes
live peer support. Plan provider-first expansion, conditional caller migration,
and retirement after the supported upgrade/rollback window; installation
reconciliation is not a substitute for interoperability while skewed.
This is a design requirement, not a claim that every existing installer already
publishes such metadata; per-boundary adoption remains separately tracked.

Interrupted installation-context directory-lock recovery has a standalone,
stdlib-only entry independent of broken command dispatch. The
[canonical recovery contract](../libs/installation-context/README.md) preserves
live/foreign owners, binds repair to exact observed evidence and retains
quarantine receipts. Approved manual operational-lock recovery is not an
installed-code patch or an installation-policy bypass. Repair does not make a
failed update successful or establish whole-set rollback; the original
operation's completion and consumer gates remain mandatory.

Worktrees' separate [unattributed lifecycle recovery](../plugins/agent-worktrees/README.md#interrupted-unattributed-lifecycle-recovery)
qualifies only an exact same-payload pending reservation after source provenance
becomes available. It uses evidence-bound metadata repair under the existing
publication lock, not directory-lock recovery, installation policy migration,
runtime deployment or a claim that the interrupted operation completed.

Standalone wheel/sdist resources name the same primitive `_versioned_runtime.py`
instead of the plugin script's `versioned_runtime.py`. The source companion loads
exactly one ordinary, co-located primitive in either layout, never an ambient import.
Missing resources, both names present, linked files and non-file aliases are
refused rather than selecting a fallback. Fingerprinting, source snapshots and
publication/recovery commands retain the same behavior in both layouts.

Agent Containers qualifies immutable runtime slots by its durable dependency
profile (`<package-version>+base` or `<package-version>+provider-exec`).
Its installation-owned `runtime-profile.json` preserves explicit desired state
across updates; an existing unprofiled runtime with Paramiko retains that
capability, while a fresh installation defaults to base. Package version remains
unchanged in the deploy manifest's `source.version`; `runtime_version` and
`runtime_profile` identify the selected slot. Both installers use the same
stdlib-only profile coordinator and canonical construction/retention leases,
source admission, completion and activation primitives. Explicit optional-profile
failure leaves the active selector intact, never a successful base-only downgrade.
See the plugin README's **Optional restricted SSH runtime** for provisioning.

Vault's explicit [base/SSH selection](../plugins/agent-vault/README.md#dependency-profiles)
uses the same independent profile dimension and installation-owned desired state,
with the canonical numbered-candidate constructor and existing attached native
adapter. Unselected legacy base setup retains its prior behavior. Its source
snapshot/redirect receipt remains original; actual profiled runtime identity is
reported separately. Selecting dependencies adds no activation or credential
authority.

Collected Vault source updates use the existing version-1 target provider and
pre-completion slot profile/hash evidence, including an unselected legacy base.
Retained profile construction still performs native PATH/pruning finalization;
start/status resolve the active runtime read-only. Legacy command ownership
matches the full current simple-writer template, preserving early scoped
dispatch separately from cold provisioning rather than dropping either phase.

Prepared source deployments retain this independent profile dimension:
`<package-version>+<profile>.source.<commit>.<assembly>`. The coordinator validates
the full source receipt before admission, after acquiring construction ownership,
before completion and before activation. Its deploy manifest retains the original
package version in `source.version`, the profiled slot in `runtime_version`, and
the original source receipt in `runtime_source`. Source-qualified deferred stamps
copy and verify the complete prepared assembly, so first use does not depend on
the original source location.
The native installer pins the complete receipt before waiting for its transaction
lock and passes that same receipt into profile construction or deferred stamping.
A valid receipt-only change is refused even when its runtime generation is unchanged.
The collected updater uses Containers'
[read-only source-target contract](../plugins/agent-containers/docs/runtime-source-target.md)
to retain this independent profile dimension through planning, pinned execution
and selected/completed-slot currentness, without changing the original source
receipt or the installation's owner/data root.

For Worktrees, the collected complete-application adapter runs the existing
installed candidate preparation and full-health callbacks inside the engine's
construction stage, before its completion marker. Environment synchronization
alone does not prepare the external build-provenance record. The later
application install can then reuse completed construction without skipping that
required preparation or rewriting immutable wheel members.

Source-qualified generations require an exact `current-version` or
`last-known-good` selector. If neither resolves and source-qualified slots exist,
Python and native shell resolvers refuse recovery rather than ordering opaque
hashes or silently selecting an older plain package slot. Ordinary package-only
recovery retains its existing version ordering.

Bridge, Dispatch, Index and Vault's POSIX package downgrade guards compare
numeric release and `devN` components without relying on GNU `sort -V`.
Dot/hyphen dev spellings compare equally, and a finished release outranks its
own dev builds. Source-fingerprint suffixes do not order otherwise equal
packages; full generation selection still follows the identity rules above.
Index uses the same comparison for active/stamped publication freshness.
These checks retain genuine package-downgrade refusal; portable comparison
does not authorize a forced downgrade, source replacement or runtime rollout.

The ordinary POSIX session-bootstrap hooks for Bridge, Dispatch and MCP
use the vendored resolver in read-only mode for completed-runtime no-ops.
Readiness requires the expected generation to be selected by `current-version`,
its canonical completion marker and interpreter, and matching deployed/payload
package identity. A healthy last-known-good or newest-slot fallback is recovery,
not proof that the selected generation is ready. Prepared source payloads also
retain canonical source-receipt and payload-byte validation against the deployment
manifest; repair generations retain their package version. Valid pre-marker
legacy links remain compatible, but cannot hide a broken/different selector or
missing source receipt. No readiness cache, legacy link or publication permission
is created. These predicates do not change admission, reconciliation or deadlines.
`tools/run-python tools/check-bootstrap-sync.py --sync-readiness` copies the Bridge
reference predicate to these adopting families; the ordinary check detects drift.
Other deploy-model families keep their own readiness contracts.

The root `snapshot-provenance.json` installation-cell receipt is published after
assembly and is validated independently by the cell contract; it is not a runtime
source-hash input. It must still be an ordinary file. Nested files with that name
remain hashed runtime inputs, and source preparation rejects a checkout that
already supplies this reserved deployment sidecar.

When no source-qualified slots exist, the canonical Python and native shell
recovery resolvers order profiled slots by the package-version portion before
the profile qualifier. A completed final release therefore outranks its
development versions even when selectors are missing and legacy unqualified
slots coexist with profiled slots.

## Core agent service installation-cell contract

The prescriptive ownership boundary for persistent core `agent-*` runtimes is a
**marketplace installation cell**. This is deliberately not a general plugin
contract: payload-only plugins, non-`agent-*` plugins, downstream marketplaces,
and consumer harnesses never create, validate, repair, explain, or depend on
installation cells. They use ordinary Copilot plugin loading and plugin-owned
setup surfaces.

For eligible core runtimes, plugin name and version alone never select a
writable runtime or lifecycle artifact. The normative model is defined by
[`patterns/marketplace-installation-cells.md`](patterns/marketplace-installation-cells.md);
the requirements below bind installers before the staged runtime migration is
complete.

Namespaced resource qualification applies to explicit cell installations and
their lifecycle, including preparation before activation.
Non-cell hosts retain their supported legacy/default layout and user-global
plugin commands; they are not required to activate a cell or retire those
commands. Both modes preserve attributable installation ownership and exact
command selection. The mode does not authorize last-writer-wins replacement
of another installation.

1. An installer resolves a validated installation context before writing
   machine-local state. Payload-originated installs inherit attributable
   marketplace provenance; reconciliation, repair, bootstrap, and other
   out-of-payload management callers supply it explicitly.
2. Runtime slots, snapshots, markers, manifests, state, run files, logs,
   endpoints, providers, and machine-local project adoption belong beneath the
   resolved cell and plugin subtree. No new installer may introduce an
   unqualified `~/.agent-*` root.
3. The stable identity is `(marketplace-id, plugin-id)`. `marketplace-id`
   includes a normalized source fingerprint; a marketplace display name or
   transient Copilot cache path is evidence, not identity.
4. `namespace.json` records source-to-cell identity and `install.json` records
   plugin ownership. Deploy manifests, generated commands, endpoints, provider
   records, services, tasks, units, leases, and cleanup metadata carry the same
   identity or a verifiable receipt reference.
5. Child and remote processes receive an immutable context with marketplace,
   plugin, payload, runtime, state, endpoint, provider, log, cache, and
   repository roots. Launchers replace conflicting legacy root variables rather
   than inheriting them.
6. Generic plugin shims live in their owning payload and dispatch directly to
   the selected runtime. On activated-cell hosts, machine-global commands are
   limited to attributable project entry points with ownership receipts.
   Non-cell hosts retain supported user-global plugin commands, but consumers
   still invoke the selected installation's exact command. Installers never
   compete for a global generic plugin command last-writer-wins.
   Legacy project shortcuts call the exact installed user-side `agent-worktrees`
   binstub under the same resolved local-bin directory, carrying `--project`
   and the caller's arguments. They do not embed a checkout or payload path.
   Receipt-gated registration and update reconciliation migrate unchanged
   historical payload-pinned shortcuts automatically. Checkout-to-marketplace
   adoption additionally requires the same legacy runtime, plugin/repository,
   project identity, and a deploy manifest naming the selected payload and
   version; matching repository URLs alone do not authorize a transfer.
   Edited, foreign, and ambiguous launchers remain protected. Cell-scoped
   shortcuts continue to use their selected payload-local command.
   User-side shortcut bytes contain no payload identity and therefore require an
   ownership receipt; receipt-free recognition is limited to historical
   payload-bearing templates. Native installers publish the successfully
   activated runtime's manifest before shortcut registration or reconciliation.
   Intact interrupted journals for either supported resolver complete against
   their recorded owner and matching payload/user template after lineage
   admission, before reconciliation migrates the recovered shortcut.
7. Missing, ambiguous, or mismatched provenance fails closed. Same-cell sibling
   discovery is explicit, and a same-named peer from another cell is never
   selected through `PATH`, a wildcard installed-plugin scan, or a shared
   registry.
8. Legacy unqualified state is read only through an explicit compatibility
   resolver. Migration names the destination cell and writes ownership before
   legacy activation is quiesced; uninstall removes only receipt-matching
   artifacts.
9. Installation-cell activation is governed by default-off user-local policy.
   Policy records desired mode; a validated plugin activation receipt records
   the actual authoritative root. Enabling policy never creates a parallel
   runtime beside unattributed legacy state, and disabling policy never silently
   reactivates legacy writers after a cell is active.
10. Runtime selection is crash-consistent across the marker and deploy
    manifest. A durable installation transaction records the prior selection,
    validated completed target, receipt generations, and random transaction
    authorization before marker CAS. Bootstrap/retry finishes the target or
    restores the prior state; governance is rechecked before marker cutover and
    before service reconciliation.
11. Service-bearing cells separate passive instance evidence from active
    discovery evidence. A passive generation does not start/dequeue shared work
    or publish shared endpoint/running-version records before an ownership-checked
    pre-route promotion has made it read-ready. Namespaced deploy, promotion,
    and recovery require the live cell transaction receipt. Promotion requires
    the exact passive instance PID/version/installation identity and token;
    drain, undrain, and shutdown additionally bind that identity to the current
    route.
12. Cutover cleanup is installation-scoped and ownership-attested. Recovery may
    reconcile attributable passive/demoted instance receipts, but it never kills
    by process name or broad executable match; a completed transition leaves
    exactly one owned installation PID.

After canonicalizing the configured durable home, receipt validation requires
the physical path chain `marketplaces/<marketplace-id>/plugins/<plugin-id>` to
retain that exact hierarchy. Each component is one direct child of its
predecessor and none may be a symbolic link, junction, or other reparse point.
The canonical `namespace.json` and `install.json` receipt leaves likewise must
be ordinary files rather than links or reparse points.
Relocating an installation subtree therefore requires an explicit durable-home
configuration or management migration rather than an in-tree filesystem link.

### Snapshot provenance

A staged payload or snapshot directory is a location, not installation identity.
Before a snapshot can become input to provisioning, its producer publishes
`snapshot-provenance.json` at the exact canonical path
`<snapshotsRoot>/<snapshot-id>/snapshot-provenance.json` while holding the
marketplace genesis lock and then the plugin installation lock.

The sidecar schema is:

```json
{
  "schema": "copilot-extensions.snapshot-provenance",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "source": {
    "kind": "github",
    "canonical": "github:owner/repository",
    "ref": "",
    "fingerprint": "sha256:<full digest>"
  },
  "snapshot": {
    "id": "1.0.0",
    "root": "<absolute canonical snapshot root>"
  },
  "payload": {
    "root": "<originating absolute payload root>",
    "version": "1.0.0",
    "origin": "installed",
    "originReceipt": null
  },
  "namespaceReceipt": {
    "path": "<absolute canonical namespace.json>",
    "generation": 1
  },
  "installReceipt": {
    "path": "<absolute canonical install.json>",
    "generation": 1
  },
  "createdAt": "2026-01-01T00:00:00Z"
}
```

`snapshot-stamp` requires explicit context, expected marketplace/plugin
identity, both caller-observed receipt generations, and one portable snapshot
id. The producer must first materialize a non-empty snapshot directory beneath
the canonical `snapshotsRoot`; publication neither creates that directory nor
accepts a sidecar-only snapshot. It validates active receipts under both locks,
creates only the sidecar, and treats an existing valid sidecar as immutable and
idempotent. It never overwrites malformed or conflicting provenance.

`snapshot-validate` independently validates the normalized source and full
fingerprint against the canonical namespace receipt, validates marketplace,
plugin, payload, receipt path, and pinned-generation identity against the
canonical install receipt, and requires the sidecar to remain at its exact
cell-local location. Validation also requires at least one non-sidecar entry to
remain in the snapshot directory; this is an ordering/presence check, not a
content-integrity claim. The original payload path need not remain readable
after snapshot production; the canonical receipts and fingerprint are
authoritative. If either receipt changes, the sidecar is stale and cannot
authorize a later provisioning transaction.

Both actions are non-operative. They do not create a runtime slot, activate a
root, migrate state, cut over a marker, write a tombstone, or remove anything.
Malformed JSON, duplicate keys, a BOM, wrong known-field types, unsupported
versions, path escape, copied cross-cell provenance, or any identity mismatch
fails before sidecar replacement or provisioning.

Snapshot provenance shares the receipt threat model: it prevents accidental
cross-cell adoption, stale-generation reuse, and ambiguous ownership, but it is
not a cryptographic attestation of producer execution or snapshot contents. A
malicious process running as the same user can rewrite receipts and sidecars;
later provisioning must still enforce the canonical receipt chain and its own
content-integrity requirements.

### Runtime-slot ownership

A version directory is also a location, not installation identity. Before
payload files, completion markers, launchers, or services can be attached to a
runtime slot, a provisioning transaction must revalidate the canonical context
receipt and snapshot provenance under the marketplace genesis lock and then the
plugin installation lock. It may create only the exact canonical
receipt-defined versions-root chain and
`<versionsRoot>/<runtime-version>/` directory, and must publish this immutable
marker within the slot:

```json
{
  "schema": "copilot-extensions.runtime-slot-ownership",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "sourceFingerprint": "sha256:<full digest>",
  "runtime": {
    "version": "1.0.0",
    "root": "<absolute canonical runtime slot root>"
  },
  "snapshot": {
    "id": "1.0.0",
    "root": "<absolute canonical snapshot root>",
    "provenance": "<absolute canonical snapshot-provenance.json>",
    "provenanceSha256": "<full lowercase SHA-256 digest>"
  },
  "namespaceReceipt": {
    "path": "<absolute canonical namespace.json>",
    "generation": 1
  },
  "installReceipt": {
    "path": "<absolute canonical install.json>",
    "generation": 1
  },
  "createdAt": "2026-01-01T00:00:00Z"
}
```

The runtime version is one portable filesystem component. The slot, versions
root, and ownership marker must retain their exact canonical cell-local
locations and may not be links or reparse points. A matching existing slot is
idempotently reusable; a markerless, malformed, copied, linked, stale, or
conflicting slot fails without replacement. The ownership marker cannot
authorize a different marketplace, plugin, source fingerprint, runtime version,
snapshot, provenance byte sequence, receipt path, or receipt generation.

Creating a new slot requires the snapshot's pinned generations and payload to
match the current active receipts. After publication, a slot remains
attributable across later receipt generations so rollback is not stranded: its
marker must still match the immutable snapshot sidecar and stable current cell
identity, while the current namespace and install generations may advance but
may not regress below the pinned values.

Failed construction pins both receipt generations and the payload root/version
across candidate cleanup and reprovisioning. The Python provisioning API accepts
the paired `expected_namespace_generation` and `expected_install_generation`
arguments and rechecks them under the receipt locks before reusing or creating
ownership. A concurrent receipt publication invalidates the older constructor;
it cannot adopt the newer receipt's candidate.

Python and PowerShell publication prepare a hidden
`<versionsRoot-parent>/.runtime-slot-<slot-digest>-<nonce>/` sibling outside
`versionsRoot`, write `.runtime-slot-reservation.json` before ownership, and
use an OS-native atomic no-replace directory rename. If
another slot appears first, publication fails and preserves it. An interruption
outside normal in-process cleanup may leave the hidden sibling; it is inert,
lies outside canonical version-slot enumeration, and requires explicit
receipt-checked release rather than automatic deletion. Dependency-light Bash
reserves the final slot with atomic `mkdir`, writes the reservation receipt as
its first entry, then publishes ownership with a no-replace hard link.
Successful publication removes reservation evidence. A Bash interruption before
the first entry can still leave a markerless slot; it is never releasable.

The reservation has the exact ownership identity fields, changes `schema` to
`copilot-extensions.runtime-slot-reservation`, retains `version: 1`, and adds
`generation`, a random non-negative signed-64-bit integer. `slot-release`
requires explicit context, durable home, marketplace/plugin/runtime identity,
current namespace/install generations, the exact reservation root, reservation
generation, and SHA-256 of the observed receipt bytes. The root may be the
canonical final slot or its digest-qualified hidden sibling. Both shared locks
cover receipt, path, identity, contents, and current/LKG revalidation before
each deletion. Only a directory containing exactly that receipt is removed.
Completed, selected, LKG, non-empty, markerless, malformed, linked/reparsed,
foreign, and replaced targets fail closed. Generation drift returns
`revalidation-required`; absent replay returns `ready` with `released: false`,
without claiming that the absent target was previously owned.

The Python ownership, completion, interpreter and daemon identity readers
also recognize a short physical slot when its existing ownership receipt
binds the full logical runtime version to the exact ordinary directory.
The short name is derived from the logical version; a digest by itself is
not authority. An unreadable or conflicting short receipt refuses. On-disk
publication and activation still use the full version basename; `slot-cutover`
refuses a short-only slot without writing selectors. Legacy
shell readers are unchanged and must be qualified before any short-slot
writer is enabled. No existing slot is renamed, migrated or retired by this
reader support. For an installation that needs a shorter root now, choose
an explicit, absolute `COPILOT_EXTENSIONS_DURABLE_HOME` at install time;
changing it does not move an existing installation.

The prepared Source application's `--stage-short-application` mode is an
explicit construction opt-in. It builds and health-checks an unpublished
candidate, retains the full logical generation in ownership and completion,
and does not run setup/start callbacks or change launchers, current, or
last-known-good. Full-name and short candidates for the same generation
cannot coexist through this constructor; it refuses collisions and never
rewrites or cleans up an existing short candidate. Ordinary installations
continue to allocate full-name slots. The opt-in checks the Windows working
directory and interpreter/installer path limits before constructing, and
refuses an application root that is still too long. Short-slot activation
and retirement are not enabled by staging.

The slot-local retention bootstrap can open a short application slot only
when its ownership receipt binds the current logical selector to that
directory and the caller supplies the exact build identity. It leases the
logical generation and admits only that slot's interpreter environment. It
does not select a staged candidate, publish a global launcher, or reclaim a
slot.

The short-capable global launcher renderer bundles the same ownership reader
next to the entry point, using a fixed existing bootstrap outside the
application root after resolving its physical path. The short renderer and
reader must match independently verified construction inputs before the
bundle is rendered. It reads `current-version` and validates the bound physical
slot before invoking its command. Switching a selection back to a
last-known-good generation still uses `current-version`; the entry point
does not write either selector or implicitly choose a fallback. Legacy
global launchers remain unchanged and need no bootstrap interpreter to
dispatch. Source support for this renderer does not enable short activation,
retirement, or native rollout.

Slot ownership is non-activating. Publication does not write payload content,
`.install-complete.json`, `current-version`, `last-known-good`,
`installation-activation.json`, launchers, services, state, or tombstones. It
therefore proves only that one empty runtime slot is reserved for one validated
cell/snapshot transaction; later build-completion, cutover, health, rollback,
repair, and uninstall transactions remain separately gated.
`status: "ready"` means the ownership record is attributable, not that the
current installation is active; results expose `namespaceState`, `installState`,
and `slotEmpty` for later callers. A runtime version is an immutable build
identity and cannot be reassigned to another snapshot. Markerless or conflicting slots remain protected; only receipt-only
reservations are eligible for explicit release.

Slot provisioning allows up to 30 seconds to serialize under the shared
genesis and installation locks so slower dependency-light runners retain the
same contention behavior. The ownerless-lock initialization grace remains five
seconds.

The `slot-provision` / `slot-validate` primitive is available from the Python,
dependency-light Bash, and PowerShell installation-context runners with
cross-runner fixture coverage. Agent Machines and Agent Index expose explicit
installer adapter actions that supply their own plugin id, exact payload root,
and payload version; the caller must still provide the context receipt and
expected marketplace id. The slot transaction validates those expectations
against immutable snapshot provenance under the same receipt locks before
publication or reuse. The adapters derive the payload root from their executing
plugin payload and do not accept ambient self-stage metadata as an identity
override. These actions bypass the legacy mutation path and do not
make normal install or bootstrap context-aware. Every runner preserves
exclusive no-clobber reservation and fail-closed validation while using the
platform-appropriate publication primitive described above.

Expected generation arguments use unsigned ASCII decimal syntax, normalize
leading zeroes before comparison, and must fit the portable signed 64-bit range.

**agent-worktrees' own versioned-slot build lease** (`Enter-VersionedSlotLease`/
`_acquire_versioned_slot_lease`, a plugin-local OS-backed exclusive lock
distinct from the cell-root provisioning lock above) refuses to build into a
slot another live process is already constructing. A caller that needs to
tolerate ordinary contention rather than fail on first refusal uses the
bounded-wait wrapper (`Wait-ForVersionedSlotLease`/
`_wait_for_versioned_slot_lease`): it polls for the lease on a real wall-clock
deadline, configurable via `AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC` (default 180
seconds), with a poll interval via `AGENT_WORKTREES_SLOT_LEASE_POLL_MS`
(PowerShell, default 1000) or `AGENT_WORKTREES_SLOT_LEASE_POLL_SEC` (bash,
default 1). Only genuine contention is retried; any other failure of the
authoritative gate (permission/path/storage) fails immediately regardless of
the configured budget. The PowerShell adapter classifies the platform's native
lock errors: Win32 sharing/lock violations on Windows and EAGAIN/EWOULDBLOCK
on Unix; a Unix permission error must not be mistaken for contention.
Reaching the deadline without acquiring the lease fails the
build with an actionable error naming the env var to raise if builds routinely
take longer than the default.

An operative plugin adapter holds one cell-root provisioning lock across the
entire snapshot, slot reservation, venv/package build, completion, cutover, and
deploy-manifest publication transaction. Receipt primitives retain their own
short locks, but releasing those locks never permits a second caller to mutate
the same supposedly immutable slot during the build. First-use dispatch,
session-start bootstrap, and direct management calls enter through that same
outer lock. Payload snapshot publication stages into a uniquely owned sibling
below `snapshotsRoot`, copies the complete payload there, and atomically renames
that directory into the final version path before publishing provenance. A
temporary ownership marker remains until provenance publication and validation
complete. Retry may remove only a marker-proven final directory that still has
no provenance sidecar; a pre-existing, unowned, malformed, or conflicting
snapshot is never deleted or replaced.

Agent Index qualifies its runtime-slot identity by dependency profile:
`<payload-version>+host`, `<payload-version>+client`, or
`<payload-version>+unconfigured`. Its canonical `.install-complete.json`
retains exactly `version`, `completed_at`, `pid`, and `payload_hash`; the
separate immutable `.agent-index-runtime-profile.json` strictly binds
marketplace, plugin, slot root/version, role, and extras. A configured-profile
change therefore builds and selects another attributable slot rather than
mutating a completed same-version runtime.

POSIX virtual environments may use the standard slot-local `bin/python`
symlink. An operative adapter may permit only that interpreter leaf after the
slot ownership transaction validates, while also requiring an ordinary
`pyvenv.cfg`, a resolvable executable target, and an isolated
`agent_index.__file__` beneath the owned slot. This exception does not weaken
the general prohibition on linked or reparsed slot roots, parent directories,
receipts, package origins, or Windows interpreter artifacts.

After a successful plugin-level cutover, the adapter atomically republishes
`deploy-manifest.json` schema 4. Its `source` object records the most recently
reconciled payload provenance that bootstrap uses to decide whether a newly
loaded payload requires a forward update. Its `runtime` object independently
records the selected interpreter kind, version, slot path, interpreter path, and
the payload that selected it. A full provision advances both source provenance
and runtime selection. A marker-only historical rollback preserves `source`
while changing only `runtime`, so the next bootstrap does not silently reverse
the explicit rollback; a later different payload provenance still triggers
forward reconciliation. Missing, malformed, cross-cell, path-inconsistent, or
marker-inconsistent manifest data fails closed. A failed compare-and-swap does
not replace the manifest.

The same three runners expose explicit `slot-complete`,
`slot-completion-validate`, and `slot-cutover` transactions. Completion captures
strict build evidence into an immutable owned-slot receipt without selecting the
runtime. Cutover requires exact payload/snapshot identity, current
namespace/install generations, and a current-version compare-and-swap
expectation. It revalidates immutable completion under both receipt locks before
atomically replacing only the cell-local `current-version` and
`last-known-good` marker files. Both markers name the completed selected target:
last-known-good is the fallback when current-version cannot resolve, not a
rollback pointer. An already-current target is idempotent. Cutover changes the
versioned-runtime tier-1 selection inside the cell; `activated: false` means it
does not publish `installation-activation.json`. It does not mutate launchers,
services, manifests, payloads, or plugin application state.

Payload-invocation manifest version 2 is additive and leaves version 1
generation unchanged. Version 2 replaces `runtimeRoot` with
`legacyRuntimeRoot` and declares
`installationContext: "legacy" | "required"`. The generator accepts
`required` only for a runtime-bearing core `agent-*` identity present in this
suite's canonical marketplace; source provenance may still name an independent
marketplace carrying that same identity. Payload-only and unrelated identities
are rejected even when their manifests advertise commands, tools, runtimes, or
services.

Agent Machines is the first operative `required` adopter. Its payload dispatcher
uses legacy resolution unchanged when authoritative policy is absent or false.
It selects a cell root only from an active validated Agent Machines activation,
propagates that canonical context to the runtime, and never falls back to legacy
after requested-only, malformed, foreign-environment, maintenance, orphaned, or
generation-stale evidence. First-use and bootstrap reconciliation may build,
publish immutable completion, and cut over only inside an already-active cell;
neither path creates activation. Its fixed-identity `slot-cutover` installer
adapter supplies exact payload, marketplace, plugin, generation, and
current-marker expectations for forward update or explicit historical rollback.
Its explicit `cell-repair` and `cell-uninstall` actions are separate lifecycle
boundaries; neither accepts ambient authorization. Both shell adapters delegate
to one payload-local stdlib Python engine, require exact caller-supplied
payload/snapshot/runtime identity, namespace/install generations, and both
current/LKG expectations, and join the outer provisioning lock plus both receipt
locks.

Repair derives only schema-4 deploy metadata and the intended current/LKG
selection from existing validated immutable completion. It preserves
receipt-defined source provenance separately from historical runtime selection.
Agent Machines has no additional cell-local launch metadata to reconstruct.
Missing ownership/completion or snapshot evidence refuses repair; no payload,
snapshot, receipt, state/run/log/cache, service/task/endpoint, or external
resource is recreated.

Uninstall first preflights every artifact and refuses active activation, live
owned processes, or ambiguous evidence. Explicit deactivation is a separate
transaction. It clears selection by exact CAS before removing every validated
owned historical slot and snapshot, then derived deploy/launcher/run/log/cache
artifacts. Each deletion revalidates receipt generations, selection, ownership,
and the exact captured target and ancestors. POSIX venv interpreter links and
the exact `lib64 -> lib` scaffolding are removed as links, never followed;
other linked/reparsed artifacts refuse removal. Durable `state/`,
`namespace.json`, `install.json`, activation evidence, locks, and attributable
empty directory structure remain. Namespace GC stays separate. Repeated
uninstall returns `preserved`; drift returns `revalidation-required`, never
permission to delete a changed target.

### Installation-mode governance

This section is the normative authority for desired-mode policy, actual-mode
activation, legacy transfer ownership, and resolver status. The policy remains
binary: legacy is the default and namespaced installation is opt-in. Shadow
comparison is doctor-only; `shadow`, `new-only`, and other runtime modes do not
exist.

#### Canonical policy and maintenance home

Policy and user-wide maintenance state are pinned to the operating-system user
profile, independently of ordinary `HOME`, Copilot-home, or `--durable-home`
overrides:

- Windows uses `USERPROFILE`, resolved to its canonical physical path.
- POSIX uses the account home returned by the passwd database. `HOME` is
  accepted only when its canonical physical path is the same directory.
- WSL is a POSIX environment with its own passwd home. Windows and WSL never
  share policy, receipts, or roots by path inference.

The policy file is
`<os-user-profile>/.copilot-extensions/installation-mode.json`. A repository
`.copilot-extensions/` directory is never searched for user policy. An injected
policy path is allowed only for tests and an explicitly invoked management
command; it cannot authorize namespaced activation.

#### User policy schema

```json
{
  "schema": "copilot-extensions.installation-mode",
  "version": 1,
  "installationMode": {
    "enabled": false,
    "marketplaces": {
      "example--0123456789abcdef": {
        "enabled": true,
        "plugins": {
          "agent-example": {
            "enabled": false
          }
        }
      }
    }
  }
}
```

`enabled` fields are strict JSON booleans. Effective policy precedence is
plugin > source-derived `marketplaceId` > global > implicit `false`. Readers
and diagnostics retain whether the winning value was explicit `false` or
missing/default `false`. Plugin values are objects rather than bare booleans so
v1-compatible fields can be added later.

Within supported version 1, readers ignore unknown fields and writers preserve
them at every object level. They reject duplicate keys, malformed JSON,
incorrect known-field types, a wrong schema name, and invalid marketplace or
plugin ids. A higher unsupported version blocks activation, migration,
deactivation, cleanup, and other policy-changing operations. Doctor, explicit
repair, and already-activated runtime operation continue from the validated,
pinned actual root; an unsupported policy must not strand an active cell.
Writers use atomic same-directory replacement, UTF-8 without BOM, and LF.

#### Installation activation schema

Actual mode is recorded at
`<cell>/plugins/<plugin-id>/installation-activation.json`:

```json
{
  "schema": "copilot-extensions.installation-activation",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "mode": "namespaced",
  "state": "active",
  "environment": {
    "platform": "windows",
    "homeRealPath": "C:\\Users\\example",
    "wslDistro": null
  },
  "context": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\install.json",
  "namespaceGeneration": 1,
  "installGeneration": 1,
  "generation": 1,
  "legacy": {
    "disposition": "absent",
    "probe": {
      "declared": true,
      "result": "absent",
      "checkedAt": "2026-01-01T00:00:00Z"
    }
  },
  "createdAt": "2026-01-01T00:00:00Z",
  "updatedAt": "2026-01-01T00:00:00Z"
}
```

`mode` is `namespaced` or `legacy`; `state` is `active` or `deactivated`.
Version 1 accepts only the pairs `namespaced`/`active` and
`legacy`/`deactivated`.
`platform` is `windows` or `posix`; `wslDistro` is the exact WSL distribution
identity or `null`. `legacy.disposition` is `absent`, `quiesced`,
`retained-inert`, or `restored`; the recorded probe result is `absent`,
`present`, or `unknown`.

The activation is a monotonic record. Migration publishes
`mode: namespaced`, `state: active`. Explicit rollback/deactivation writes
`mode: legacy`, `state: deactivated` at `generation + 1`; it does not delete
the record. Cleanup is the only operation permitted to delete it, and only
after all companion ownership, rollback, service, task, lease, and tombstone
evidence has been cleared under the required locks.

Activation writes use compare-and-swap while holding the marketplace genesis
lock and then the cell installation lock. The fixed order prevents inverse
acquisition. While both locks are held, the writer revalidates `namespace.json`
and `install.json` and pins the caller-observed activation `generation`,
`namespaceGeneration`, and `installGeneration`; any mismatch returns
`revalidation-required` without replacing the activation receipt. Malformed,
overflowed, or foreign-environment activation receipts are never overwritten.
`revalidation-required` is a successfully constructed compare-and-swap result,
not a published activation: CLI callers receive exit 0 and must inspect
`status` and `activationChanged`. Publication requires both context receipts to
remain in `state: active`.
The environment tuple is exact. A Windows receipt never validates in WSL, one
WSL distribution never validates in another, and no roots are shared across
environments absent a future explicit sharing contract.

The shared activation CAS is a low-level explicit management primitive. It
records actual mode but does not create a runtime slot, migrate legacy state,
write the companion tombstone, launch a process, or authorize itself from
ambient policy or `COPILOT_EXTENSIONS_CONTEXT`. The caller must supply the
canonical context receipt explicitly. A migration or rollback caller remains
responsible for the larger lock and evidence transaction.

#### Legacy ownership tombstone schema

Migration writes `<legacy-root>/.installation-ownership.json`:

```json
{
  "schema": "copilot-extensions.legacy-installation-ownership",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "activation": {
    "path": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\installation-activation.json",
    "generation": 1
  },
  "environment": {
    "platform": "windows",
    "homeRealPath": "C:\\Users\\example",
    "wslDistro": null
  },
  "transferredAt": "2026-01-01T00:00:00Z",
  "attribution": {
    "kind": "explicit-legacy-attribution",
    "legacyRoot": "C:\\Users\\example\\.agent-example",
    "context": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\install.json",
    "items": [
      {
        "kind": "path",
        "identity": ".agent-example",
        "path": "C:\\Users\\example\\.agent-example"
      }
    ]
  }
}
```

The tombstone binds the legacy footprint to the destination cell and activation
generation. A tombstone whose activation is missing, unreadable, mismatched, or
foreign is `orphaned-transfer`: all writers fail closed and legacy operation
must never resume. Explicit rollback first publishes the next legacy activation
generation and only then clears the tombstone while holding both locks.
When a caller records explicit attribution details, `attribution.items`
enumerates exactly which legacy artifacts were claimed from which paths; absent,
ambiguous, linked/reparsed, or orphaned artifacts are preserved unchanged and
remain outside that list.

#### Deactivation record schema

Explicit rollback or deactivation writes
`<plugin-root>/deactivations/activation-<target-generation>.json`:

```json
{
  "schema": "copilot-extensions.installation-deactivation",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "context": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\install.json",
  "environment": {
    "platform": "windows",
    "homeRealPath": "C:\\Users\\example",
    "wslDistro": null
  },
  "target": {
    "kind": "legacy-attribution-rollback",
    "activation": {
      "path": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\installation-activation.json",
      "generation": 1,
      "mode": "namespaced",
      "state": "active",
      "namespaceGeneration": 1,
      "installGeneration": 1,
      "legacyDisposition": "retained-inert"
    },
    "tombstone": {
      "path": "C:\\Users\\example\\.agent-example\\.installation-ownership.json",
      "activationGeneration": 1,
      "transferredAt": "2026-01-01T00:00:00Z",
      "attribution": {"kind": "explicit-legacy-attribution"}
    }
  },
  "result": {
    "activation": {
      "path": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\installation-activation.json",
      "generation": 2,
      "mode": "legacy",
      "state": "deactivated",
      "legacyDisposition": "restored"
    },
    "tombstone": {
      "path": "C:\\Users\\example\\.agent-example\\.installation-ownership.json",
      "cleared": true,
      "clearedAt": "2026-01-01T00:10:00Z"
    }
  },
  "createdAt": "2026-01-01T00:10:00Z"
}
```

#### Legacy retirement record schema

Explicit compatibility retirement writes
`<plugin-root>/retirements/activation-<target-generation>--<retirement-id>.json`:

```json
{
  "schema": "copilot-extensions.legacy-retirement",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "context": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\install.json",
  "environment": {
    "platform": "windows",
    "homeRealPath": "C:\\Users\\example",
    "wslDistro": null
  },
  "target": {
    "id": "global-binstubs",
    "activation": {
      "path": "C:\\Users\\example\\.copilot-extensions\\marketplaces\\example--0123456789abcdef\\plugins\\agent-example\\installation-activation.json",
      "generation": 1,
      "mode": "namespaced",
      "state": "active",
      "namespaceGeneration": 1,
      "installGeneration": 1,
      "legacyDisposition": "retained-inert"
    },
    "tombstone": {
      "path": "C:\\Users\\example\\.agent-example\\.installation-ownership.json",
      "activationGeneration": 1,
      "transferredAt": "2026-01-01T00:00:00Z",
      "attribution": {"kind": "explicit-legacy-attribution"}
    },
    "health": {
      "kind": "example-runtime",
      "status": "ready",
      "reason": "cell-runtime-healthy",
      "checkedAt": "2026-01-01T00:15:00Z",
      "evidence": {"source": "test"}
    },
    "items": [
      {
        "kind": "path",
        "identity": ".local/bin/agent-example",
        "path": "C:\\Users\\example\\.local\\bin\\agent-example"
      }
    ]
  },
  "result": {
    "items": [
      {
        "kind": "path",
        "identity": ".local/bin/agent-example",
        "path": "C:\\Users\\example\\.local\\bin\\agent-example",
        "disposition": "removed"
      }
    ]
  },
  "createdAt": "2026-01-01T00:15:00Z"
}
```

Retirement is fail-closed and auditable. A wrapper or service artifact is
retireable only when the claimed tombstone still binds that artifact to the
current active namespaced activation and the destination cell contributes an
explicit `health.status: "ready"` report from its own validated runtime or
service health path. Missing or ambiguous ownership, unhealthy replacements,
and reappeared artifacts preserve the legacy surface unchanged.

#### Retention and deactivated cells

Phase 6's audit evidence is intentionally asymmetric:

- The legacy ownership tombstone is **temporary ownership evidence**. Explicit
  rollback clears the matching tombstone under the legacy lock and the cell
  install lock after publishing the next `legacy`/`deactivated` activation
  generation and its paired deactivation record. If the tombstone remains but no
  current namespaced activation can validate it, the result is
  `orphaned-transfer` and all writers fail closed.
- `deactivations/activation-<target-generation>.json` and
  `retirements/activation-<target-generation>--<retirement-id>.json` are
  **durable audit records**. The shared installation-context library has no
  age-based expiry, background cleanup, or rotation for either directory.
  Repeating the same explicit target reuses the existing record for idempotency;
  it does not rewrite or delete it.
- `installation-activation.json` is also retained across deactivation.
  Deactivation advances it to `mode: legacy`, `state: deactivated`; it does not
  delete the record or remove the cell's runtime artifacts. Cleanup is the only
  operation permitted to delete the activation record, and only after companion
  ownership and rollback evidence has been cleared under the required locks.

Operator shorthand may call this an "inactive cell", but the authoritative
evidence is the deactivated activation record. Diagnose it by reading
`installation-activation.json` first:

- `mode: legacy`, `state: deactivated` means the cell is no longer
  authoritative.
- `legacy.disposition: restored` means rollback restored the legacy footprint
  and cleared the matching tombstone.
- `legacy.disposition: absent` means the cell was deactivated only after the
  caller proved no tombstone remained and the declared legacy probe was absent.

The plugin root may still retain runtime slots, snapshots, logs, cache, and any
deactivation or retirement records until an explicit cleanup or uninstall path
removes the artifacts it owns. Deactivation alone is evidence publication and
authority transfer, not removal.

`target.kind` is `legacy-attribution-rollback` when the caller explicitly
clears a matching tombstone under the legacy lock and `cell-deactivation` when
the caller explicitly proves no tombstone exists. The record is keyed by the
rolled-back activation generation, so repeating the same explicit target is an
idempotent no-op rather than a second destructive mutation. The active
`installation-activation.json` still advances to `generation + 1`; the
deactivation record is the auditable companion that preserves the rolled-back
target, its prior mode/state, and whether a tombstone was cleared.

Legacy footprint is qualified by ownership. Present but unattributed state
blocks automatic activation for every cell. A valid tombstone attributing an
inert legacy footprint to another marketplace cell does not block a new,
distinct cell. Installers must not infer absence when no probe is declared.
Each runtime plugin's deploy/installation metadata declares all three lists:

```json
{
  "installation": {
    "legacyFootprint": {
      "paths": [
        "<profile-relative-or-absolute-path>"
      ],
      "services": [
        {
          "platform": "windows|posix",
          "manager": "<service-manager>",
          "name": "<service-identity>"
        }
      ],
      "tasks": [
        {
          "platform": "windows|posix",
          "manager": "<task-manager>",
          "name": "<task-identity>"
        }
      ]
    }
  }
}
```

Empty lists are explicit. A missing object or missing list produces probe result
`unknown` and is treated as footprint present. Probe outcome and time are
recorded in the activation receipt; detailed evidence remains diagnostic data.

#### Resolver result and precedence

Every installer, bootstrap, hook, reconciler, launcher, supervisor, repair,
uninstall, and cleanup caller consumes this result shape:

```json
{
  "schema": "copilot-extensions.installation-resolution",
  "version": 1,
  "marketplaceId": "example--0123456789abcdef",
  "pluginId": "agent-example",
  "environment": {
    "platform": "windows",
    "homeRealPath": "C:\\Users\\example",
    "wslDistro": null
  },
  "desiredMode": "legacy",
  "actualMode": "legacy",
  "status": "ready",
  "maintenance": {
    "state": "inactive",
    "scope": "none",
    "marker": null,
    "sidecar": null
  },
  "runtimeRoot": "<authoritative-absolute-root>",
  "context": null,
  "activation": null,
  "activationGeneration": null,
  "installGeneration": null,
  "reason": "policy-default-false",
  "policy": {
    "path": "<absolute-policy-path>",
    "authoritative": true,
    "state": "missing",
    "scope": "default",
    "enabled": false,
    "reason": "policy-default-false"
  },
  "legacy": {
    "root": "<absolute-legacy-root>",
    "probe": {
      "declared": false,
      "result": "unknown",
      "checkedAt": null
    },
    "tombstone": null,
    "disposition": "active",
    "ownerMarketplaceId": null
  }
}
```

All fields are present. For `provenance-blocked`, `marketplaceId`, `context`,
`activation`, `desiredMode`, `actualMode`, and `runtimeRoot` may be `null` when
no safe value can be established. An explicitly supplied or payload-derived
plugin id remains in `pluginId` when its exact filesystem-safe identity is
trustworthy even though marketplace provenance is not. Paths are absolute
canonical paths. `reason` is a stable machine-readable code and distinguishes,
among other cases, explicit false from implicit/default false.
`maintenance.state` is `inactive`, `active`, or `stale`;
`maintenance.scope` is `none`, `user`, or `plugin`.

`policy.path` is the selected absolute path. `policy.authoritative` is true only
for the canonical operating-system-profile path; an explicitly injected path is
reported as non-authoritative even when it has the same spelling. `policy.state`
is `missing`, `valid`, `invalid`, or `unsupported`; `scope` is `default`,
`global`, `marketplace`, or `plugin`. `legacy.disposition` is `active`,
`owned-by-current-cell`, `owned-by-other-cell`, or `orphaned-transfer`.

When more than one condition applies, status precedence is:

```text
invalid
> maintenance-blocked
> foreign-environment
> orphaned-transfer
> revalidation-required
> migration-required | deactivation-required | provenance-blocked
> ready
```

Callers authorize behavior by status and reason rather than reinterpreting
evidence. Long-lived callers pin activation and install generations and
revalidate them at each iteration boundary and immediately before mutation.

Syntactically valid `status` and `probe-legacy` invocations return a complete
resolution object and exit normally even when expected on-disk evidence is
corrupt. Malformed policy or activation is `invalid`; an exact environment
mismatch is `foreign-environment`; an invalid legacy ownership chain is
`orphaned-transfer`; changed pinned generations are `revalidation-required`;
and unresolved source identity is `provenance-blocked`. Exit 1 is reserved for
malformed invocation arguments, including invalid invocation-supplied JSON, or
for a failure so early that even the diagnostic environment/result cannot be
constructed.

#### Stable resolver reasons

The following reason codes are stable for version 1:

| Reason | Meaning |
|---|---|
| `policy-default-false` | No explicit winning policy value exists. |
| `policy-global-false`, `policy-global-true` | The exact global boolean wins. |
| `policy-marketplace-false`, `policy-marketplace-true` | The exact source-derived marketplace override wins. |
| `policy-plugin-false`, `policy-plugin-true` | The exact plugin override wins. |
| `policy-invalid` | Supported-version policy has malformed known fields, schema, identity, or JSON. |
| `policy-version-unsupported` | Policy uses a higher unsupported version. |
| `policy-injected-non-authoritative` | An injected policy was evaluated for diagnostics but cannot authorize activation. |
| `activation-required` | Authoritative policy requests namespaced mode, no activation exists, and a declared probe proves the legacy footprint absent. |
| `namespaced-active` | A valid active namespaced activation pins the actual runtime. |
| `migration-required` | Namespaced mode is desired while legacy remains authoritative and its absence is not proven. |
| `deactivation-required` | Legacy mode is desired while a valid active namespaced activation remains authoritative. |
| `provenance-blocked` | Marketplace provenance cannot be established safely. |
| `foreign-environment` | Receipt environment differs from the exact current platform/profile/WSL tuple. |
| `orphaned-transfer` | A legacy tombstone cannot validate its active destination ownership chain. |
| `revalidation-required` | A pinned namespace, install, or activation generation is no longer current. |
| `maintenance-active` | A marker has a valid, live, unexpired same-host owner. |
| `maintenance-stale` | A marker exists but its sidecar is missing, malformed, foreign-host, dead-owner, not-yet-active, or expired. |
| `legacy-owned-by-other-cell` | The legacy footprint has a valid ownership tombstone and cannot be mutated by this probe. |
| `legacy-active` | Legacy is the authoritative ready runtime and mutation is permitted. |
| `namespaced-requested` | A clean namespaced request must be activated explicitly; the legacy probe refuses mutation. |

Implementations may add a more specific stable invalid-evidence reason, such as
`activation-invalid` or `context-invalid`, without changing status precedence.

#### Durable runtime-root pointer (resolver-free consumers)

The September 2026 advisory `runtime-root` file is retired as a discovery
mechanism. It was keyed only by plugin name, could be overwritten by another
marketplace, and described a runtime/state directory rather than a callable
command. Neither diagnostic action publishes, modifies, or deletes that file.
Existing files remain untouched; cleanup is a separate explicit operation.

`status`, `probe-legacy`, and the importable `resolve_installation_mode` API
are non-mutating diagnostics on every supported platform. Their result schema,
ownership checks, and refusal semantics remain unchanged. Diagnostic success
does not authorize publication, provisioning, activation, or service startup.

Resolver-free onboarding checks its own payload command and installer, using
the same readiness criteria as that payload's session command catalog; it
never executes a shim to test availability or trusts an arbitrary existing
runtime directory. If its owning payload command is unavailable, onboarding
stays silent even when a legacy global command exists; it never directs a user
to an unavailable catalog entry. This does not remove or disable supported
legacy commands.

Session callers consume the owning plugin's exact catalog `argv`. Durable
out-of-session callers use explicitly ownership-bound stable launchers.
Neither uses a plugin-name-only pointer as an invocation contract. Publication
belongs to the corresponding explicit lifecycle or session-start boundary,
not a status query.

#### Effective-mode and status table

| Policy/evidence | Activation and legacy state | Effective result |
|---|---|---|
| File or `enabled` absent | No namespaced activation | desired/actual `legacy`, `ready`, reason `policy-default-false` |
| Winning value explicitly `false` | No namespaced activation | desired/actual `legacy`, `ready`, reason identifies the explicit global/marketplace/plugin false |
| Winning value `true` | No activation and a declared probe reports `absent` | desired `namespaced`, actual `legacy`, legacy root diagnostic-only; `ready`, reason `activation-required`. `probe-legacy` refuses mutation with `namespaced-requested`; only the explicit activation transaction may publish namespaced ownership. |
| Winning value `true` | No activation and the probe is present, unknown, or undeclared/incomplete | desired `namespaced`, actual `legacy`; `migration-required`. Legacy mutation remains allowed until the explicit two-lock migration publishes the matching tombstone and activation. |
| Winning value `true` | Legacy footprint has a valid tombstone for another cell | the distinct cell does not claim or mutate that legacy footprint. With its own declared `absent` probe it may report `activation-required`; the valid tombstone still makes `probe-legacy` refuse mutation. |
| Winning value `true` | Valid active namespaced activation for this cell | desired/actual `namespaced`, `ready` |
| Winning value becomes false or disappears | Valid active namespaced activation | actual stays `namespaced`; `deactivation-required` until explicit rollback |
| Any | Tombstone exists but its activation is missing, unreadable, mismatched, or foreign | `orphaned-transfer`; no legacy or namespaced mutation and never resume legacy |
| Any | Activation/tombstone environment differs from the current exact environment tuple | `foreign-environment`; fail closed |
| Any | Observed activation, namespace, or install generation changed | `revalidation-required`; restart resolution |
| Any | Marketplace provenance is unresolved or ambiguous | `provenance-blocked`; do not create or migrate a cell. When policy is genuinely missing/default-false and the legacy root is active with no ownership tombstone, `probe-legacy` may authorize only that legacy root's bootstrap or maintenance. |
| Malformed or invalid supported-v1 policy | Pinned actual root can be validated | `invalid`; retain that root for diagnosis, but block mutation except the explicitly defined repair path |
| Higher unsupported policy version | Valid active namespaced activation | `invalid`; keep pinned namespaced runtime and doctor/repair available, but block policy-changing operations |
| Higher unsupported policy version | No valid activation | `invalid`; create or migrate nothing |
| Otherwise ready | User or cell maintenance marker exists | `maintenance-blocked`; current runtime root remains diagnostic-only and new activity stands down |
| Otherwise ready | Marker exists without a live, valid sidecar owner | `maintenance-blocked` with `maintenance-stale`; never auto-clear |
| Otherwise ready | Remote target maintenance cannot be determined | `maintenance-blocked` with `maintenance-unknown`; treat target as quiesced and do not provision |

#### Migration, locking, and legacy rollout gate

Migration is one two-lock critical section: acquire the legacy plugin's existing
lock/lease and the destination cell installation lock, then hold both across
quiescence, state transfer, tombstone and activation publication, and final
verification. Failure to acquire either lock fails closed. Publication order
for a transferred legacy footprint must never expose namespaced activation
without its matching tombstone, nor clear the tombstone before a rollback
activation is durable.
An explicit attribution command may no-op when the same destination already owns
the tombstoned footprint, but it must never silently claim ambiguous or
orphaned legacy state.

At every iteration boundary and immediately before mutation, legacy and
namespaced long-running loops recheck maintenance, the tombstone, activation
generation, and install generation. Lease renewal is refused while maintenance
applies so work drains instead of extending itself.

Before either exemplar or any later cell-aware plugin becomes operative, every
legacy installer and bootstrap entrypoint for that plugin must call the shared,
dependency-light activation probe before mutation. The probe refuses mutation
on `namespaced-active`, `orphaned-transfer`, or applicable maintenance. This is
a rollout gate, not optional compatibility hardening.

The primitive exposes two read-only actions:

- `status` emits the resolution object and exits 0 for every constructed
  diagnostic result, including blocked and invalid statuses.
- `probe-legacy` emits the same object plus `allowMutation` and `probeReason`.
  It exits 0 only when legacy mutation is allowed, 3 for a deterministic
  governance refusal, and 1 only for malformed invocation or an unconstructable
  diagnostic result.

`probe-legacy` refuses valid namespaced activation, every valid legacy
tombstone, clean namespaced pre-activation, maintenance, invalid or foreign
evidence, orphaned transfer, generation revalidation, deactivation-required
state, and any other unsafe state. Unresolved provenance remains fail-closed
for cell creation and migration; the sole legacy-mutation exception is a
genuinely missing/default-false policy with an active, untombstoned legacy
root, because no namespaced ownership has been requested or published. It also
permits a ready authoritative legacy runtime and `migration-required`, because
legacy remains authoritative until the explicit two-lock migration transaction
publishes activation and tombstone ownership. Neither action creates, modifies,
or clears any file or directory.

#### Maintenance contract

`<os-user-profile>/.copilot-extensions/maintenance` remains a parser-free
existence gate. Its strict sidecar,
`<os-user-profile>/.copilot-extensions/maintenance.json`, contains
`owner`, `host`, `pid`, `reason`, `enteredAt`, and `expectedUntil`. A cell may
also be quiesced surgically with
`<cell>/plugins/<plugin-id>/maintenance` and sibling `maintenance.json`.
User-wide maintenance takes precedence over plugin-scoped maintenance.

Marker existence always gates first. A missing, malformed, ownerless, expired,
or dead-owner sidecar reports `maintenance-stale` and is never auto-cleared.
Read-only doctor/status remains available. Repair or maintenance mutation
requires an explicit authorization flag on the invoked management command;
environment variables and inherited context cannot authorize it.
The canonical Python primitive now provides explicit `maintenance-enter`,
`maintenance-status`, and `maintenance-release` actions. Entering maintenance
returns a random token recorded only in the sidecar; a management command may
proceed during applicable maintenance only when it presents that exact token,
and release removes the marker only when the token still matches the active
owner.

Remote dispatchers query target maintenance before provisioning. If target
state cannot be determined, they treat the target as quiesced and do not
provision, reconcile, ensure, or start anything.

The canonical dependency-light primitive lives in
`libs/installation-context/`. Its `stamp` operation creates or updates
`namespace.json` under the marketplace genesis lock, then `install.json` under
the plugin installation lock. Its explicit `activation-cas` operation acquires
those locks in the same order and publishes only a generation-pinned
`installation-activation.json`. Existing-receipt mutations require the
caller-observed generations and fail when they changed. Lock directories
contain attributable live-owner receipts; writers revalidate every held
ownership token immediately before atomic same-directory replacement.
`tools/sync-installation-context.py` keeps the future `agent-machines` and
`agent-index` exemplar copies byte-identical. Their installers do not call the
activation writer and remain on legacy runtime roots.

Payload-local command shims are generated from the canonical templates in
`libs/payload-invocation/`. Each adopting plugin commits a
`payload-invocation.json` manifest plus generated POSIX, PowerShell, and CMD
files under its own `bin/` payload. CI runs the generator in `--check` mode.
During the Phase 2 transition, a generated shim may resolve a legacy runtime
root only through its own payload's resolver; it may not scan marketplaces or
fall through to a same-named global command. Phase 3 replaces that legacy root
input with the installation context without changing the payload command.

`COPILOT_PLUGIN_ROOT` is the authoritative immutable payload location on
surfaces where the host supplies it. `COPILOT_PLUGIN_DATA` / `PLUGIN_DATA` is a
candidate mutable root only when the host proves that it is qualified by
globally distinguishing marketplace provenance; the variable's presence does
not replace installation identity, and not every plugin surface receives it.

> **Transition note.** Concrete `~/.agent-*` and `~/.local/bin/agent-*` examples
> later in this document describe the supported legacy/default layout on
> non-cell hosts. Those hosts need not retire that layout. Cell activation,
> migration, and cell-owned installer surfaces follow the cell contract above;
> supported default operation is not itself namespaced activation.
> Until an explicit installer or management caller wires activation and runtime
> selection, missing user policy means the legacy layout remains authoritative.
> Context receipts may be stamped without selecting the cell runtime, and the
> low-level activation CAS never invokes itself from ambient policy.

## Plugin update ≠ runtime install

### Shell-first update recovery

The installed project binstub still delegates with `--project <name>` to its
owned Worktrees front door. For `update`, that front door (including the
payload-local dispatcher) fetches the remote Manager bootstrap **before**
resolving a runtime, provisioning a venv, importing Python packages, or checking
an installed Manager's health. CMD reaches the same branch through its
PowerShell shim. Acquisition and bootstrap children remain caller-contained;
the entry does not detach or create a new console. Once the fresh host is
available, normal suite execution uses the existing durable update driver and
its finite caller-independent worker, not a second execution owner.
The existing Windows Git-sh front door selects that same native PowerShell
early entry before parsing registrations, preserving native `C:\...` roots
instead of interpreting them as POSIX paths. Only the helper filename is
converted with `cygpath`; source/root authority is not changed.
The PowerShell entry removes inherited Git repository selectors for the fresh
bootstrap rather than assigning empty values, and restores both their original
values and absence afterward. A present empty `GIT_DIR` still redirects Git.

The registered Manager root (or the existing explicit root/default when no
provider is registered) is preserved. The shell entry fetches the published
Main bootstrap by default. Explicit `WORKTREE_MANAGER_BOOTSTRAP_REPO` and
`WORKTREE_MANAGER_BOOTSTRAP_REF` environment values override only that transport;
an omitted field keeps its canonical default, and an empty, option-shaped or
control-containing value is refused. Manager's durable `config.toml` `[source]`
does not redirect this first fetch. The downloaded bootstrap reads that policy
once to select the Manager runtime repository/ref; absent fields keep its
canonical defaults. Service-runtime, marketplace-cell and test selections retain
their existing downstream owners and environment.
Neither selection reads `current-version`, an installed payload, or
`source_config.py`: a missing/corrupt selected runtime cannot disable bootstrap.
Runtime-source config is not rewritten, and an alternate selected control-plane
provider is not replaced.

GitHub sources with portable raw URLs retain the direct-download fast path.
Other SSH, HTTPS, file, absolute or relative local Git sources use a fresh
`git init`/exact-ref fetch/detached checkout in private per-attempt scratch, then
invoke that checkout's ordinary `worktree-manager/bootstrap.sh` or `.ps1`.
Relative filesystem sources are anchored before Git changes directories.
A failed raw download may retry **only the same bootstrap-transport Git source**, using
normal Git credentials. No arbitrary-host raw URL is invented. Missing Git or
native acquisition failures are explicit failures, not canonical-source
fallbacks. Repository-routing environment variables are cleared without
discarding credential/SSH inputs. The canonical bootstrap's source reader
supports basic and literal quoted values, including escaped quotes/backslashes
emitted by `source set`; unsupported/malformed runtime policy fails visibly
before prerequisite acquisition, staging or installation. An interceptor invokes
`--bootstrap-update update ...` without substituting its transport source for runtime
policy. The older `--repair-update <repo> <ref> update ...` form remains accepted
for older callers. An explicitly overridden bootstrap must support the new
source-free form; there is no fallback to installed runtime code on rejection.

Windows scratch is created atomically with a protected DACL, owner equal to
`WindowsIdentity.GetCurrent().User`, and explicit inheritable FullControl for
that SID (plus SYSTEM/Administrators). Both file and directory inheritance are
present; Owner Rights/default elevated ownership are not used. Existing paths
are never adopted. Native Git children use no-window, caller-contained process
launches with concurrent stdout/stderr drains. Each attempt cleans up only its
own scratch, while preserving argument boundaries and native exit status.

The fetched bootstrap uses the supported Manager runtime constructor. Before
publishing a Manager, fresh installer code checks existing command bytes against
the published ownership recognizer and validates registration/root identity,
preserving foreign commands. It repeats that admission after construction,
immediately before command/provider publication, so a newly changed owner is
not overwritten by a candidate prepared against earlier evidence.
Resident Manager activation remains inside the
constructed candidate's lifetime and selector-publication transaction. It runs
with the candidate's own interpreter and dependencies; a failed or refused
cutover restores the prior selectors and stops recovery before engine repair.
Skipping the redundant Manager fetch never skips daemon activation.

Before executing an incumbent core installer, the fresh Manager validates its
captured source, installation and local-environment owner using the fresh SDK.
It rehydrates the exact registered native origin at its stable payload path
through ordinary Copilot plugin acquisition, even when the old payload or
installer is missing or corrupt. The complete registration, source fingerprint,
materialized plugin and native installer are revalidated after acquisition;
neither an exit-zero message nor an unrelated fresh checkout establishes source
ownership. Registration choices are never rewritten or relabelled.
Historical snapshots can establish an incumbent owner, but the repair always
executes the refreshed native payload's installer; missing or damaged snapshot
installers are not dependencies of that repair.

The fresh Manager then repairs the core through its
supported, source-policy/ownership-admitted installer before running its normal
whole-suite `update` orchestration, without fetching a second Manager source.
Fresh update bootstrap admits that entire operation as one durable request,
retaining immutable Manager/SDK inputs before the existing finite worker starts.
Equivalent pending inputs and options may coalesce; active arrivals retain a
fresh later attempt because the suite can still discover moving marketplace
targets. Waiting observes the suite's final result rather than Manager
construction alone.
Prepared older source payloads remain installation inputs to the current
retained controller, not an assumption that they implement its private flags.
The same participant custody and saved automatic-policy scope span construction
and subsequent orchestration. Manual fence repair uses the existing explicit
authorization and preserves prior failure history without claiming native
cleanup settlement or overriding a live custodian.
Worktrees distinguishes a refused monitor handover with a positively settled
publication from an unfinished transition. After its actual owner completes
selector/manifest restoration or publication and helper settlement, it returns
a versioned `installation_refused` result and a nonzero exit status through
ordinary, repair and dev-mode callers. That failed request completes without
fencing later admissions; it does not certify runtime adoption. Missing or
invalid results, pending publication, cancellation and unconfirmed cleanup keep
their existing unknown-outcome fences. A failed dev release retains its claim.
For an admitted partial shared installation, Manager requests the native
update's private missing-runtime opt-in instead of running separate provision
and update lifecycles. The opt-in requires an explicit legacy root and an
existing lifecycle ticket; the ordinary ownership and publication-policy checks
still run before staging and before mutation. It retains the Git prerequisite,
creates only an ordinary missing runtime bin, and continues through the existing
full update body. A substituted file or reparse point is refused. Ordinary
update without the opt-in still refuses an absent runtime bin, and Manager
rejects an exit-zero repair that leaves it absent.
An explicit cell retains its canonical context, actual runtime
root and publication custody throughout repair; invalid or changed cell
ownership never falls back to the shared root.
The same applies when current activation selects that cell automatically:
recovery captures its canonical context before acquisition and carries it
through repair, installed-engine command resolution and the suite child's
environment without changing the caller's environment. An attributable native
payload and its canonical registration can identify a cell-only installation;
only legacy selection requires a shared deployment manifest. Fresh orchestration
re-resolves the repaired installation instead of reusing an inherited command
that still names an older shared slot.
Project arguments and the original invocation context cross the bootstrap.
The final engine `update` child uses that captured caller directory even when
fresh Manager bootstrap is executing from staging. A supplied
`AGENT_WORKTREES_UPDATE_CONTEXT` must name an existing absolute directory;
normal updates reject invalid context before durable submission and recheck
it at engine launch rather than registering or guessing a project for staging.
Other engine verbs retain their ordinary cwd.
Installing the Manager alone never counts as suite success: repair failures
and the eventual update's native exit status
propagate to the caller. `--no-manager`, read-only `--auth-report`, update help,
request inspection, interrupted-request settlement, and non-update commands
keep their existing dispatch behavior. Inspecting a durable request never
triggers fresh installation.
The Windows bootstrap waits for its constructed Manager observer in a
windowless, caller-contained child and returns that child's exit status.
It explicitly forwards the caller's standard streams, preserving interactive
console input and redirected progress/diagnostics.
If any forwarded stream needs the caller's existing console, that association
is retained, including mixed redirection and console-only stderr. Fully
redirected/windowless callers never allocate a new console.
Console association is determined from the native handle with `GetConsoleMode`,
not `isatty()`, which can also classify the Windows `NUL` device as a terminal.
It does not use Windows CRT process replacement as a completion signal;
POSIX retains process replacement.
An older global helper need not equal the newly fetched payload: admission
also accepts exact bytes from the prior installation's revalidated
`commandBinding` payload or selected source snapshot. The fresh canonical
ownership reader/builder validates that existing source/installation owner
without importing the installed application or writing a new receipt.
For an older schema-3 manifest without `commandBinding`, its existing
`source.path` is a candidate locator, not ownership by itself: the same
canonical source/mode validation and exact helper-byte comparison still apply.
Runtime repair captures that validated legacy owner in memory before native
source acquisition, then revalidates its current locator and owner before
effects. Automatic namespaced activation remains authoritative when present;
no legacy receipt is written merely to make capture succeed.
Unrelated bytes, missing ownership, indirect files, and inconsistent ownership records
remain refusals; helper evolution does not require a growing release-hash list.

The opt-in [real local-Git acceptance lane](testing/the-turn-key-runner.md#shell-first-update-real-local-git-acceptance)
uses harmless fetched bootstraps and actual project CMD/PowerShell/POSIX entries;
it is separate from required unit promotion and from production installation.

`copilot plugin update <name>` only refreshes the plugin's **marketplace
payload** — the cached source plus any skills/hooks/agents — under
`~/.copilot/installed-plugins/copilot-extensions/<name>`. It does **not** run the
plugin's runtime installer: the venv (`~/.<runtime>/.venv`), the `~/.local/bin`
binstubs, and any long-running service stay on the **old** version. Its
"updated successfully (vX → vY)" message refers to the payload only — the Copilot
CLI emits it and we cannot change it, so a runtime plugin can read "updated"
while its actual runtime has not moved.

The requirements below describe the **legacy plugin-owned runtime adapter
contract** for consumers that explicitly declare it. A Python project, console
script or `agent-*` name is not itself an adoption declaration. Independent
applications and services have their own installation owners; their Copilot
connectors do not need to acquire a legacy self-provisioning payload.
The [service-model target](../visions/plugin-services/README.md#connector-only-plugin-payloads)
separates backend implementations and installation inputs from plugin delivery.
Existing declared adapters retain their source, hook, activation and
materialized-byte contracts until their separately governed migration.

For a plugin that adopts this legacy contract:

- A plugin that ships **only** skills, hooks, extensions and/or agents needs no installer:
  `copilot plugin update` fully deploys it.
- A plugin-managed runtime that adopts this contract **must** ship:
  1. matching `scripts/install.{ps1,sh}` or `scripts/init.{ps1,sh}` entrypoints
     implementing this contract, and
  2. an **install skill** an agent can trigger to deploy/refresh that runtime
     **from the source folder** after a payload update. The skill's job is to run
     the plugin's manifest-selected canonical entrypoint with its documented
     reconcile action (for example, `install.* update` or `init.* --force`) from
     the source dir (the marketplace plugin dir, or a local checkout — see
     [Source = where the installer runs from](#source--where-the-installer-runs-from-no-flag)).
     Existing examples: `agent-worktrees:copilot-extensions-setup` (agent-worktrees +
     agent-bridge), `agent-codespaces:codespaces-setup` (agent-codespaces), `agent-containers:containers-fleet`
     (agent-containers).

  A Python runtime that exposes an agent-facing command additionally
  ships:
  3. `payload-invocation.json` plus its generated POSIX, PowerShell, and CMD
     payload-local command shims, and
  4. an attributable `sessionStart` hook for `emit-command-catalog`, plus
     `bootstrap-check` unless `payload-invocation.json` explicitly declares
     `"sessionStartBootstrap": false`. That exception is for repository-gated,
     explicit-first-use runtimes whose session start must remain non-mutating;
     their catalog and payload dispatcher must share the same fail-closed
     activation gate.

Within this payload-local contract, each command belongs to its implementing payload. Skills consume
the owning plugin's exact catalog `argv`; they do not hardcode another plugin's
path or discover a same-named command through `PATH`. The command glossary is
static invocation context, not a snapshot of live worktrees, sessions, leases,
or service health. See
[`patterns/runtime-agent-plugin.md`](patterns/runtime-agent-plugin.md).

So the full deploy of a runtime plugin is two steps — a payload refresh **then**
its runtime installer — but **you do not run them per plugin by hand.** The
unified **`<repo> update`** (`agent-worktrees update`) performs BOTH for **every**
registered plugin at once: it refreshes each payload (the `copilot plugin
update` step, invoked for you) and then runs each runtime's installer + cutover,
and fast-forwards the anchor checkouts. This contract exists precisely so
`update` can orchestrate that self-contained per-plugin flow uniformly; the
per-plugin install skills below are its internals (and a local-testing /
recovery path). Never hand-copy source into the deployed runtime dir — that
bypasses the venv sync, binstub/SAC handling, `_build_info.py` stamping,
manifest, and service restart (see "What NOT to Do" and "Deploying: one command
— `<repo> update`" in `CONTRIBUTING.md`).

> **Runtime reconcile is version-keyed; `--force` overrides it.** `update` runs a
> plugin's runtime installer when its deployed runtime version differs from
> the freshly-refreshed payload version, or a matching manifest lacks its
> selected completed runtime and interpreter. Equal versions retain the quick
> skip only after the owning payload's read-only generation/completion helpers
> confirm that footprint. A fallback slot cannot stand in for a broken current
> selector; selector-free real legacy venv directories remain supported, but
> symlinks and Windows junctions cannot certify that fallback. An unavailable or
> unsuccessful footprint probe reaches the normal installer rather than
> certifying currentness or requiring a separate recovery command. This is
> footprint validation, not a package-import or service-health guarantee.
> Bridge always reaches its serving-reconciliation installer, even when its
> build is current. `--force` re-runs every enabled plugin's runtime installer
> regardless — the escape hatch for a same-version content drift (a dev checkout,
> or a marketplace artifact whose version stamp lagged the code). This covers
> **every** enabled runtime plugin, not just agent-worktrees and the
> `modules.json` services, so a runtime like agent-codespaces can no longer have
> its payload refreshed while its venv silently keeps serving stale code
> (dotfiles #1025). The per-PR **changefile-presence guard**
> (`check-changefile-presence.py`) makes the same-version-drift case rare in
> the first place, so `--force` stays a last resort.

Containers' marketplace `base` and `provider-exec` generations use their owning
profile selector rather than the generic unprofiled package-version rule.
Changed desired profile still reaches its installer; prepared-source profile
qualification remains separate.

The explicit updater collects the engine, selected modules and other required
registered runtime commands once after payload acquisition. Before launching
any runtime installer, its `runtime_preflight` checks the whole selected set's
installation ownership/root, machine gate, version/force decision, installer
and interpreter availability, and effective deadline. Execution uses those
collected arguments, environment snapshots and roots rather than repeating
discovery after the engine has already changed. Required preflight failures
name their targets and stop all runtime installation and local integration.
Read-only installation inventory reports version/support facts without these
footprint probes; its `updatable` field is not runtime-readiness evidence.
Actual targeted updates validate the footprint before and after acquisition.
Intentional exclusions and already-current runtimes do not require unused
installers; existing module update/install fallback and cell-specific invocation
contracts remain intact.

A failed legacy module update whose installer result confirms the target receipt
was published retains its original nonzero outcome. It does not retry `install`:
published runtime bytes do not prove successful serving activation, and another
installer invocation must not mask that failure. The existing install fallback
remains available when the failed update did not confirm the target receipt.
Prepared-source execution remains outside this legacy fallback.

This is a cheap configuration preflight, not dependency admission, a retained
prepared candidate, or a readiness/activation transaction. The installers still
own their combined construction and activation, live revalidation and recovery.
The pull-free, cache-aware session-launch reconciler remains a separate path.

Payload recovery attempts a target at most twice, with a 240-second attempt
budget and a 120-second cap per command. A retry uses the remaining budget,
re-inspects that target's installed payload and waits one second after an
explicit connection/reset, temporary DNS, gateway or Windows sharing/lock
failure. It does not revisit successfully acquired peers. A matching plugin's
explicit "not installed" ledger error may instead select the existing
activation-preserving install path; arbitrary failed updates no longer
authorize an install fallback. The engine's own acquisition stays update-only.

Authority, permissions, source-policy, integrity, certificate and unknown
failures stop without automatic retry. Numeric OS errors use the same
host-aware matchers as update outcome classification, including localized
permission refusals. An install wrapper's OS error is terminal because it may
be activation restoration failing, not a retryable spawn failure.
The canonical activation-state owner first retries restoration itself once
after one second for an explicit Windows sharing/lock error (32/33), including
a wrapped state-read error. It reuses the original activation snapshot, not the
post-install state, and never replays the command. Partial settings restoration
is retained while inventory restoration is retried. Permission errors, malformed
state and exhausted restoration still propagate as failures.
Windows payload updates and inventory installs run in a required, non-breakaway
Job through the existing process owner. On every exit, including an owner
deadline, that owner terminates the Job and positively queries zero active processes, then drains
and reaps the root within one thirty-second cleanup grace. That grace is
reserved inside the remaining acquisition budget. Only an update's confirmed
owner timeout may retry, within the same two-attempt limit; captured authority or
integrity refusals still stop. A CLI exit code 124 alone is not proof of an
owner deadline. Failed termination, accounting or output drain is an explicit
cleanup failure and cannot license replay. Native spawn errors retain their
codes and existing diagnostic/retry handling.
The strict child receives the auth session's exact command-scoped environment,
including an explicitly empty environment; it never substitutes global state
for that snapshot. Auth usage is retained for a launched child even when
cleanup fails, but a refused launch does not claim credential use. Post-launch
I/O errors are cleanup failures, not retryable spawn contention.

Windows inventory installs additionally retain their original activation
snapshot through canonical `plugin-activation` preservation, under one
operation-scoped shared lease for the resolved Copilot home. A durable
quiescence witness follows positive Job cleanup and root reap/drain before
restoration begins. Later invocations finish only witnessed restoration,
verify both activation postconditions and clear the record before capturing
another snapshot or launching a command. A partial restoration retains the
original snapshot, refreshed inventory and unrelated settings. A pre-witness
interruption stays blocked even if its parent PID is gone. Invalid or foreign
records and unverified cleanup never authorize another writer.
Every Windows acquisition enters this custody before auth refusal or
update/install selection and holds it through the target's attempts. A payload
already copied by the interrupted install therefore cannot bypass restoration
by selecting update. Original-state recovery itself needs no remote credentials.
Update-only custody does not capture a new install snapshot.
Snapshot and settlement-witness publication retry explicit Windows lock errors
32/33 once, against the same transition and original snapshot. The possible
witness-publication delay and final restoration backoff are reserved inside the
existing target budget; prior recovery time reduces the remaining command
allowance. This coordinates participating preservation calls, not unrelated CLI/user writers, and provides
process-interruption recovery rather than universal power-loss durability.

Install timeouts still stop: confirmed cleanup may permit restoration but
automatic install replay remains disabled. An install's watchdog exit 124
cannot retry even when its output also contains a transient marker; captured
timeout refusals retain precedence. POSIX timeouts also stop: the current
session owner intentionally permits detached daemons to survive and cannot attest
the entire payload writer tree. Existing runtime-installer daemon/breakaway behavior
is unchanged; the strict contract is opt-in for Windows payload acquisition.
Retried failures remain advisory attempt history; the final required outcome
decides the run. This is in-run recovery, not a persistent acquisition
checkpoint or permission to retry combined runtime activation.

From a source checkout on an interactive Windows desktop, run
`tools/run-tests agent-worktrees --test-file tests/test_update_payload_windowless.py`
for the opt-in live launch regression. It observes two `pythonw.exe` parent
cycles with real console descendants, requires no new visible windows or
foreground transitions, forces owner deadlines and checks native child handles
are signalled. A missing observable desktop is reported as unavailable, not
headlessness proof. This host-dependent case is outside the fast guard lane.

### What the marketplace vendors (copied vs loaded)

`copilot plugin update` copies the **entire git-tracked plugin folder** — the
`source:` path in `.github/plugin/marketplace.json` — into
`~/.copilot/installed-plugins/copilot-extensions/<name>/`, **not** just the
skill/agent subfolders. Everything committed under the plugin dir travels:
`skills/`, `src/`, `scripts/`, `docs/`, `tests/`, `bin/`, `extensions/`,
`plugin.json`, `pyproject.toml`, `README.md`, … The **only** exclusions are the
gitignored build/cache artifacts (`.venv/`, `build/`, `uv.lock`,
`.pytest_cache/`, `.ruff_cache/`). (Verify on any machine: compare a plugin's
repo folder to its installed dir — a runtime plugin's `docs/` and `tests/` are
present in the install even though neither is needed to run it.)

Two consequences worth separating:

- **Copied ≠ loaded.** The whole tree lands on disk, but `plugin.json` governs
  what the CLI **loads into a session**: the declared `skills` paths, `hooks`,
  and any auto-discovered `extensions/`. A plugin's `docs/` (and `tests/`) ride
  along in the payload but are **reference material** — read by an agent or user
  who navigates to them (in a checkout or at the install path), not injected into
  session context. The runtime-operative content an agent actually loads is the
  plugin's `skills/`.
- **A plugin carries its own copy; version-bump by where the file lives.** Each
  payload is vendored **independently and self-contained** — a plugin must not
  reference another plugin's files or a repo-root path at runtime; put anything it
  needs inside its own folder. It follows that:
  - a file **inside a plugin folder** (including that plugin's `docs/`) **ships in
    its payload**, so changing it **requires that plugin's version bump** (the
    marketplace detects updates by version — an unbumped change is silently
    skipped);
  - a **repo-root `docs/`** file (this contract, `harness-runbook.md`,
    `architecture.md`, `plans/`) is **not** part of any plugin payload — it is
    fetched by URL or read in a checkout — so changing it needs **no** version
    bump.

### Automatic reconciliation at launch (`runtimeScope`)

`agent-worktrees` closes this gap automatically for **repo-adopted** plugins.
When a session launches in a repo whose `.github/copilot/settings.json`
`enabledPlugins` enables `<name>@copilot-extensions`, the launcher runs
`agent-worktrees reconcile-plugins`, which:

1. ensures each enabled plugin's **payload** is installed (and refreshes it on a
   throttled cadence), and
2. ensures its **runtime** matches the installed payload version — comparing the
   payload `plugin.json` `version` against the runtime
   `~/.<name>/deploy-manifest.json` `source.version`, and running the plugin's
   own `scripts/install.* update` (or `init.*`) only on drift.

For a plugin that vendors the installation-context library, reconciliation
locates and validates that plugin's active core-marketplace `install.json`
receipt before running its installer. The child process receives that exact
receipt through `COPILOT_EXTENSIONS_CONTEXT`; caller payload roots, Python
paths, and any foreign plugin context are removed. A missing or invalid receipt
blocks that plugin's mutation with an explicit diagnostic rather than falling
through to an unattributed legacy root.

Automatic runtime actions also use one read-only source/freshness decision
across reconciliation, Worktrees staging, pre-launch planning and immediate
execution admission. A payload older than either the deployed or serving
package cannot replace it. A different local source or a source-qualified
runtime without the same payload receipt requires an explicit selected-source
update, including when package versions match. Missing or malformed required
evidence produces a recovery diagnostic, not permission to deploy.
Older standalone manifests that predate source-kind metadata retain their
version-guarded compatibility path; a present invalid source kind or lost
selected-runtime manifest does not qualify as that legacy case.

Newly prepared actions retain their payload manifest, complete construction-input
fingerprint, runtime source receipt, deployment manifest, selector and relevant
serving identity facts. Construction inputs include transitive declared local
package sources outside the payload directory; missing declared inputs refuse.
Generated environments/caches/build output are excluded; ordinary staging keeps
its existing curated staleness fingerprint. Versioned
roots additionally use the owning payload's canonical `resolve-python` primitive
to observe current, last-known-good or newest-complete selection. Its caller-owned
read-only child has a fifteen-second deadline and 64 KiB per-stream limit;
unversioned legacy roots need no extra child. Named and packaged primitives retain
the exactly-one-resource contract.

Selected package/profile/source facts must agree with the deployment manifest.
Only canonical generated source/repair suffixes are removed for package-version
comparison; raw source and generation identities remain separate. Execution
re-reads the captured facts and rejects a changed decision before invoking the
installer. After its own successful payload acquisition, the reconciler defers
that service's runtime action to the next available normal planning pass instead
of reporting the expected acquisition change as an execution failure.
Older cached actions without a snapshot still undergo the current source/freshness
decision. Publication policy, installation scope and the installer's
construction/activation admission remain independent.
These automatic-action guards do not constrain explicit `update` or its
authoritative recovery path, disable marketplace content refresh, or suppress
unrelated hooks. They do not prove installed service convergence.

Installation-mode probes and explicit-context validation in read-only launch
preflight invoke the owning payload's portable
`installation_context.py` with the running runtime's Python in isolated UTF-8
mode, with explicit UTF-8 output decoding, including on Windows. Windows still
requires its native helper to be present and uses it for older payloads without
the portable helper. Selected-context validation retains the existing
same-plugin payload-root and cross-plugin expected-cell-root constraints,
fresh receipt checks and fifteen-second deadline. Both helpers explicitly
produce UTF-8 JSON, so context validation must not decode a non-ASCII root
using the caller's locale. Probe failures
remain explicit failures, never reasons to fall back to another authority.
Pre-launch configuration omits foreign control-plane PR overlays, which do
not participate in bootstrap-service selection; ordinary PR operations retain
their full configuration.

A plugin declares whether — and where — its runtime should be reconciled via a
**`runtimeScope`** field in its `plugin.json`:

| `runtimeScope` | Meaning |
|----------------|---------|
| `none` | The reconciler never touches the runtime. Use for skills/agents/hooks-only plugins **and** plugin-contributed extensions whose payload *is* the runtime (e.g. `context-handoff`). A plugin that ships a runtime installer (`scripts/install.*` or `scripts/init.*`) must not declare `none` -- `tools/check-install-contract.py` rejects it, because neither the launch-time reconcile nor `update` would ever rebuild that runtime. |
| `universal` | Reconcile the runtime on **every** machine that enables the plugin (e.g. `agent-worktrees`, `agent-ssh`). |
| `machine-gated` | Reconcile the runtime only on machines in the plugin's allowed set (e.g. `agent-bridge`, `agent-codespaces`, `agent-containers`, `agent-mcp`). |

The unified updater resolves machine identity from layered local configuration,
then canonicalizes that identity against the enabling repository's registry.
It does not replace an explicitly configured execution space with hostname-only
inference; missing required configuration or failed detection blocks preflight.

The same scope governs the unified `update` flow: `update` rebuilds a
`machine-gated` runtime only where the machine gate described below permits it
(the same `runtime_allowed` decision), resolving the gate from the repository
that enables the plugin, and
reports any other machine as `SKIPPED (not allowed on this machine)` -- even
under `--force`, which re-deploys only runtimes this machine may run.

The install-contract guard exercises the real policy, gate, registered/module
planners and execution barrier with isolated configuration and installer
boundaries. It covers both platform plans, forced updates, enabling-repository
selection, missing manifests and detection failures without importing an
installed runtime or executing an installer. Source-mutation regressions in
the existing guard suite prove that bypassing these decisions fails the guard.

The reusable installer/readiness contract for `machine-gated` plugins is defined
by [`patterns/installer-readiness-modules.md`](patterns/installer-readiness-modules.md)
and implemented by `libs/installer-readiness/`. A participating plugin points
`plugin.json` `installerReadiness` at one bounded payload manifest. That manifest
either publishes installer/readiness modules or intentionally declines with a
reason; omission is an error. For eligible runtime-bearing `agent-*` plugins in
the `copilot-extensions` marketplace, discovery may join the module to a
validated installation-cell receipt. Every other plugin remains outside the
cell system. Discovery resolves only payload-local scripts or commands declared
by the owning `payload-invocation.json`--never an installed-cache convention or
`PATH`.

The base contract validates and plans but does not execute installers, interpret
machine-gate policy, or summarize a run. Plugin-specific declarations and the
out-of-plugin consumer are separate adoption slices. Until those declarations
land, the existing reconciler below remains the operative behavior.

The machine set for `machine-gated` plugins is **not** hard-coded in the plugin:
the reconciler reads it from a **control-harness gate manifest** — by default a
file named `external-repos.yaml` (`repos.*.services[].{name, deploy_machines}`),
resolved from the current repo first and then, if a gate anchor repo is
configured, from that repo via the repos registry. Both knobs are **pluggable**
via environment variables — `WORKTREE_GATE_MANIFEST` (the filename) and
`WORKTREE_GATE_ANCHOR` (the anchor repo name) — so any control harness can point
the gate at its own manifest; the defaults (`external-repos.yaml`, anchor
`private downstream reference repo`) match this repo's reference facility. With no gate info
available because no gate manifest exists, enabling the plugin permits its
local runtime. A present manifest remains authoritative: omitted plugins or
machines are skipped.

Deployment selectors may name the canonical physical machine shared by its
declared environments. Update and launch reconciliation resolve a registered
execution ID through the same `machine_transport` physical/environment map;
custom execution keys and physical names ending in platform-like suffixes are
not rewritten. Update and deferred launch planning select the target repository's
project configuration explicitly, without changing the resident's active project.
That configuration follows both execution detection and physical projection, so
a stateless harness retains its declared knowledge-overlay machine registry.
Machine-local registry sources use that target project's configuration root,
never the resident's unrelated or cleared active project.
Registry lookup prefers checkout-local data. If absent, a linked checkout may
use its configured owning anchor's registry/overlay only after Git confirms that
ownership; plugin settings and deployment gates still come from the launch path.
Exact execution-ID selectors remain compatible and select only
that execution address. Unknown names retain exact-match behavior, while
ambiguous or conflicting registry selections refuse. This deployment decision
does not change installation identity, native/guest locality or record ownership.
Reconciliation is local and version-keyed, so a re-launch with no version change
does ~no work; the network payload refresh is throttled via a small cache under
`~/.agent-worktrees/`. Opt out per session with `WORKTREE_NO_RECONCILE=1`.

> **Headless caveat.** This runs only on **interactive** launches.
> `copilot -p --autopilot` (an autopilot/headless harness) does not merge repo
> `enabledPlugins`, so harness machines still need required runtimes installed
> globally, out-of-band.

> **Windows caveat — prefer a local checkout.** When a plugin is loaded in the
> running Copilot session, `copilot plugin update <name>` can fail outright on
> Windows: the live CLI holds handles inside
> `~/.copilot/installed-plugins/copilot-extensions/<name>`, so the update's
> rmdir hits `EBUSY` and not even the payload refreshes. The reliable path is to
> run the plugin's `scripts/install.* update` from a **local checkout** of this
> repo (which flips `source.kind` to `local`); the install skill should drive
> that. A future wired-in install hook would have to tolerate this loaded-plugin
> lock (e.g. an out-of-process staged swap).

## The flow (all plugins)

```
uv venv  ~/.<runtime>/.venv
uv pip install [--reinstall-package <pkg>] "<plugin_dir>"   # NON-editable
            └─ resolves deps from pyproject.toml (pyyaml, ssh-manager, …)
stamp _build_info.py  →  INTO the installed site-packages copy (after install)
binstub  ~/.local/bin/<name>.ps1 (+ .cmd fallback)  →  signed venv python -m
write deploy-manifest.json  (schema_version 3, source block, atomic temp+move)
```

Non-editable applies to the complete deployed dependency graph, including
explicit development generations. Canonical source references may use
`editable = true` to locate libraries in a source checkout; deployment must
still install noneditable wheel content rather than references to those source
directories. The canonical installer dependency CLI
refuses explicit editable operands, including requirements-file entries, and
non-copy link modes. It freezes editable source mappings in private retained
metadata and supplies `--link-mode copy` to UV only when the caller has not
already supplied it; `uv pip install` does not accept
the global `--no-editable` option. The Python constructor uses the same
non-editable retention mode, verifies installed origins and permits ordinary
immutable wheel-cache hardlinks as described in the source-wheel cache contract
below.
Static admission recognizes the standard UV, setuptools and pywin32 bootstrap
import hooks with their required slot-local modules, without executing them.
Completion rejects symlink/reparse redirection, editable origins and escaping
path hooks, not an ordinary file merely having another hardlink. Cache content
is never modified in place; cache retirement unlinks its own names without
invalidating installed files. Never refresh an existing completed
editable environment in place: construct and qualify a distinct immutable slot,
then perform the authorized selection/cutover. These rules do not authorize a
host migration or waive an adopter's construction and lifecycle acceptance.

The shared completion publisher also inspects the installed environment without
executing its interpreter or import hooks. Both new completion and completed-slot
reuse refuse editable origin metadata, editable finders, egg links, linked package
files, system site-packages, and path hooks that escape the slot. Executable `.pth`
hooks must be the exact supported UV or setuptools bootstrap with its installed
module present; unknown executable hooks refuse rather than running to discover
their effect. Completed-slot refusal reports `health-repair-required` and preserves
its contents and the active selector. This is deployment admission, not permission
to rewrite a published environment or a replacement for installed-origin and
lifecycle qualification.

> **Immutable-versioned layout (dotfiles #581 — the default; enforced).** The
> `~/.<runtime>/.venv` above is really an **immutable, versioned** layout: each
> version is built into `~/.<runtime>/versions/<version>/`, and the active one is
> published by a `~/.<runtime>/current-version` **plain-text marker file**. The
> installer re-points its **version-pinned binstubs** (+ scheduled task / deploy
> manifest) straight at `versions/<version>/…`, so `update` builds a new version
> dir and **republishes the marker** instead of mutating a live venv (binding
> invariant *Runtime installs are immutable and versioned* — see
> [`patterns/README.md`](patterns/README.md)). **On Windows there is no junction at
> all** — a reparse point was blocked by RedirectionGuard (WinError 448) on managed
> devices, so the marker + pinned binstubs replace it; **on POSIX** the marker is
> equally authoritative — the runtime is resolved **directly from it** via the
> canonical resolver (`versioned_runtime.resolve_python` /
> `libs/versioned-runtime/resolve-runtime.sh`), with **no `venv`/`.venv` link in
> the resolution path** (the retired stable-link; uniform marker-only resolution,
> effort `uniform-runtime-resolution`). This is the
> **only** layout for every Python runtime plugin, on both OSes: the installers
> are **always versioned** and the `AGENT_<NAME>_VERSIONED` /
> `COPILOT_EXT_NO_VERSIONED` opt-out (and the legacy in-place-venv fork it
> selected) are **retired**.
> `tools/check-install-contract.py` (run in
> CI) **enforces** it: every runtime ships a `versioned_runtime.py` primitive
> **byte-identical to the canonical source**
> (`libs/versioned-runtime/versioned_runtime.py`, vendored in by
> `tools/sync-versioned-runtime.py`) and wires the `install-contract:v3
> versioned-venv` block. The venv is still `uv pip install`ed exactly as below;
> only *where* it lives and *how* it is activated change. The per-plugin installer
> points its venv/binstub/manifest at the slot the primitive returns.

The canonical Python API additionally supplies OS-backed
`construction_lease` and shared `retention_lease` lifetimes. Builders transfer
to candidate retention before releasing construction; completed reuse rechecks
its content under retention; candidate and rollback owners retain references
through cutover/drain or rollback settlement. Canonical cleanup takes
construction, exclusive retention, then selector-publication ownership and
rechecks selectors before deleting; activation shares the same protection.
An external lifecycle that must survive installer death additionally publishes
owner-scoped durable generation references before changing its registration.
Cleanup preserves those generations until that owner confirms publication,
recovery or removal and explicitly shrinks its references; process-local
retention alone does not protect an interrupted external registration.
The install-contract guard executes a small fresh-root lifetime/reclamation
probe as well as checking byte-identical fan-out. See
[`versioned-runtime`](../libs/versioned-runtime/README.md) for the exact API,
ordering, storage-failure behavior, and installer-adoption boundary. Shipping
this helper does not itself enroll an old shell installer's build lifetime.
Installation-cell provenance/receipt governance and its receipt-only
reservation release remain independently binding.

PowerShell construction-pipe failures retain the original helper diagnostic.
Completion and final settlement close the caller-owned input on error, drain
both output channels and wait for the same helper before disposal. The error
includes that helper's stderr and exit code, rather than replacing a failed
completion with a later broken-pipe exception. Existing incomplete-candidate
cleanup and completed-slot retention still own the runtime outcome; no helper
deadline, installer replay or admission bypass is added.

The attached PowerShell completion adapter accepts `-RetainHelpers` when an
installer needs a source-independent installed launch component. It retains the
canonical runtime companions and `runtime_launcher.py` inside
`.runtime-bootstrap` before publishing completion and transferring to retention.
A completed reuse verifies those exact helper bytes without writing or repairing
them. Missing, linked or changed helper evidence refuses completion. Bridge uses
this boundary before its driver-owned Windows broker adoption and before
selection or launch callbacks; removal retains the adopted action until its
owned registration is confirmed gone.

Python application construction retains those helpers from the copied,
Source-verified application's `runtime` directory, not from a plugin-only
`scripts` layout. Standalone applications need no plugin scripts directory.
Non-application construction continues to retain the frozen plugin helpers;
missing application resources do not fall back to another payload.

Read-only helper execution must not mutate the admitted payload. The runtime
primitive loads its canonical sidecar source directly without creating or
consuming bytecode caches; both native Index role probes similarly suppress
bytecode writes. A cold first invocation must preserve the same full payload
fingerprint through construction completion. Do not weaken the fingerprint
by ignoring newly generated files to make an unstable constructor pass.

Optional PowerShell construction cleanup probes the loaded `Function:` provider
with `Test-Path -LiteralPath`, not `Get-Command`. Command discovery can import an
autoloadable module even with `-ErrorAction SilentlyContinue`; a cold installer
must not trigger that side effect merely to decide whether cleanup is present.
An already-loaded cleanup function still runs, and outer `finally` blocks retain
their existing lock-release and caller-error behavior.

The attached Bash construction adapter owns `INT` and `TERM` while a candidate
is held. Both terminate through its `EXIT` settlement, which finishes candidate
cleanup before chaining the installer's previous exit handler and releasing
its install lock. A signal must not release that outer lock directly or return
to a builder that no longer owns it. This transport supports Bash 3.2, including
the stock macOS shell; the required scoped macOS lane exercises its real native
construction, interruption and prior-runtime preservation contracts.

### Hard rules

1. **No file-copy of the package** into `~/.<runtime>/lib`. Install via
   `uv pip install <plugin_dir>` (non-editable). Retire any legacy `lib/`.
2. **No `PYTHONPATH` to a `lib/` dir.** A binstub that points `PYTHONPATH` at a
   loose `…/lib` dir and runs `python -m <pkg>` is forbidden — the package must
   be `uv pip install`ed into the venv's site-packages (rule 1), not imported
   off a sidecar path. The binstub launches identically on both OSes — it
   resolves the active slot **directly from the `current-version` marker** via the
   canonical resolver (marker → `last-known-good` → newest complete slot;
   junction-free, **never** a `venv`/`.venv` link, **never** a PATH python), the
   one uniform method for every binstub, hook, service unit, and agent
   (`versioned_runtime.resolve_python` for Python callers,
   `libs/versioned-runtime/resolve-runtime.sh`/`.ps1` for shell):
   These direct-interpreter adapters describe **legacy adoption**, not the
   [managed-Python launcher target](#project-owned-managed-python). Migration
   preserves this same generation selection while every app launcher delegates
   interpreter selection to PATH `uv`; new launchers must not copy a Python
   location from these historical examples.
   - **Legacy Linux/WSL:** `exec` the marker-resolved slot interpreter
     `…/versions/<v>/bin/python -m <pkg>` — a shebang interpreter, no Smart App
     Control concern.
   - **Legacy Windows:** launch `…\versions\<v>\Scripts\python.exe -m <pkg>` (resolved via
     the `current-version` marker — there is no `.venv` junction), **never** the
     generated `…\Scripts\<name>.exe` console-script trampoline. That trampoline
     is an unsigned, zero-reputation PE that Smart App Control blocks
     (CodeIntegrity 3077). See [SAC-safe launchers (Windows)](#sac-safe-launchers-windows).
     The binstub itself is a `.ps1` (primary) plus a `.cmd` (fallback) — see
     [Binstub format (Windows)](#binstub-format-windows).
3. **Deps come from `pyproject.toml`**, not ad-hoc `uv pip install pyyaml`.
   Sibling libs not on PyPI (e.g. `ssh-manager`) are `uv pip install`ed from
   their vendored dir **before** the plugin.
4. **`readme` in `pyproject.toml` must be a path inside the plugin dir**
   (`README.md`), never `../../README.md` — the latter breaks `uv pip install`
   in the marketplace-vendored layout.
5. **`_build_info.py` is stamped into the installed site-packages copy** after
   install. Resolve the dir with `PYTHONPATH` cleared so a stale `…/lib` can't
   shadow it; retire `lib/` **before** the probe.
6. **Create the venv before installing the package** (the install targets it).
7. **The installer process is never elevated, and never self-elevates as a
   whole.** An installer must run to a useful result as the ordinary user. It may
   *skip* steps that genuinely require admin (warning with remediation), but it
   must not gate the whole run behind, or silently escalate to, Administrator.
   Re-running the entire script under UAC (the legacy `Invoke-SelfElevated`
   pattern) is retired.
8. **Scheduled-task registration is user-mode, idempotent, and update-in-place;
   only a dedicated task-scheduling action may (opt-in) elevate that one step.**
   - Default is a **per-user auto-run** task (`AtLogon`, `LogonType Interactive`,
     `RunLevel Limited`) — no elevation. Flows that *require* elevation (e.g. an
     `AtStartup` "run whether logged on or not" task under SYSTEM/stored creds)
     are **opt-in only**.
   - Be **idempotent**: if the task already matches the desired shape, do nothing.
   - Prefer **`Set-ScheduledTask`** to update an existing task in place — it
     modifies a task the user already owns *without admin*, unlike
     `Register-ScheduledTask -Force` (which some locked-down machines refuse to
     non-admins even for a per-user task).
   - If a **missing** task cannot be created without admin, **do not elevate the
     installer** — warn with remediation and continue; any existing task keeps
     running.
   - The **only** place elevation may happen is a dedicated task-only action
     (agent-index: `install.ps1 register-tasks -AllowTaskElevation`) that
     self-elevates **only that step**, never install/update.
9. **The default service lifecycle is user-mode; scheduled tasks are an opt-in
   advanced tier and are never in the start/stop path.** Start/stop/keep-alive of
   the daemon must not depend on any component that can require elevation.
   - **Default (no elevation, no task):** the daemon runs as a plain user process,
     started and kept alive by a user-mode *ensure* — health-gate the live routing
     endpoint; if unhealthy, start it via the user-mode CLI (agent-index:
     `agent-index deploy` on Windows; `systemctl --user` / nohup on POSIX). The
     installer's explicit `install` / `update` / `start` actions funnel through
     this idempotent ensure. **Index sessionStart is metadata/binstub-only:**
     it never invokes install/ensure/provision, acquires packages, creates
     venvs, registers autostart or starts services/engines. A session stamp is
     not a daemon guarantee. Index's first admitted operational binstub use
     provisions through its runtime gate after repository opt-in and explicit
     role/setup intent; direct `<repo> update` remains an explicit deploy path.
     Legacy POSIX stamps also provide bounded migration of creator-owned
     group-writable stamp destinations. They pin exact no-follow identities,
     regenerate known marker/launcher bytes atomically, preserve the lock inode,
     and never trust writable deployed-version state or arbitrary marker bytes.
     Foreign owners, world-writable paths, links, multi-link files and unsafe
     unrelated ancestors still fail explicitly. This is metadata repair, not
     installer invocation or runtime provisioning. Namespaced cells retain
     strict admission without this legacy permission migration.
   - **Windows:** the default path must NOT call `Install-Service` /
     `Register-ScheduledTask` / `Start-ScheduledTask`. Those live only behind the
     opt-in `register-tasks` action (rule 8). POSIX `systemd --user` units are
     already user-mode and remain the POSIX default.
   - **Never** gate *starting* the service on a step that may require elevation
     (e.g. don't `if (Register-Task) { Start }` — a locked-down box that can't
     create the task would then never start the daemon). Registration and
     start are independent; start is always user-mode.
10. **Legacy fast install + deferred self-provision — the entrypoint declares `stamp`
    and `provision` (dotfiles#1393).** This rule records current legacy
    self-provisioning behavior and its existing guard, not the
    [explicit-setup target](#project-owned-managed-python). Migration keeps
    ordinary first use acquisition-free and reports missing setup rather than
    building a runtime; the description below does not authorize a new
    hook/launch provisioning path or claim current implementations changed.
    The legacy base install a `sessionStart` hook /
    `copilot plugin update` triggers must be **fast** and must never hold the
    singleton marketplace payload open long enough to wedge a concurrent update:
    - **`stamp`** — snapshot the payload SOURCE into the versioned slot area
      (Windows: `~/.<name>/snapshots/<ver>-<unique>/` + a `payload-dir`/
      `stamped-version` marker; POSIX records the same `payload-dir` pointer)
      and deploy the
      **self-provisioning binstub** — **no inline venv build**. Fits a hook grace
      window; frees the payload immediately (it copies from the already
      self-staged `$PluginDir`).
    - **`provision`** — the deferred heavy build (venv + `uv pip install` +
      versioned activate + manifest), run **from the slot-local snapshot** the
      binstub invokes on first use. Decoupled from a payload Copilot may have
      already replaced.
    - The **self-provisioning binstub** fast-paths the built slot python; if no
      slot is built yet (a `stamp` deferred it), it runs the snapshot's
      `<entry> provision` then dispatches. Opt out with `<NAME>_NO_SELFPROVISION=1`.
    - Enforced by `tools/check-install-contract.py` (`_declares_stamp_provision`);
      the ps1-lane exemption seam `BASELINE_NO_STAMP_PS1` tracks the not-yet-ported
      Thread-B service runtimes and must shrink as each lands. See the
      `correct-install-flows` effort.

### Contained-test persistent environment contract (Windows)

Redirecting `USERPROFILE` or `HOME` does not redirect .NET
`EnvironmentVariableTarget.User` or `EnvironmentVariableTarget.Machine`; those
targets still address the real Windows registry. Every PowerShell installer or
transport setup script that reads or writes persistent User/Machine environment
state must use the shared `install-contract:test-persistent-environment`
adapter. When `COPILOT_EXTENSIONS_TEST_CONTAINED=1`, the adapter maps those
operations to Process scope. A subprocess launched by pytest receives the same
mapping through pytest's inherited `PYTEST_CURRENT_TEST` marker, including when
the suite is run directly instead of through the repository runner. Outside
those test contexts, the adapter preserves the real User/Machine behavior
required by production installation.

`tools/check-install-contract.py` scans every plugin PowerShell script, rejects
multiline .NET calls whose target is not explicitly Process (including target
variables and `EnvironmentVariableTarget.User` / `.Machine`), and rejects direct
access to the persistent User or Machine environment registry paths outside the
byte-identical adapter. This automatically covers new installers and nested
transport scripts. **It also sweeps every other tracked `.ps1` in the repo**
(tests, helpers, shared libs — anything outside `plugins/`) for the same direct
violations, so a test/integration-harness script that has no reason to carry
the full adapter is still blocked from calling the real registry-backed
target directly — a live-hit failure mode: an untracked ad-hoc test
invocation once leaked dead entries into the operator's real, persistent
Windows User `PATH`. Only the `plugins/**/*.ps1` installers must additionally
carry the adapter itself; a non-installer script may instead pass an explicit
`Process` target. The contained test runner adds detection-only defense in
depth: it snapshots the real User and Machine registry environment keys and
fails the test flow if drift is observed. It never rolls back the whole key,
because doing so could overwrite a legitimate concurrent edit.

## Update-source authentication

`agent-worktrees update` reports authentication before acquiring its configured
GitHub marketplaces and HTTPS repo anchors. `update --auth-report` performs only
that read-only report; it does not update payloads, install runtimes, write
telemetry, or change saved credentials. `--json` returns the sanitized report.
Sources and account mappings come from effective user/repository settings and
the repository registry, not an updater-specific credential configuration.
When credential fill fails, the report distinguishes helper selection and
timeouts from provider denial or an account mismatch. For a Vault helper it
can also report whether the caller could reach the selected owner and what
that owner reported about its protected cache at startup. These details use
fixed labels rather than helper commands, child errors, or credentials.
User `settings.local.json` overrides `settings.json` before repository overrides;
an exact registered repository keeps its own account override, not a sibling's.
Repository-account matching retains the remote host and port across HTTPS, SSH
and SCP spellings; an enterprise source never inherits a public-host sibling's account.
Default network ports are canonicalized consistently across registry lookup,
token discovery, helper replay and API selection: `github.com:443` is public
GitHub, while a non-default enterprise port remains a distinct authority.
The report resolves ancestor or transported marketplace settings through the same
context selection as normal update, including its active-project fallback.
Bare and non-bare anchors on detached or non-default branches are excluded from
preflight. Branch selection is isolated from caller Git repository selectors
and shared with synchronization rather than inventing an auth requirement.

Public probes clear source-scoped HTTP headers as well as disabling helpers.
When a clean public probe succeeds, an effective-header diagnostic avoids
another network request unless configured headers exist. Working configured
headers remain untouched; a failing configured path can use an anonymous,
source-scoped header-clearing overlay, without acquiring credentials.
Other sources first exercise the
caller's configured credentials through a read-only router, then try an
environment token, the mapped `gh` account, and `git credential fill`. A candidate
uses case-insensitive host matching; enterprise environment tokens require the
matching explicit `GH_HOST`, and discovery and replay share token selection. It
must pass both its mapped-account check and a read-only Git contents probe;
repository metadata permission alone does not establish fetch permission. Each
subprocess is bounded, non-interactive, headless on Windows, and retains at
most 1 MiB per output stream. Windows requires a no-breakaway Job; POSIX probes
own their session and nested helper children remain inside that boundary.
Owned sessions are swept after success too, including redirected descendants;
inherited sessions are never swept by an inner helper.
Contained tests retain their test runner's ownership instead of detaching.
Reachability does not require an advertised `HEAD`: an unborn or dangling default
branch is not an authentication failure.

A working Git setup gets no Git command-scope overlay. Only failed sources acquire an
environment-only Git command-scope overlay, appended after inherited command
configuration so local helpers cannot override it. Overrides use counted Git
entries and, when inherited, appended `GIT_CONFIG_PARAMETERS`; the original
parameter bytes are retained for original-configuration replay. Routes are qualified by
host and repository: fixing or denying one repository must not change another
working repository under the same owner. Other requests delegate to Git under
the caller's original configuration at the child's actual working directory,
preserving native helper matching, ordering, resets, and includes. Credential
discovery and replay use the source URL's actual path without adding a `.git`
suffix. Tokens are never written into the overlay. Read-only probes suppress
credential approval and rejection; no path switches the active `gh` account.
Discovery negotiates native `authtype`/`credential` responses as well as password
credentials. Native identity validation preserves the helper's HTTP scheme,
uses an isolated, bounded stdlib probe with credential input over stdin rather
than argv, refuses redirects, and still checks the mapped principal and Git
contents access. The resulting fallback stores only the fill route, never the
credential; acquisition replays the original helper response.
The slot-interpreter helper runs in isolated Python mode so checkout-local
modules and inherited Python import paths cannot replace its code or standard library.
Marketplace contexts and individual anchors have separate reports and overlays,
even when they reference the same URL with different local credentials.

Unresolved required sources are denied without retrying a stalled helper and
contribute `auth_required` (exit 4, unless a worse failure applies). The shared
exit remains 4 for auth-only acquisition failures even without telemetry; another
required command failure still wins. The shared
Manager result retains that precedence with or without telemetry; a recorded
Manager authentication failure cannot hide an independent engine command failure.
The shared
status includes `auth.report` and `auth.fallback_used`; helper command values
are not included. Preflight reports fallback availability separately from use.
A source enters `fallback_used` only after its acquisition child receives the
overlay, including a child that later times out. Failed spawns, activation
preconditions, ordinary anchor inspection, and unattempted anchors do not count;
activation restoration failures after launch do not erase the usage evidence.
`CE_UPDATE_AUTH=report-only` applies no credential fix, so
fixable sources remain unresolved. `CE_UPDATE_AUTH=off` skips this preflight.
There is no persistent configuration cleanup or cleanup-consent flag.

Plugin-management children also need the selected GitHub credential when the
saved Copilot inference login lacks marketplace access. For declared public
GitHub HTTPS sources, the shared `plugin_resolve.plugin_auth` helper asks Git's
configured credential owner at the execution checkout, preserving command-scope
credential-router configuration while removing inherited repository selectors.
It uses a matching public-host `GH_TOKEN` or `GITHUB_TOKEN` only when Git supplies
no credential. It advertises Git's standard `authtype` capability and accepts
password or negotiated bearer credentials; a negotiated credential takes
precedence over legacy username/password fields. An explicit owner refusal,
unsupported negotiated authentication type or different returned authority is
not an ambient fallback. Lookups are non-interactive, headless and bounded to
ten seconds or the caller's shorter remaining budget.
The existing stdlib process supervisor contains the lookup and its credential
helper descendants, reaping them on completion, timeout or caller cancellation.
Lookup-only C-locale diagnostics keep explicit refusals recognizable on localized
hosts without changing the caller's locale.

Only the maintenance child's copied environment receives `COPILOT_GITHUB_TOKEN`
and `GH_TOKEN`; ordinary prompts, ACP launches, the parent environment and saved
logins are unchanged. This covers Bridge/venue preparation, Worktrees acquisition
and staged refresh, and Manager's registered-origin acquisition without requiring
an agent-worktrees runtime in standalone consumers. Exact child credentials are
redacted from returned acquisition diagnostics, including byte-valued timeout
output. Directory/non-GitHub sources
retain existing behavior. Worktrees keeps its anonymous-source, held-source,
`off` and `report-only` decisions; authentication preparation is not evidence that
an acquisition child launched.

### Recovery of an adopted standalone Manager

The normal updater repairs an unusable, already-adopted Worktree Manager before
profile integration. Admission requires one selected provider registration,
its Manager root and an exact known Manager-owned launcher. A healthy registered
command is reused without source acquisition; an unadopted host is not enrolled.
Recovery snapshots the selection, registration, launcher and source evidence,
then fetches only the Manager's own configured repository/ref, with its normal
authentication admission. Missing canonical recovery support at that ref blocks
the update; it never substitutes the updater's marketplace or a different branch.

The new Worktrees installer runs this check under its constructed interpreter
before settling publication, so an older running updater can hand off during
self-upgrade. The new update caller also checks before local integration when
the Worktrees runtime is already current. An old caller which skips installation
after concurrent publication cannot acquire new in-memory code: the next normal
invocation performs that check. No force flag or standalone bootstrap is needed.

The Manager adapter constructs through the canonical engine, retains candidate
and rollback custody, and runs completion/mux activation under the constructed
Manager interpreter. It does not import application dependencies into the
stdlib bootstrap interpreter or recursively run the full update flow. Adoption
is reverified before publication; failed activation restores both selectors
using canonical publication receipts. Post-repair health and registration
checks stay bound to the admitted root, including a nondefault legacy root.

The Worktree Manager consumes the same report through its existing engine JSON
process seam before its own Git fetch. Its engine environment preserves an
overlay when present while still discarding parent Python runtime variables.
Reused staging checkouts supply their own acquisition cwd to the report, so
local helpers and conditional includes are observed in the right checkout.
First clones use an empty staging directory with a discovery ceiling for both
preflight and acquisition, retaining global/command credentials without reading
the caller's repository-local configuration. Relative install roots and local Git
sources are anchored before changing cwd; URLs and SCP-style sources stay intact.
The machine report transports
explicit environment removals as well as additions. Local-only anchors without
a configured remote produce no HTTPS auth source.
The internal `--auth-source`/`--auth-environment` report options transport only
child environment differences over that pipe; never persist or publish that
environment. Explicit-source reports can run from an unadopted directory without
a selected project; ordinary updates still require their normal project context.
Repository-isolated engine Git calls continue to discard arbitrary
inherited Git selectors, including inherited updater snapshots, and receive only
the updater's explicitly scoped auth overlay. Anchor preflight uses that same
isolation. Every anchor operation is isolated even for local/SSH sources or when
auth preflight is disabled; isolation alone does not suppress the legacy account
policy. Auth-managed anchors suppress legacy injected headers even when
configured credentials passed, so acquisition cannot override the report's
credential authority.
The Manager's own updater remains independently usable: a missing/older engine
or a source outside this reporter's supported shape produces an explicit notice
and retains the existing Git authentication path, not a false auth refusal.
Known failed credentials reported by a capable engine still block that fetch.

### Supported standalone Manager removal

The Manager's existing `scripts/runtime_install.py` owns optional
`--root <target> --uninstall [--apply] [--json]`. It is a provider-first
`worktree-manager.uninstall` generation-1 expansion, declared in the executing
immutable payload's `references/uninstall-contract.json`; package versions and
newer marketplace metadata are not capability negotiation. No ordinary caller
emits new syntax against an older selected provider. Missing/invalid capability
or unsupported legacy ownership gives explicit refusal without reconstruction;
existing install/update behavior remains available.

When a project prepares a verified Manager release on behalf of an older
installation, the prepared candidate publishes its own launchers and selectors
using the project's adoption verifier. Release preparation is cancellable on
Windows and POSIX. If staging cleanup cannot be confirmed, the Update Driver
worker holds the incumbent and adoption evidence while retrying native cleanup.
If native cleanup cannot be retried safely, staging reports the refusal and
leaves a workspace fence and its evidence for the cleanup owner.
A later worker archives prior evidence only after the recorded owner exits
and a durable phase proves staging never started or already settled.
After staging, the worker revalidates and retains the candidate and waits for
the publisher itself, not for output handles inherited by its descendants. It
does not cancel publication on inactivity or foreground detachment. The
ordinary foreground update observes the durable request; interrupting that
wait, or submitting with `--detach`, leaves the worker and its custody intact.
On Windows, publication and reconciliation launch from the volume root, with
absolute arguments binding them to the Manager installation. Candidates
without the adopted publication contract refuse before activation. If the
settled outcome cannot prove publication, the worker reports it as unknown
rather than authorizing a retry. Prepared application repair checks every
shared command it may replace, including secondary launchers.

Construction seals an attributable per-slot inventory before completion.
The inventory is created privately even under a permissive POSIX umask.
Manager-owned child interpreters, including daemon, configuration and demo
self-reexecution, disable bytecode writes to preserve that seal.
Removal validates all present generations and integrations, then revalidates
under canonical construction, exclusive retention and publication custody.
Manager frontdoor publication uses that same publication authority. The
publisher atomically replaces shared launchers and records their physical
identities in a private root-local
`.manager-frontdoors.json` outside the sealed slot. Current removal refuses
present shared frontdoors without a valid matching proof; a legacy sealed
installation must republish its own frontdoors with an updated installer
before retrying removal. Legacy shared launchers are byte-distinct across roots,
so even an older uninstaller using a stale card and byte comparison refuses
a different root's launchers. Current removal accepts a retained untagged
inventory only if the physical publication proof matches and stripping the
expected root tag reproduces the sealed digest. A new generation carries the
previous physical proof for omitted optional launchers so removal can clean
up only those unchanged files. When no shared launcher remains, damaged or stale
proof is preserved without blocking removal of verified slots. An owned
discovery card is cleaned up separately under the writer's target lease after
required removal; a changed or
read-only registration cannot make removal incomplete. An older installer or
uninstaller does not enforce the new proof contract. Before starting an incoming Manager, the installer
retains incumbent launchers under publication custody. Private rollback
records bind the replacement and both selector preimages so the next installer
can restore the original identity after an uncommitted replacement or release
it after confirmed selection. The next installer uses the same selector
receipts under the selector lease to reverse a provably partial write before
reconciling launchers. The publisher keeps those receipts until the dependent
launcher journals are gone. Ambiguous changes preserve the rollback evidence.
A verified incoming daemon route makes recovery forward-only for its exact
generation. The next update finishes that publication before admitting a newer
generation. Positive native exit evidence instead permits rollback and a
normal cold start. A shared launcher journal is settled under its verified
original installation, including its root-local commands, even when the new
update targets the other footprint. If a new hard link is unavailable, the
publisher journals a no-clobber move of the original launcher before writing
its replacement, preserving the original identity and any unrelated links.
The publisher keeps already-matching launcher objects on a retry
and records absent preimages so it can also undo a launcher it created.
A committed installation with unavailable proof storage
warns without undoing selection; republishing repairs the proof before removal.
The daemon's existing spawn lease prevents ordinary
service startup during removal;
live/unknown lifecycle custody refuses, while settled routing history and
persistent control files remain intact. No parallel selector, service or
force-cleared lock is introduced.
Present targets refuse preview and apply when reliable process enumeration is
unavailable (currently outside Windows and Linux `/proc`).

Preview/absence do not provision or create lock files. On Windows, a missing
target is reported by a read-only observation after declaration, path and caller
validation, before constructing the execution driver. A present target still
requires queued execution ownership; absence never authorizes direct removal.
Apply requires a base
interpreter and installer outside the target, withdraws only owned artifacts,
preserves durable/unknown state and reports partial failure as incomplete.
It never retires application/mux processes or restores selectors into a partly
removed slot. See the
[Manager removal operation](../worktree-manager/README.md#remove-an-owned-installation)
for invocation, supported-target limits, result statuses and rollback behavior.

### Worktrees runtime-only installer composition

The native Worktrees shell installers accept `install` and `update` with
`-RuntimeOnly` (PowerShell) or `--runtime-only` (POSIX). This explicitly
suppresses project-name inference and project-specific adoption, configuration,
registration, hooks and shortcuts. An explicit project name or a different
action is rejected before lifecycle admission, staging or runtime effects.
Omission retains the existing defaults; it is not an implicit runtime-only
request because an existing project configuration can match the caller's CWD.

This mode uses the ordinary runtime constructor, readiness, activation,
execution-driver custody and shared machine integration. It is not the lean
`provision` action, an alternative builder or permission to update a host.
Shared configuration migration and global binstub reconciliation retain their
existing behavior. Runtime readiness does not claim that a project has been
registered or that a higher-level installation is complete. A composing caller
can subsequently use the canonical registration writer with the inspected
project name, absolute repository root and preserved policy.

The adjacent `scripts/installer-contract.json` declares the
`agent-worktrees.native-installer` contract, version 1, and capability
`runtime-only-v1`, including the actions and exact shell spellings. Read it
from the **same selected payload as the installer that will execute**.
This is a payload-native boundary, not a declaration about an older installed
CLI or a running daemon; do not infer support from package versions, a newer
payload elsewhere or a tool command on PATH. The flag is not an addition to
the installed `agent-worktrees install` command's own parser.

Provider rollout precedes caller migration. Providers retain old syntax and
defaults; consumers requiring non-adoption must select this capability before
effects. A missing, invalid or unsupported declaration, including provider
rollback to an older payload, requires a truthful pre-effect incompatibility
result. Do not trial an effectful new invocation and replay an older form, or
substitute a reserved project name. No old form is retired by this additive
contract.

## Update-flow robustness — self-stage, watchdog, completion markers (#935)

The runtime is (re)installed by **four** cooperating mechanisms, and the danger is
that they collide:

1. **`<repo> update`** updates every enabled plugin's payload (`copilot plugin
   update`) and re-runs each runtime installer.
2. **Worktree launch** runs `<repo> update` as a pre-flight.
3. **Copilot auto-update** refreshes the user/repo `enabledPlugins` payloads on its
   own cadence — it must *replace* `installed-plugins/<mkt>/<plugin>` on disk.
4. **Session-start hooks** (`bootstrap-check`) kick each plugin's installer to
   reconcile a drifted runtime.

(3)+(4) are meant to make (1)+(2) *unnecessary* day-to-day; running (1)/(2)
*guarantees* the payloads and runtimes don't drift apart. Two failure classes made
this fragile — **file locks** (in 3) and **stall-outs** (in 4). Three mechanisms fix
them; every Python runtime installer carries them (byte-identically where noted),
enforced by `tools/check-install-contract.py`.

### Self-stage — the installer never holds the singleton payload (fixes file locks)

An installer reads its own payload (`src/`, `libs/`, `pyproject.toml`) to build the
venv, so **while it runs it holds the singleton `installed-plugins/<mkt>/<plugin>`
dir open** (CWD/handles). On Windows a concurrent Copilot auto-update (3) then fails
to replace that dir with **os error 32** ("used by another process") — the payload
freezes at the old version and reconcile keeps reverting the runtime toward it (the
dev214↔dev230 drift saga).

Fix — the **`install-contract:v4 self-stage`** prologue (byte-identical, at each
installer entry): when running from the marketplace payload, copy the **whole**
payload into a **unique per-invocation** dir `~/.<name>/.install-stage/<ts>-<pid>/`
and **re-exec from there**. The singleton payload is then touched only for the fast
copy, never the whole (possibly-wedged) install. A Unix wrapper with a custom
stage admission hook can supply the fixed staging name using
`_install_self_stage_plugin_name`. Its `_install_self_stage_directory` hook
then verifies the payload manifest before any staging write. Vault uses this
to check Linux activation before touching the manifest, then validates the
staging ancestry and creates its invocation directory exclusively with mode
`0700`. An existing invocation path aborts staging without copying or changing
it. Other Unix installers still derive their staging name from the manifest.
Vault's pre-stage and stage-free watchdogs use anonymous pipes, with no temp
directory or FIFO files to create or remove. A relative alarm bounds the
dispatcher's lifeline without consulting the wall clock. Closing the lifeline
requests cancellation even when the deadline is disabled. A signaled dispatcher
waits for group cleanup before returning. The watchdog checks only its known
child PIDs, bounds each process query independently of the action deadline,
refuses to launch after expiry, and rejects late results. The separate
staged-child watchdog keeps its existing deadline.
PowerShell copies ordinary files
through the native .NET file API rather than paying provider overhead per file.
The complete tree is retained, including hidden entries, empty directories and
bytecode; reparse points retain `Copy-Item` semantics. Copy errors still reach
the existing staging failure path. PowerShell 5.1 and 7 use the same helper.
The byte-identical `payload-copy` block follows required output initialization
and precedes contextual staging. Worktrees also uses it for its structured
payload copy, without changing context selection, canonical-library handling,
staging paths or watchdog ownership.
Codespaces and Logger stamps reuse it for snapshot directories and dependency trees.
Freshly copied materialized libraries retain that first copy; metadata rewriting
still runs, while independent materialization still replaces its destination.
Guards:
- `COPILOT_PLUGIN_INSTALL_STAGED=1` prevents a re-exec loop; the stage path (not under
  `installed-plugins`) is authoritative. An inherited staging flag from another
  installer cannot suppress staging when the actual script still resides in the
  installed payload. Both staging and leaving the payload must succeed; failure
  aborts instead of falling back to an in-place build.
- Maintenance/reconciliation launchers start their children from HOME. Windows
  launchers set `WorkingDirectory` explicitly; PowerShell provider location and
  native process CWD are distinct. The staged installer also runs from HOME,
  resolving all build inputs by absolute runtime-owned staged paths. Ordinary
  task/workspace commands retain their caller's project context.
  Standalone shell bootstrap processes relocate before directly backgrounding
  `nohup`, rather than putting an unprotected subshell in front of it; the
  invoking agent's separate process retains its workspace.
- Structured worktrees installs retain their context-owned staging path even
  with inherited flags; they never fall through into legacy staging. Read-only
  index status and dependency-light cell-slot actions remain exempt from legacy
  staging and its filesystem writes. Index cell coordinators and their context
  helper children keep HOME as CWD even while waiting on installation locks.
  Index's POSIX installer selects its prepared helper through the canonical
  installer-engine UV provider and exact bootstrap request before entering a
  cell coordinator or a Python-backed lock. Its fallback selector, optional
  registry reader, activation-role reader and stdlib health reader share that
  selection instead of ambient or incumbent Python; health retains its curl
  fallback. The POSIX runtime gate always uses its generated bootstrap selector,
  even when the launcher marker is absent. Missing preparation refuses without
  acquisition. These pre-runtime readers do not change Windows selection,
  application-generation admission or explicit prerequisite preparation.
- POSIX watchdogs re-exec as a command rather than retaining the original payload
  script as their input. On Windows, MSYS/Cygwin emulated exec additionally keeps
  the original launch process and its native CWD alive: launch those scripts from
  HOME, or use the native PowerShell entrypoint. A shell installer started inside
  an installed payload on those hosts fails explicitly instead of pinning it.
- `COPILOT_PLUGIN_STAGED_FROM=<real payload path>` preserves marketplace detection
  (see [Source](#source--where-the-installer-runs-from-no-flag)).
- **Reap is pid-guarded:** a sibling stage dir is removed only if its owner pid (the
  `<ts>-<pid>` suffix) is **dead** — a concurrent or stalled installer's dir is never
  touched. *A stalled install must never block another copy.*

`tools/test_payload_cwd_contract.py` exercises first-touch staging with absent and
inherited flags, failed relocation, and directory rename/replacement while the
installer/watchdog is still alive. Generated Windows command shims check both
logical and native CWD before redirecting off a payload, including when a caller
has already used `Set-Location` without releasing its native directory handle.
When that logical location is already a safe workspace, only the native CWD is
updated; the caller's workspace is preserved rather than replaced by HOME.
Only FileSystem-provider locations qualify as native directory candidates;
registry or other provider containers use the validated project/HOME fallback.
Relevant dev PRs run the same focused Linux/Windows smoke inside CI's existing
native runner jobs, so their outcomes feed the required PR aggregate without
another workflow or check. Changed-path reads use the real PR head and fail on
Git errors. The path-gated `Payload CWD contract` workflow retains non-dev PR
coverage; its scheduled/manual lane runs the full inherited-flag matrix.

### Watchdog — a stalled install self-terminates (fixes stall-outs)

The session-start hook (4) launches the installer **detached with no deadline**;
before this, a wedged `uv pip install` (no network timeout) leaked forever — orphans
piled up one-per-session and (pre-self-stage) locked the payload.

Fix — the **self-stage parent doubles as a watchdog**: already outside the payload and
wrapping the child's whole lifetime, it enforces a deadline and, on expiry, kills the
**whole tree** via `taskkill /T` (Windows' subprocess-kill leaves grandchildren),
logs `WATCHDOG-KILL` to `~/.<name>/reconcile.err.log`, and exits `124`. Deadline:
`<NAME>_INSTALL_DEADLINE_SEC` → `COPILOT_PLUGIN_INSTALL_DEADLINE_SEC` → **480s**
default; `<=0` disables. Secondary: `UV_HTTP_TIMEOUT` bounds each uv request so a hung
download degrades to "failed + retryable" rather than wedging. Backstop:
`bootstrap-check`'s single-flight + stale-reap.

On Windows, the default 480-second self-stage allowance measures **output
inactivity**. Concurrent raw stdout and stderr reads renew it when bytes arrive,
including partial lines; completed forwarding also renews delivery progress.
Each stream retains one buffer until its asynchronous write completes.
Output forwarding is cancellable and never blocks the supervision loop, so an
undrained caller pipe cannot bypass either deadline. The parent forwards both
streams without decoding or collecting the complete installation log in memory.
A progressing build does not consume the time needed for a later healthy
cutover. A quiet child still
terminates with exit `124`; timer ticks do not count as progress. Explicit
plugin or global deadline overrides retain the elapsed-time limit above,
including the disabled value,
while the Worktrees and Dispatch built-in budgets remain inactivity defaults.
After the staged root exits, the parent drains buffered output for up to two
seconds and returns the root's exit code. A descendant that retains an inherited
pipe does not turn successful root completion into a timeout or an indefinite
wait, including when watchdog deadlines are disabled. This drain does not
retire descendants. POSIX self-stage watchdogs retain their existing
elapsed-time behavior. A watchdog failure does not prove that incoming
publication did not occur: inspect readiness and current selections before
retrying.

Unified `agent-worktrees update` gives module and registered-runtime installers
the selected positive watchdog deadline plus 30 seconds for cleanup and failure
publication, instead of preempting the default watchdog at 300 seconds. A disabled
watchdog (`<=0`) still leaves a finite 510-second updater safety bound. The
worktrees self-installer retains its existing 600-second minimum, extended when
a positive watchdog override plus cleanup grace exceeds it. Invalid deadline
values fail explicitly before launching the installer.

The receipt-owned Python installer runner interprets that allowance as **inactivity**, not a maximum
elapsed installation duration. Newly read stdout or stderr bytes renew it,
including partial lines. It relays raw native bytes to their original channels
or the admitted human-output descriptor through finite cancellable relays.
Acknowledged relay writes renew delivery inactivity, including after the
installer exits; an undrained pipe cannot block timeout or owner-loss checks.
Legacy Python log callbacks receive complete lines and a final partial line
only after native process-tree and pipe settlement. Retiring the owned tree precedes output drain,
so a root exit cannot leave a pipe-holding descendant writing a late slot.
Receipt validation and watchdog exit `124` still determine the actual outcome.
This does not change a native self-stage parent's separate watchdog policy or
legacy non-receipt subprocess adapters.

Manager's installed preparation reports completed payload-copy and verified
inventory entries on stderr through that same child observer. Each completed
unit flushes a small progress byte, with periodic count summaries; a timer
does not manufacture activity while a copy, read or hash is stalled.
Failed diagnostic delivery aborts preparation without sealing or publishing
the candidate. Inventory/path checks, atomic payload replacement, quiet
allowances and independently absolute wheel deadlines are unchanged.
Preparation terminates its diagnostic line before the bootstrap receipt.
Foreground bootstrap presents its shared driver log on stderr, keeping the
selected Manager command's stdout independent of cold construction diagnostics.

The read-only Windows consumer census refreshes an incomplete current-user
candidate at most once by PID and checks that its creation identity is unchanged.
When descendants are requested, potential roots are recovered before computing
their closure, so a newly identified runtime-root process cannot hide an
external child. Rooted descendants still require current-user ownership.
Confirmed-exited candidates retain their original snapshot rooting and ancestry
for descendant discovery, but are omitted from returned live observations.
A disappeared observation is omitted only after native process absence/exit
confirmation; live unknown, ambiguous and changed-identity observations still
refuse inspection. A nonzero CIM owner-query result receives that same native
exit confirmation; a live failure still refuses with PID and result diagnostics.
The existing native birth check and retirement pins remain
separate, and the census never signals a process.

Candidate ownership uses a query-only native process/token handle when
available, binding the token user SID to the census row's creation time before
accepting it. This avoids a separate CIM method round trip for every readable
candidate. Native handles close on success and failure. Hosts that cannot
compile the in-process helper, and candidates whose native query is unavailable,
retain the existing CIM ownership query and its exit/refusal behavior.
A changed process identity is a refusal, not a reason to use the fallback.
No owner result is retained across census calls.
Teardown controller recognition can traverse at most four exact Python
forwarders of the admitted binding owner's argument vector before its native
caller. Each interpreter must be absolute and outside the selected removal
root. Changed arguments, unrelated ancestry, non-Python images and deeper
chains remain unrecognized; this is not stop authority or a general parent
exemption.
Vault's fixed Windows native uninstall additionally recognizes only its
authenticated, running `plugin-native-install` request: exact source digest,
removal recipe, pinned participant and execution shim, and native foreground
callers. At most seven source-bound process identities cover the callback,
optional self-stage and original caller. Both broker admission and finite
runtime removal revalidate that same custody and the native ancestry. Missing
or changed custody, source, arguments or birth identities refuse; a parent PID
or shared root argument never grants a general controller exemption.
The original PowerShell host is attributed only through that exact pinned
foreground child and its revalidated native identity. Interactive and `-Command`
hosts, relative script paths and the default installation root do not need to
imitate generated-child syntax. Generated installer/staging children still
require the exact source file and removal recipe.
The same live teardown proof admits at most four native installer-child
levels matching its original or staged installer and removal root before
classifying the exact staging watchdog. Another script, root or parent chain
does not qualify; an exhausted depth cannot admit the watchdog.
On Windows, the same existing MSYS/Cygdrive drive-path normalization applies
to parsed shell command lines and captured Bash argument vectors before
matching the exact installer and root. It does not expand shell syntax,
accept another root or relax unknown-argument rejection.

The shared command-lifecycle runner passes the caller's stdout and stderr
explicitly to its native installer child, including the strict Windows Job
containment path. On Windows, a hidden child with only implicit OS stream
inheritance can lose both streams when the caller was launched through a
PowerShell native-command pipeline. Explicit handles preserve installer and
self-staged grandchild diagnostics without capturing them in memory, changing
their destinations, or changing admission, containment, or exit-code behavior.

Plugins with a watchdog default other than 480 seconds declare that positive
integer as `installerDeadlineSeconds` in `plugin.json`; unified update reads it
only when neither deadline environment override is set. The declaration must
match the plugin's own cross-platform installer defaults. Agent-dispatch declares
1050 seconds for its longer activation/cutover lifecycle, so its default caller
budget is 1080 seconds; an explicit disabled-watchdog override still uses the
finite 510-second fallback. Invalid declarations fail before installer launch.

The **agent-bridge Windows hook** serializes reconcile admission and status
publication with an installation-root-scoped global mutex, including across
Windows login sessions. Each launch has an
`attempt_id`; after the launch record is published, `launched_pid` identifies
the actual PowerShell installer supervisor, with `worker_started_at` guarding
against PID reuse and `wrapper_pid` retaining the headless console wrapper for
diagnostics (`wrapper_started_at` protects the initial pre-worker record).
Legacy live PIDs without birth evidence are not automatically force-reaped.
Stale reaping terminates that supervisor's whole tree, not only
the console wrapper. The target's native handle is pinned and its birth identity
revalidated immediately before signaling. Completion updates only its own
attempt, so a late worker
cannot overwrite a replacement's status. Invalid prior ownership metadata
defers reconciliation with a diagnostic instead of risking another installer.
The supervisor invokes the installer in a separate PowerShell `-File` process
and records that process's exit code, not a possibly stale native-command code
from inside a successfully completed installer script. Its file-backed stdout
(`log`) and stderr (`stderr_log`) capture avoids waiting for EOF on pipes that
an installer descendant may retain after the installer exits. Watchdog diagnostics
continue using the separate `reconcile.err.log`.
The launcher starts outside the singleton payload and clears inherited
`COPILOT_PLUGIN_INSTALL_STAGED` / `COPILOT_PLUGIN_STAGED_FROM` in the worker;
staging and its watchdog belong to this installer invocation, not to an
unrelated parent installer.

### Agent Machines Windows first-use diagnostics

The [Agent Machines Windows dispatcher](../plugins/agent-machines/scripts/invoke-payload-runtime.ps1)
implements the [self-provisioning runtime intent](../visions/plugin-services/README.md#self-provisioning-runtime)
for an unresolved runtime. It invokes the owning installer's legacy
`stamp`/snapshot `provision` or active-cell `cell-provision` path. Commands with
an already-resolved runtime bypass this installer-output path.

The dispatcher launches the current PowerShell executable with text-format
output and separate file-backed stdout/stderr capture. This keeps nested
installer output outside PowerShell's native CLIXML/error-record parser. Both
streams are forwarded to **stderr**, leaving command stdout available for the
runtime's result. Complete CR/LF-terminated records are forwarded while the
installer runs; final unterminated text is emitted after exit and draining.
There is no line-count truncation. Order is preserved within each stream;
chronological ordering across the two streams is not guaranteed.

Incremental byte reads use a persistent decoder per stream. The inherited
console encoding is the default; a BOM selects UTF-8, UTF-16, or UTF-32 with its
byte order. Partial BOMs and multibyte characters survive a growing file's
temporary EOF. Decoders flush only after installer exit and complete draining.
Read-buffer size controls transfer granularity, not output retention. Capture
files are deleted during cleanup and their on-disk size is not capped; they
are temporary transport rather than an archival log.

The dispatcher retains the process handle for PowerShell 5.1 exit-code reporting
and waits on the direct installer, rather than using a whole-descendant-tree
wait. The installer's existing self-stage/watchdog owns staged-child deadlines
and exit `124`. If capture fails while the owned installer is still running,
the dispatcher attempts PID-scoped tree termination. Resource disposal and
capture-file deletion are attempted independently; secondary cleanup failures
are reported without replacing the installer result or original exception.

The [dispatcher regressions](../plugins/agent-machines/tests/test_payload_provisioning_powershell.py)
cover live/full output, argument forwarding, encoding, retry, and warm-runtime
behavior. The [lifecycle regressions](../plugins/agent-machines/tests/test_payload_installer_lifecycle_powershell.py)
cover cleanup-failure outcomes, split decoding, direct-child waiting, and real
installer self-staging/watchdog behavior through its offline smoke seam.
These suites do not establish a full network/package installation or every
cancellation and descendant-termination race.

### Completion marker — no corpse reuse, clean retry

Completion was inferred only from the runtime-root `deploy-manifest.json` /
`running-version.json` + the active-version marker. A killed/crashed build left a
**half-built `versions/<v>` slot** on disk that the next `uv venv --allow-existing`
could silently reuse.

Fix — a per-slot **`.install-complete.json`** marker, written **atomically right after
the slot passes its isolated health gate** (so "marker present" == "healthy, complete
build"), owned by the shared `versioned_runtime.py`:
- `mark-complete <v>` publishes numbered evidence once; exact content reuse
  preserves its bytes/identity/timestamp/PID, while conflicting or malformed
  evidence refuses. Optional `--payload-hash` binds completion to attributable
  content, never permission to rebuild a numbered slot with changed content.
  Only an explicitly claimed `dev` slot permits completion replacement.
- `is-complete <v>` (+ optional `--expect-hash`) checks completion without
  mutation. Actual marker storage failures propagate rather than looking absent.
- `slot <v> --clean-incomplete` tosses an **incomplete** slot before building (never
  the current/active slot); `toss-incomplete` / `gc --toss-incomplete` reap markerless
  non-current slots.

Numbered publication uses an atomic hardlink from a unique, flushed temporary
file under shared retention and selector-publication ownership. It never
replaces an existing numbered marker or falls back to overwrite when hardlinks
are unavailable. See the [canonical API contract](../libs/versioned-runtime/README.md#create-once-completion-publication).
This protects completion evidence, not package writes by legacy installers:
admission before construction and candidate retention through promotion/drain
remain separate installer-adoption requirements.

Because **activate (marker publish + binstub re-point) runs only after the health
gate + marker**, a
watchdog-killed build never becomes the live version — the old daemon keeps serving,
and the markerless corpse is tossed + rebuilt on the next run (automatic retry).

A refused or failed `mark-complete` (conflicting evidence, a storage failure, or no
bootstrap interpreter to run it) **stops activation**: the installer reports why
and exits non-zero instead of activating a slot whose completion was never
published. `tools/check-install-contract.py` rejects a completion-marker helper
that does not fail when its writer fails, and any call site that ignores the
helper's result. A call is accepted only as a checked statement
(`helper || exit 1`) or inside an `if` whose failure branch fails on every
path, in that script's language (shell: a literal non-zero `exit`/`return`
or the writer's own captured status; PowerShell: `return $false`, `throw` or
a non-zero `exit`, since `return 1` is truthy there); any other form,
such as assigning the result, is rejected as unrecognized.
`tools/test_check_install_contract.py` also runs every shipped shell helper
against a stub writer.

> **Test it:** `tools/test-install-flow.ps1 -Plugin <name>` (Windows) and
> `bash tools/test-install-flow.sh --plugin <name>` (Linux/WSL) are the turn-key
> mini end-to-ends that assert all of the above in an isolated sandbox (STAGED,
> NOT-IN-PAYLOAD, PAYLOAD-FREE-during-install, MARKETPLACE-preserved, NO-COLLISION,
> WATCHDOG whole-tree kill, MARKER/TOSS, NO-ORPHANS, BOUNDED) — via a
> `COPILOT_PLUGIN_INSTALL_SMOKE` seam, without a heavy venv build.

> **`worktree-manager` is a standalone canonical Python-engine adopter.**
> It remains outside the marketplace/plugin installation-cell contract, but
> ships byte-identical engine, seasoning and versioned-runtime helpers in its
> own `scripts/` payload. Its adapter uses governed platform-runtime package
> acquisition and isolated installed-origin health before canonical completion,
> selector publication and mux cutover. Runtime slots are venvs; the materialized
> source snapshot lives under `payload/`. Legacy payload-only selected slots
> require a distinct constructed repair generation, never an in-place rebuild.
> See its [README](../worktree-manager/README.md).

### Install-transaction lock — mutating runs never interleave, never run unlocked

Several callers can start the same plugin's installer at once: the launch-time
reconcile, `update`, a session-start bootstrap, and a binstub's first-use
`provision`. An adopting installer (`agent-pull-requests`, `agent-logger`,
`agent-vault`, `agent-mcp`, `agent-containers`, `agent-ssh`) therefore holds one exclusive
lock on `<install-dir>/.install.lock` for every mutating action
(`stamp`/`install`/`update`/`provision`, plus `uninstall` where provided) across its whole
build + publish transaction (Windows: a `FileShare.None` handle; POSIX: `flock` on
fd 8 (fd 7 for `agent-ssh`), or the product's fallback below).
Machines and Containers share their persistent fd-8 transaction gate between
publishers and legacy removal. Native `flock` and an existing Python's
`fcntl.flock` acquire the same open file description, never an independent PID
lock. The parent retains custody after the finite Python acquisition returns;
closing the final inherited descriptor releases custody without replacing or
truncating the inode. Neither capability means explicit refusal without
provisioning. Historical `.install.lock.pid` and `.install.lock.pid.reap`
receipts refuse unchanged until explicitly settled; their presence does not
authorize stale-owner deletion.

The Python fallback retains its selected interpreter for the final native
`fstat(8)`/no-follow named-file identity check. Darwin's descriptor-filesystem
metadata is not the held file's identity; a replaced or linked lock name still
refuses at that final boundary. Native-flock callers retain their existing check.

The PID-bearing fallback entry `<install-dir>/.install.lock.pid` remains for
other adopters without `flock`. In the matching
agent-vault, agent-mcp and agent-ssh fallback blocks, every
acquisition and stale-owner cleanup holds the short, PID-bearing
`.install.lock.pid.reap` admission mutex. The owner is read and checked while
that mutex is held, and a confirmed stale link is removed and replaced before
admission is released. An empty or malformed owner read never authorizes
deletion; an absent link is retried as acquisition, not erased by path.
This prevents a delayed reaper from removing a newly admitted live owner.
A `.reap` link left by a process that died during admission is deliberately
never reclaimed automatically, even when the main PID link is absent: runs
fail closed at their deadline until the stale mutex is explicitly repaired.
The three matching fallback bodies retain one identical protocol. Creation uses
the POSIX `link` utility with a privately staged regular receipt, never bare
`ln -s` at either shared lock pathname. `link` calls `link(2)` for the exact
destination: an existing directory or directory symlink fails rather than
receiving a child link. This remains atomic when the destination appears
immediately before creation; a check-then-`ln` sequence is not sufficient.
The receipt is one newline-terminated ASCII line of at most 64 bytes, including
the newline: `copilot-extensions.install-lock-pid:v1:<pid>`. Owner reads capture
a private hard-link snapshot and reject non-regular nodes before opening them,
including a raced FIFO. A single bounded, NUL-delimited Bash read accepts only
EOF within that byte bound, rejecting NUL anywhere (including after the newline)
before Bash can discard it. Missing or extra newlines and malformed records
never authorize admission, stale deletion or owner-checked EXIT cleanup. Older
dangling numeric PID symlinks remain readable; symlinks resolving to filesystem
nodes are refused, not erased as stale PID evidence. Legacy `readlink` output is
captured in a private file, never normalized by command substitution before
validation. It must contain one digit-only target of at most 63 bytes followed
by exactly the utility's one newline terminator. Embedded or trailing newlines,
carriage returns, NUL, oversized output, missing terminators and utility errors
are refused without deleting the original link or authorizing EXIT cleanup.

The fallback requires Bash, `mktemp` and the standard `link` utility and
same-filesystem hard-link support; missing utilities fail closed before
admission. It adds no runtime library/interpreter or GNU-only `ln -T` option.
The exact-path utility contract is defined by
[POSIX link(1)](https://pubs.opengroup.org/onlinepubs/9799919799/utilities/link.html)
and is also documented by the
[macOS ln/link manual](https://keith.github.io/xcode-man-pages/ln.1.html) and
[FreeBSD ln/link manual](https://man.freebsd.org/cgi/man.cgi?query=link&sektion=1&format=html).
Regular receipts avoid the platform-dependent handling of a symbolic-link
source by `link(2)`. Native macOS/BSD execution remains a separate validation
lane; the Linux tests do not claim to have exercised those kernels.
As with the admission-race correction, incompatible pre-repair installer
processes must not be run concurrently with a repaired transaction; this
source repair neither quiesces nor deploys host runtimes.
The transaction lock is
acquired **after** the self-stage
re-exec (the staging parent never holds it) and released in `finally` / an `EXIT`
trap. The OS releases kernel lock handles on process death; fallback entries
retain the dead-owner recovery and dead-admission explicit-repair rules above.

The lock is **fail-closed**: a run that cannot acquire it within its timeout
(300s; overridable for `agent-vault`, `agent-mcp`, `agent-containers`, and `agent-ssh` via
`COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC`) reports that it could not acquire the
install transaction lock and exits non-zero — it never proceeds unlocked.
Read-only actions (`status`) and service controls do not take it.
`agent-vault`, `agent-ssh`, and `agent-pull-requests` also serialize uninstall
against the same install/update lock. Vault and SSH uninstall previews do not
acquire or create the transaction lock or remove runtime/config contents.
The normal transient payload self-staging protocol still applies.
`agent-logger` locks uninstall and removes declared reconstructible runtime
children while keeping configuration, digests, session state and unknown root
content. It validates deployment or in-root stamped ownership before changing
tasks or commands. `agent-mcp` also provides an explicit legacy uninstall under
its existing install lock, without staging or provisioning a replacement.
It requires owned deployment/stamped metadata and quiescent, attributable
runtime processes; unsupported or ambiguous process inspection refuses removal.
See the plugins' READMEs for their retained contents and platform boundaries.

For those three uninstallers, removing runtime/config contents must **not**
remove the lock inode or in-flight staged sources. The canonical
`Remove-InstallRuntimeContent` / `remove_install_runtime_content` helper keeps
`.install.lock`, `.install.lock.pid`, `.install.lock.pid.reap`, and
`.install-stage` in place; the install root may therefore remain after purge.
Dead-owner staging reap remains with the self-staging protocol on subsequent
invocations, not with purge. Moving the lock to a new
path would not exclude an older installer holding the original lock, so purge
preserves the existing identity instead. Removal errors stop that purge rather
than reporting success. Nested links are unlinked, never traversed; filesystem
roots, user homes, and linked install roots are refused. Callers may instead
supply immediate-child names (`-EntryNames` on PowerShell; positional names
after the root on Bash). All names are validated before removal, coordination
entries cannot be selected, and unselected children remain untouched. Explicit
empty/null PowerShell selections refuse rather than falling back to purge.
Omitting the selection preserves existing purge behavior; the helper does not
establish product ownership, acquire the transaction or retire live processes.

Destructive adapters bind an unambiguous root before acquiring their transaction;
Logger and MCP refuse parent-traversal components rather than mixing native
filesystem traversal with Python's lexical normalization. POSIX removal children
use the existing finite-process supervisor and settle descendant writers before
returning or propagating a timeout. Its explicit caller-held mode needs no
runtime process-utility dependency; without a construction descriptor it does
not establish storage-custody retention after abrupt caller death. Existing
construction callers retain their descriptor-backed contract.

The state-preserving native adapters share
`libs/installer-engine/installer_engine_uninstall.py`, packaged through the
existing installer-engine synchronization/materialization owner. Native callers
retain their whole-install transaction, service STOP and registration handling.
The helper owns a finite, payload-declared artifact plan, typed or stamped
product ownership, read-only policy guards and canonical generation/snapshot/
redirect custody through selective native deletion. Its `--check` performs
structural admission only; deletion repeats ownership, inventory, guards and
current-user process attribution under custody. A matching deploy manifest is
removed last and retained as retry proof on cleanup failure.
An existing manifest is retained byte-for-byte. A stamped-only installation
records untyped product retry evidence, never synthesizes command-publication
ownership from its teardown admission.
An explicit `--check --check-consumers` additionally acquires that removal
custody and checks consumers before a non-daemon caller's first mutation;
ordinary daemon adapters retain their owned service-STOP ordering. Finite
`bin_entries` and `script_entries` may name nested files: every path segment
is validated, only declared immediate children and their own bytecode are
selected, and unknown siblings are retained.

Agent MCP's `scripts/uninstall-profile.json` uses the version-4
`copilot-extensions.installed-footprint` current-document contract. Its strict
fields are `version`, `schema`, `plugin`, `revision`, `contract`, `producers`
and `change`. The serialization version and semantic footprint revision describe
different facts; `producers` is the sorted list of source scopes the contract
covers. `contract` contains `profile`, `effects`
and named `recognizers`; its version-1 finite profile is the same inventory
consumed by the shared helper and MCP's native adapter. There is no second native
list or runtime source-history ledger. Existing version-1 finite profiles retain
their own path. The canonical provider also reads version-2 histories through
an adapter that validates them and exports only their effective current contract,
without rewriting the installed document.

Source-only edits to producer code leave the declaration unchanged: they do
not change `revision`, `change` or the number of compatibility rules, and the
declaration carries no hash of its producers. Version 3 documents also recorded
per-scope source digests that every source edit had to refresh in the same pull
request; version 4 drops them under the repository's no same-PR hash pins rule.
Readers still accept version-3 digests without comparing them, and converting a
version-3 document to version 4 preserves the effective contract and its
revision. Semantic changes, including producer-scope changes, require the next revision
and a `change` with `from_revision`, an exact introduced/changed/retired `delta`,
and `dispositions` for every retired identity. Effect entries are assessed
individually. A retired descriptor must reference an equivalent retained current
descriptor (`action: retained`, `target`, `reason`) or explicitly preserve unknown
remnants (`action: preserve-unknown`, `reason`). Neither action grants deletion
authority. Only the current assessment ships; Git owns earlier source assessments.
The source guard compares normalized contracts against the real published baseline
and continues to reject omitted or missing producer scopes.
Producer scope identity remains part of the comparison even though digest values
do not: retiring `src` cannot claim equivalent retention in the unrelated
`scripts` scope.

Named layout recognizers and the finite reset inventory are the explicit support
portfolio: supported predecessor artifacts such as `.venv` and `venv` remain
declared, rather than being rediscovered by unioning historical inventories.
Compatibility is practical and removable, not a promise to support every source
revision forever. Retiring a layout rule is a semantic change with a disposition;
unrecognized incumbents remain preserved and select independent fresh construction.
Unknown required incoming semantics still fail explicitly before effects.
The [version-skew pattern](patterns/service-contract-evolution.md) governs later
adapter retirement and the supported upgrade/rollback window.

The constructor requires the exact declaration beside its executing provider.
Uninstall uses the provider beside its executing inventory helper, including for
plain v1 profile decoding; it never loads a newer provider from another payload.
Other source dependency fallbacks retain the existing byte-identical canonical
owner pairing. Thus frozen older payloads
keep their older reader/document pair; they are not redirected to the new schema.
New readers support v2/v3/v4 in the same payload whose declaration switches to v4.
An old-reader/newer-document mismatch is an explicit pre-effect refusal, never an effectful
probe followed by an older retry. Current, predecessor and rollback fixtures
exercise these actual loading seams. Trusted declarations are ordinary unshared
files with a separate 1 MiB read bound accommodating already-produced v2 histories;
installed deployment/selection/completion markers retain their 64 KiB bound.
Current-document size is independent of source-update count.

Additional effect descriptors distinguish disposable tools/control state,
identity-bound processes and owned children, registrations (none for MCP's
installer), shared PATH integration and preserved configuration/data/locks.
These descriptors are data, not executable deletion or termination selectors.
Native owners still resolve and validate the addressed installation and every
effect under their existing custody.

The co-packaged `installer_engine_footprint.py` independently recognizes the
legacy versioned layout using the deployment, selection and completion markers,
supported footprint/schema/contract ranges and ordinary-file checks. The known
legacy layout is revision 1, independent of the incoming manifest revision.
The deployment's existing `runtime_version` must equal the selected generation;
an old deployment record plus a newly completed/selected candidate is not
integrated-layout reuse evidence.
Missing, corrupt, foreign or unsupported evidence returns no match without
discarding the reset inventory or executing installed code. A layout match is
not update permission, source/content qualification, a lifecycle handshake or
a health result. No new installed receipt is required.

MCP's native installers now pass that maintained footprint into the existing
attached construction session under the same installer lock/execution owner.
The shared source-manifest loader keeps maintained history separate from the
small installed-marker read budget, including construction, process retirement
and control reset.
PowerShell preserves an exited construction owner's captured stderr and exit
code when its input pipe has already closed.
A compatible layout can reuse an admitted candidate, including the selected
same-input replacement generation. Otherwise construction is fresh: an occupied
target receives a distinct `repair.<id>` generation, without rewriting the
incumbent or requiring its completion receipt. Healthy incumbent references
remain retained; unusable selectors/completion evidence do not veto either
footprint-enabled construction path. Completion reads accept only ordinary,
bounded files, not FIFOs or oversized evidence. Source identity remains pinned
independently of the physical generation name; MCP still advertises that exact
generation, including a repair suffix, for operational cutover comparisons.
The optional protocol leaves other callers unchanged.
MCP deployment manifests record the selected physical generation for ordinary
and source-backed installs. Its native readiness checks validate the original
payload/source separately from an admitted exact repair suffix, then require
that selected completed slot rather than a healthy fallback. The shared POSIX
readiness fragment uses the same read-only identity helper for Bridge and
Dispatch; PowerShell keeps ordinary package readiness Python-free.
Fresh construction now requires MCP's finite incumbent-process settlement after
activation, separately from completion, and skips incremental graceful handoff. The
reaper reuses the native current-user census, binds exact kernel births and pins
Windows process handles or Linux pidfds. It pauses admitted parents while closing
their descendant trees, refuses protected/current/excluded or uninspectable
children, then waits for every pinned member's exit. Failed pre-termination
inspection resumes the paused members. It never uses PID files, numeric tree
kills or process-group signals as retirement authority. Fresh mode also covers
known legacy `.venv`, `venv` and `tool` launch paths without an old deployment
receipt. A disabled version-reap override requests check-only admission: it cannot
report remaining old owners as settled. Incremental callers retain best-effort
behavior but report unconfirmed retirement as incomplete.

Fresh settlement holds the addressed socket home's existing cutover lock, then
acquires its ordinary serve-instance lease and deadline-bounded routing lock
before resetting declared control files. A live current owner or endpoint,
uncertain passive scope or unsafe path makes reset incomplete without deleting
that state. Reset preserves configuration, durable state, logs, unknown entries
and lock-file identities; it never runs whole-uninstall or collects old code.
The control home follows the forwarder's `AGENT_MCP_SERVE_SOCKET` override or
default socket-home selection, not the code-root argument. Active and previous
routing-only endpoints must also be idle; non-socket control names require
ordinary unshared files, never listening socket artifacts.
On Windows, a loopback connection timeout alone is not evidence of death:
reset additionally requires a successful exclusive bind to that endpoint.
An occupied or unverified bind preserves the controls and reports failure.
Global commands and the final deployment record publish only after reset
succeeds, so interrupted integration cannot gain incremental recognition from
the candidate completion marker alone. MCP remains on-demand afterward.

The reaper uses procutil's optional
[`RetirementCustody`](../libs/agent-procutil/README.md) finite-worker API so
installer death cannot strand its externally paused originals. The worker
retains the native pins outside the production caller's cleanup boundary;
lost caller custody resumes remaining originals rather than authorizing further
termination. It reuses the already-adopted Windows broker, never installs a
broker or requires a legacy runtime receipt to gain update permission.

An identity disappearing before its tree is frozen is unconfirmed settlement,
not success. Exited pins never seed later PID ancestry, every paused member's
executable protection is rechecked, and an excluded root missing from census
refuses retirement. Linux descendant observation may retain partial rows for
unrelated nondumpable tasks; selected roots/children must remain fully inspected.
An empty Linux command line is skipped only after a same-birth, single-thread
zombie/dead-group observation or a positive `PF_KTHREAD` kernel-task flag.
A zombie main thread with surviving userspace workers
refuses census instead of hiding a potentially active runtime.
Missing command-line, executable or identity files use the same group-exit
proof; a leader exiting between reads cannot bypass it through a file-not-found
exception.
Kernel stat parsing preserves opaque task-name bytes, including non-UTF-8
names, without weakening birth, state or thread-membership checks.
The ordinary non-signaling uninstall census retains its existing strictness.
Current-slot protection covers both image and launch path, including new
descendants and same-birth execs. Retirement retains the canonical publication
lease so another compliant publisher cannot change the selected generation
during that scope.

External pinned retirement is supported on Windows and Linux; another platform
with a live old owner refuses rather than substituting PID-only termination.
This bounded process boundary does not clear disposable control state, remove
old code/reactivation routes, or qualify installed-host survival. The complete
manifest-driven reset remains a native lifecycle obligation.

`tools/check-install-contract.py` requires this first adopter's declaration to
cover the complete `scripts` and `src` producer trees and both to exist.
Coverage cannot be narrowed to selected files to hide a new producer. A
semantic footprint change must carry its manifest revision and delta;
published history is compared with the local publication merge-base, PR base, or CI push
parent rather than trusting a rewritten baseline. Producer edits are not
acknowledged by hash. Neither the earlier digests nor this guard compare the
declaration with what the legacy installer actually creates; the uninstall tests
use fixed fixtures, and [footprint conformance](../tools/footprint_conformance.md)
covers the Manager-owned application footprint, not this layout. An isolated
install, inventory and uninstall check for it is tracked in the
[Conflict-Free Submissions effort](../efforts/2026/12/13%20conflict-free-submissions/README.md). The complete append-only
manifest has a separate bounded 1 MiB reader; selectors, deployment evidence and
completion markers retain their 64 KiB budget. Construction and the source guard
use the same manifest reader, so valid history is not mistaken for one small
runtime marker and an oversized publication is refused before rollout. This initial data
provider alone neither executes effects nor grants update permission; native
construction and process settlement consume the applicable parts separately.

Worktrees uses its existing whole-action command lifecycle and the standard
self-stage/re-exec path. Its pre-stage admission returns early for a genuinely
absent default footprint without creating a runtime. Staged ownership resolves
at the original source only through the inherited live lifecycle. Process
inspection recognizes that exact teardown owner, native caller and canonical
staging watchdog, never arbitrary Python ancestors. A nonempty legacy Worktrees
`lib` refuses until its ownership has an explicit migration path.
Watchdog matching accepts only the trusted literal body or its exact Bash 3.2
quoted-heredoc backslash-newline rendering, not arbitrary whitespace/code changes.
When project commands or receipts exist, cleanup resolves an already completed,
selected-source-qualified interpreter read-only; it never constructs a runtime
to uninstall one. A stamp-only project with neither candidate needs no runtime.
Missing or foreign ownership still refuses before project-command mutation.
Uninstall resolves the existing CWD-based project policy before admission and
forwards that effective name through lifecycle and staging re-execution.
An explicit project name retains precedence.
Worktrees also checks exact owned global/update commands before accepting a
finite `absent` result, including a missing or durable-only runtime root.
Orphaned owned commands without runtime ownership evidence refuse without
creating staging or deleting their bytes; foreign/custom-root commands remain.
Process attribution preserves native argument boundaries rather than reparsing
a display command. On macOS, the co-packaged stdlib-only
`installer_engine_uninstall_darwin.py` uses libproc and sysctl to inspect a bounded
current-user census, verifying process incarnation and executable identity
around exact-argument capture. Unavailable inspection, ambiguous ownership,
partial native results and excessive census churn refuse explicitly. This
observation does not replace transaction custody or qualify session survival.
Shell-only adopters also co-package `installer_engine_process.py`: POSIX finite
deletion uses its bounded child owner even without the Python installer facade.
Global command selection uses the co-packaged
`installer_engine_commands.py` and exact current native-writer templates, not
root/module strings in comments. Modified, foreign and unrecognized programs
remain. Cmd wrappers that delegate to PowerShell require their exact owned
peer; independently executable MCP/Machines cmd programs are checked against
their complete native templates. Index separately admits its exact installed
and product-verified session-stamped lifecycle-gate forms at the default root.
Source-bearing legacy commands may also match the installed deployment's
recorded artifact path, rendered through the current trusted writer. That path
is literal template data, never a source to execute or project-command ownership.
With no candidate commands, the matcher validates the module and root paths
without reading payload sources. With candidates, missing or malformed trusted
sources refuse ownership. Fixed-default-root wrappers never belong to a
custom-root uninstall; writers that support custom roots are rendered against
the exact selected root. The caller owns ordinary-file and installation custody.
Logger also recognizes the pre-queue global PowerShell family recorded at
`bea4d7bb70c2ec727b2f38caeff9ec84eaca26c2` using command-bound SHA-256 digests of
the complete bodies after the same BOM and CRLF normalization as current
templates. The full bodies remain in `tools/fixtures/logger-pre-queue`, not in
every packaged installer. They are never executed. Default-root and paired-CMD
checks remain mandatory; edited siblings stay foreign.

Native Linux daemon STOP uses the separate co-packaged
`installer_engine_stop.py`; the finite-removal helper still never stops a
process. Before service control, the caller captures each admitted daemon's
PID, kernel birth ticks, UID, boot identity and command-byte digest. After
service STOP, it opens a pidfd and verifies that original admission before
signaling the bound process. A replacement refuses rather than acquiring a
fresh identity; an already-gone original settles without a numeric-PID signal.
Unknown child/transport ownership and unavailable kernel-bound signaling refuse.
Admission records contain no plaintext command arguments. Bridge console
entrypoints and their shebang-expanded form, and Vault's persistent foreground
handoff arguments, use the same admission as their actual native unit writers.
Before service control, unit admission validates the active `[Service]`
executable/launcher and root-bound working directory together. Comments cannot
establish ownership. Dispatch's coordinator and supervisor registrations have
separate exact writer forms; a supervisor registration must name its own unit.
The loaded manager's command, working directory, fragment and load/activity
state must also agree; checking the on-disk main unit alone is insufficient.
Drop-in overrides and unparseable effective properties refuse explicitly.
Proven inactive, unloaded legacy registrations may be removed without issuing
service stop/disable against an unverified loaded registration. Effective
command values are passed through stdin and are not printed in diagnostics.

**Managed-Python removal target:** uninstall and dry-run work without PATH or
Windows-launcher Python. Their launchers resolve PATH `uv` and use an
already-prepared managed environment under the
[project-owned contract](#project-owned-managed-python), with downloads,
dependency resolution and repair disabled. Before removal, retain the existing
proof that uv and the selected interpreter's executable, prefix, base prefix
and base interpreter are outside every removable root. No guessed Python
location, target-owned environment or creation of another interpreter is a
fallback. Missing eligible tooling gives an actionable explicit result, not a
partial removal. The [setup plan](../efforts/active/source-managed-runtime-installs/managed-python.md#validation-and-completion)
keeps actual no-Python-PATH uninstall/dry-run and retained-root qualification open.

**Current legacy removal adoption:** CodeSpaces, SSH and Pull Requests select
their exact already-prepared UV-managed installer interpreter through bounded
native capture. Executable, prefix, base prefix and base interpreter remain
outside the removable root. Admission-only and supported dry-run paths use that
same non-provisioning selector; missing UV, preparation or provider support
refuses without downloads or ambient Python/launcher fallback. Raw checkout and
materialized payloads use their existing installer-engine support bindings.
Construction's bootstrap resolver retains its separate behavior.
Other finite native adapters use the same executable/prefix/base closure
checks and enumerate all available PATH candidates. An activated removable
venv, broken first executable or physical alias cannot hide a later eligible
external interpreter. Windows legacy adapters enumerate installed launcher
targets without asking the launcher to provision one.
Broker-capable Windows native install and uninstall share the construction
driver's existing Python 3.11+ bootstrap prerequisite. Their uninstall selectors
require an external interpreter outside the removable runtime and prefix/base
closure; they never provision one to remove an installation. Other finite
selectors retain their existing Python floor. A candidate launch failure rejects
that candidate, not the remaining search.

Before removing its broker, the native installer retains execution-driver and
whole-install custody, completes structural admission and stops only its
identity-verified services. `--admit-removal` then checks current consumers under
the canonical runtime/snapshot/redirect custody without deleting code or
stopping any process. That finite check releases generation/publication leases
before the installation owner removes the broker, whose removal takes its own
leases. Runtime deletion rechecks admission under custody and refuses while an
adopted or pending broker configuration remains. CodeSpaces still refuses an
existing Connection Owner task or live/reconnect transport; broker removal does
not bypass that admission or retire those unrelated obligations.

CodeSpaces' native POSIX whole-action transaction can use an existing `flock`
capability on the same persistent install inode without Python, including cold
stamping. Its existing-Python fallback uses attached, Bash-3.2-compatible
transport; EOF settles an owner waiting for admission as well as a holder.
When neither capability exists, mutation refuses without provisioning.
MSYS retains the native Windows inode owner rather than assuming a POSIX
`flock` port is interoperable. Read-only status needs neither lock capability.
New POSIX CodeSpaces transaction roots are created with private permissions
under both backends, independent of a group-writable caller umask. Existing
unsafe roots still refuse without permission changes.
Machines/Containers legacy removal accepts only its root override; unsupported
preview/check/force/context/profile options refuse before staging or admission.
The private adapters also reject trailing options rather than silently dropping
them and performing removal.

Installation-cell/managed roots, mutable development claims, linked ancestry,
unrecognized legacy venv directories, foreign ownership, conflicting leases
and unattributed live consumers refuse explicitly. Released coordination files
remain; their existence is not proof of a live holder. Product profiles preserve
unknown contents, databases, configuration, authentication and transport state
by default. A transport guard may refuse removal until its active/reconnect
dependency closure has independent custody. Index's default nested engine is
included in the same ownership admission, including nested cell/managed/foreign
metadata refusal under custody; an external engine override is not silently
enrolled. Explicit purge remains a separate, destructive native caller action.
Finite writer timeout settlement does not qualify whole-transaction custody
after abrupt caller death, live Copilot survival or fresh SSH reconnection.

`agent-bridge` holds the same fail-closed lock for `install` and `update` (POSIX:
`flock` on fd 8; without a `flock` binary, the same `flock(2)` lock taken through
Python, so it still excludes PowerShell and `flock` holders of `.install.lock`;
the pid-symlink fallback only when neither is available, which excludes only other
runs that also lack `flock(2)`; default wait 150s). It
distinguishes the two non-success outcomes: another install holding the lock for
the whole wait exits **75** (reported by `update` as `blocked_by_lock`, never as
success), and a lock fault exits 1.
It is distinct from the binstub's `.provision.lock`, which only single-flights
first-use provisioning around the installer call in unadopted wrappers.
Windows Worktrees `stamp` is a native driver request before publishing its
snapshot pointer or global binstub, and binds the files its selected snapshot
copier can retain. Its payload dispatcher and global binstub use request-local,
nonblocking driver admission while holding their respective first-use locks;
they release the lock before retrying a busy driver, recheck selection on each
attempt, and never replay pending work. An unsettled queue fails rather than
being retried as ordinary contention. A selected installer lacking the
nonblocking first-use contract is refused until explicit install or repair
through the selected authority; standalone installation cannot override
project authority.
The contract marker is a compatibility check, not execution authority.
The canonical version-1 payload shim and Bridge/Dispatch retained command gates
serialize stale PID-link revalidation with `.provision.reap.mutex` when `flock`
is unavailable. They install cleanup before acquisition, release only a mutex
they acquired, relinquishing custody before directory removal so a signal cannot
remove a peer's replacement. They exit 130/143 on INT/TERM rather than continuing provisioning.
An unowned mutex is never removed automatically: after 30 one-second retries,
the caller exits 126 with an explicit repair diagnostic. This also bounds refusal
after an untrappable interruption or death between `mkdir` and ownership recording.
Waiting for a live provisioning PID remains separate and is not subject to that
reaper-mutex retry budget.
Vault's cold primary/payload commands and legacy session bootstrap instead submit to the packaged
installation driver's canonical queue before taking any outer provisioning
lock. They retain the inner canonical installer lock, publication admission,
source identity and default service recipe. Healthy invocation bypasses driver
work; missing support and unsupported cold namespaced/platform paths refuse
without a legacy foreground fallback. Vault's hook selects only canonical
stamp or provision, retains its healthy/non-deployment no-ops and emits only
`{}` plus a diagnostic launch acknowledgement, not a completion receipt.
It neither holds nor reaps the old PID-based reconciliation guard.
Other bootstrap hooks and explicit installer entry points remain separate,
unadopted callers. The
[driver contract](../libs/update-driver/README.md#fixed-first-use-handoff-and-vault-command-adoption)
owns the native waiter, receipt/result and qualification boundaries.

MCP's legacy session-start adapter also submits its own fixed `init`-backed
`stamp` or `provision` recipe through the packaged `mcp-recipes-v1` receiver.
It preserves MCP's source-qualified selected/completed readiness, filesystem
project and default legacy publication admission. It does not import Bridge's
`install` service contract, call an initializer directly or reap historical PID
records. The hook's `{}` output and 15-second launch budget do not attest durable
acceptance or installation completion. Windows retains setup-provided Python
3.10+ on PATH; qualified Linux cold admission is a distinct lane.
MCP commands, explicit initializers, selected snapshots, custom roots and macOS
remain separate. See [MCP installation](../plugins/agent-mcp/README.md#install)
for the owning adapter's support and diagnostic boundaries.

### Update-in-progress marker — installer self-reports a live transition (#5066)

A **separate** concern from the completion marker above: that one records
whether a *build* finished; this one records whether the *live-service*
update/start lifecycle (drain → stop → stage → start, or a zero-downtime
cutover) is **currently in flight** — seconds to a couple of minutes, during
which the daemon can legitimately be briefly down or mid-handoff. Before
this, nothing locally visible could distinguish "correctly mid-transition"
from "actually dead and never came back" (an interrupted agent-bridge cutover
left its daemon unavailable for several days), so a local liveness watchdog had to rely on a
caller-side wrapper around every manual update — exactly the kind of
fragile convention this marker eliminates, including for *automatic*
self-update cutovers that nothing ever wraps.

Each live-service installer (`agent-bridge`, `agent-dispatch`) writes its
own well-known, documented marker at `$INSTALL_DIR/update-in-progress`: a
file containing a single epoch-seconds expiry (20 minutes past write time
by default — generous past any observed real cutover), atomically published
(temp-file + rename, never a truncate-then-write race for a reader) at the
start of `do_update`'s/`do_start`'s live-service branch, **after** every
"nothing to do" early return (an already-healthy daemon, a forwarded host
route, a lock-contention defer) so the marker is never set when nothing is
actually happening. Any downstream consumer (a local liveness watchdog, a
diagnostic tool) can check
`[[ -f "$INSTALL_DIR/update-in-progress" ]] && (( $(cat ...) > $(date +%s) ))`
without needing any plugin-specific caller-side cooperation.

**Reference-counted, not single-owner.** A long-running `do_update`/
`Invoke-Update` and a short `do_start`/`Invoke-Start` can legitimately
overlap (neither serializes against the other beyond the install lock each
already takes independently). A naive "last writer wins" marker breaks
here: the short call's exit-time cleanup would delete the marker while the
long call is still genuinely mid-transition. Both languages instead guard
a small on-disk counter with a dedicated lock — **`flock` on a separate fd
(never the main install-lock fd)** for `.sh`, a named
**`System.Threading.Mutex`** for `.ps1` (the Windows cross-process
primitive; `flock` has no Windows equivalent) — so the first caller to
enter (count 0→1) writes the marker with a fresh expiry, later concurrent
callers just increment, and only the caller that brings the count back to
0 actually removes the marker. A same-process nested call (`do_update`
calling `do_start` internally, where that pattern exists) is tracked via a
process-local "already held" flag so it reuses the outer holder's slot
rather than double-incrementing.

**Scope: covers the installer's own lifecycle only.** This marker is
written by the `do_update`/`do_start` (`Invoke-Update`/`Invoke-Start`)
code paths in these install scripts. It does **not** cover
`agent-dispatch`'s coordinator-driven self-deploy/successor-respawn paths
(the coordinator process redeploying or replacing itself without going
through the installer's CLI entry point) — a consumer watching this marker
sees no transition during those, and must not assume it has full coverage
of every way the daemon can restart.

Cleared on **every** exit path uniformly — success, a cutover-then-fallback,
a failed update's rollback, or an unhandled error — via a single cleanup
hook per language rather than scattered manual clears at each return site:

- **`.sh`:** a **global `trap _clear_update_marker EXIT`**, set immediately
  after the first `_write_update_marker` call — never a function-local
  `RETURN` trap, since under `set -euo pipefail` an unexpected command
  failure terminates the whole script rather than returning normally, and
  only an `EXIT` trap is guaranteed to still fire in that case.
- **`.ps1`:** `Write-UpdateMarker` followed by `try { ... } finally {
  Clear-UpdateMarker }` wrapping the remaining live-service body —
  PowerShell's `trap` statement only fires for terminating *errors*, never
  a clean `return`, so `finally` is the correct primitive here (the same
  one `agent-bridge/scripts/install.ps1`'s `Invoke-Update` already relies on
  for releasing its install lock on every exit path, `exit` included).

### POSIX parity (`.sh`)

The `.sh` installers carry the **same** `install-contract:v4` blocks as `.ps1`,
byte-identical per language and enforced by `tools/check-install-contract.py`
(self-stage prologue, smoke seam, and the `_source_kind` env-fallback that honors
`COPILOT_PLUGIN_STAGED_FROM`). Two POSIX-specific choices mirror the Windows
behavior:

- **Watchdog kill uses the process group, not `taskkill /T`.** The staging parent
  launches the staged child under bash **job control** (`set -m`), giving it its
  own process group; on deadline it kills the **whole group** with
  `kill -- -<pgid>` (the POSIX twin of `taskkill /T`), so grandchildren die too.
- **Exit-code propagation via `wait`, not `setsid -w`.** Job control's `wait`
  returns the staged child's real exit code, so a genuinely failed install
  surfaces non-zero. `setsid -w` is deliberately avoided — on some util-linux
  builds it swallows the child's exit code (returns 0), which would mask a
  failed install.

The completion-marker primitive (`versioned_runtime.py`) is already
cross-platform, and **all 11 `.sh` installers are fully wired** (self-stage +
watchdog + smoke + `_source_kind` + toss-before-build + mark-after-health-gate).
The marker/toss body-wiring is per-plugin, not mechanical: the link-name is
derived as `basename "$LINK_DIR"` (`venv` vs `.venv`), and mark-complete is
placed relative to each plugin's health gate — on its own line before
`_versioned_activate` for the external-gate (daemon) plugins, or inside
`_versioned_activate` (after the gate) for the CLI plugins that fold the gate in.
`agent-bridge/scripts/install.sh` is the reference.

## SAC-safe launchers (Windows)

Smart App Control (SAC), enforcing on Windows 11, hard-blocks two unsigned,
zero-reputation binaries that a default `uv` install produces:

1. the uv-managed venv `python.exe`, and
2. the per-entry-point console-script trampoline `…\Scripts\<name>.exe`.

Both fail with `CodeIntegrity` event **3077** ("did not meet the Enterprise
signing level requirements"). Because these plugins ship publicly on GitHub, the
fix must **not** require downloaders to disable SAC.

### Legacy adoption (Windows `install.ps1` / `init.ps1`)

The signature-driven Python discovery below describes the current legacy
implementation. The [setup-owned Python prerequisite](../visions/plugin-services/README.md#setup-owned-python-prerequisite)
and [compiler-free amendment](../efforts/active/lean-runtime-dependencies/compiler-free-execution.md#python-prerequisite-boundary)
now require project-declared, `uv`-managed Python and PATH-`uv` app launchers,
not trusted PATH Python or signed-system-Python discovery. The numbered
construction/launch steps below preserve legacy implementation evidence only;
they are not an exception allowing new launchers to assume Python locations.
Windows code-integrity enforcement and avoiding console-script trampolines
remain independent requirements. Before migrating SAC-enforcing hosts, the
[setup plan](../efforts/active/source-managed-runtime-installs/managed-python.md#validation-and-completion)
requires successful managed-Python cold setup and launch with policy enforcing,
or explicit resolution of the supported-distribution/platform constraint.
A refusal-only test is not Windows success; neither policy disablement nor
ambient/signed-system fallback satisfies the target. The source migration is
not complete merely because that intent is recorded.

1. **Build the venv from a PSF-signed base Python via `--copies`.** Resolve a
   signed interpreter (`py -3.x` whose `Get-AuthenticodeSignature` reports
   `Valid`) and run `& $signedBase -m venv --copies $VenvDir`. `--copies`
   embeds a real copy of the signed `python.exe` in the venv (Authenticode
   survives the copy), which SAC trusts. Rebuild an existing **unsigned** venv
   the same way. Fall back to `uv venv` (unsigned) only when no signed Python
   exists, with a loud warning — those hosts stay SAC-blocked until a signed
   Python (python.org / Store) is installed.
2. **Launch via the signed venv python, never the trampoline.** Every launch
   path — the `~/.local/bin/<name>.cmd` binstub, the service start script, the
   scheduled-task action, and any in-installer `version` / status probe — must
   invoke `"<venv>\Scripts\python.exe" -m <package>`. Never invoke
   `…\Scripts\<name>.exe`.
3. **The legacy `<name>.exe` may still be *matched* for migration** (e.g. a
   `Get-RunningProcess` PID/path lookup that also recognizes the old trampoline
   process), but it must never be *launched*.
4. **Reputable unsigned wheel `.pyd`s** (pydantic_core, etc.) pass SAC via ISG
   reputation — only the locally generated, zero-reputation trampoline and the
   uv-managed python are blocked, so dependencies need no signing.
5. **Strip the trampolines after install.** `uv pip install` regenerates the
   `…\Scripts\<name>.exe` console scripts every time, so each installer removes
   them (every `agent-*.exe`, incl. sibling provider trampolines pulled into a
   shared venv) right after the package install via the shared
   `Remove-ConsoleTrampolines` helper (`# install-contract:v3 strip-trampolines`
   block, byte-identical across plugins). Nothing launches them — binstubs,
   services, and probes all use `python.exe -m <pkg>` — so removal is safe and
   keeps the venv free of SAC-blocked PEs. POSIX console scripts are the
   sanctioned launch path and are **not** stripped.

Reference implementation: `Get-SignedBasePython` + `New-SignedVenv` and the
`"$VenvPython" -m <pkg>` launchers in
`plugins/agent-bridge/scripts/install.ps1` (mirrored in `agent-worktrees`,
`agent-codespaces`, and — in their `init.ps1` — `agent-containers` and
`agent-mcp`). `tools/check-install-contract.py`
flags any `install.ps1` that launches the `…\Scripts\<name>.exe` trampoline.

> **Enforcement scope:** `check-install-contract.py` enforces each plugin's
> *canonical* runtime entrypoint — `install.ps1`/`install.sh` when present,
> otherwise `init.ps1`/`init.sh`. `agent-containers` and `agent-mcp` ship only
> `init.*`, so they are checked there; plugins with both (`agent-codespaces`,
> `agent-worktrees`) have `init.*` delegate to `install.*`, so only `install.*`
> is enforced. The SAC trampoline rule applies to whichever `.ps1` is the
> canonical entrypoint.

## Binstub format (Windows)

The direct `python.exe -m <pkg>` example and launch rule in this section describe
**legacy adoption**, like the SAC implementation above. New/migrated app
launchers use [PATH `uv`](#project-owned-managed-python) with the selected
project's declared environment, not an assumed interpreter location. Preserve
the argument-forwarding, exit-code and SAC constraints when making that change.

The existing format fixes *what the binstub is*. Each Windows entry point in
`~/.local/bin` is deployed as **two files**:

- **`<name>.ps1` — the primary.** PowerShell's command resolution ranks an
  ExternalScript (`.ps1`) above an Application (`.cmd`/`.exe`) **within the same
  directory**, so a bare `<name>` typed (or spawned) in pwsh resolves to the
  `.ps1` — no `PATHEXT` change required. The body forwards the argument array
  verbatim with `@args`:

  ```powershell
  $env:PYTHONUTF8 = '1'
  & "<venv>\Scripts\python.exe" -m <pkg> @args
  exit $LASTEXITCODE
  ```

- **`<name>.cmd` — the fallback.** Kept for non-PowerShell callers (cmd.exe, a
  bare `CreateProcess`/`PATHEXT` spawn, `cmd /c` Windows Terminal profiles, ssh
  launchers) that cannot resolve a `.ps1`. Forwards with `%*`.

Standalone application front doors render ordinary Windows file-root aliases
consistently: extended drive and `UNC` spellings become their ordinary drive
and UNC forms before quoting only when their components retain ordinary Win32
semantics. Trailing-dot/space names, reserved devices, traversal and alternate
streams retain their extended spelling; other device namespaces stay unchanged.
This is launcher presentation, not a relaxation of physical-root or ownership
checks; explicit environment root overrides retain their existing precedence.

### Why `.ps1` is primary, not `.cmd`

A `.cmd` forwarding `%*` **re-tokenizes** the command line through cmd.exe's
parser, which mangles — and can *inject* — shell metacharacters. For a payload
like `agent-bridge send peer 'echo "x" && ls | grep $HOME'`, cmd strips the
quotes, splits the argument, and executes `ls`/`grep` as separate commands
(operator injection). `setlocal enabledelayedexpansion` + `!args!` does **not**
fix this (embedded `"` still breaks it, and `!` is corrupted as the expansion
sigil). PowerShell hands the script an already-parsed argv array and `@args`
splats it to the child with correct Windows quoting — one parse, no injection.
Validated against quotes, `&&`, `|`, `;`, `!`, `$`, and globs. This matters
most for `agent-bridge send … '<cmd>'` and `agent-codespaces ssh … --remote-cmd
'<cmd>'`, whose payloads are themselves shell commands.

### The earlier-PATH-shadow gotcha

PowerShell prefers `.ps1` over `.cmd` **only within one directory**. Resolution
is still PATH-order first: a same-named stub in an *earlier* PATH directory
wins regardless of extension. A stray `pip install`'d `<name>.exe` in a system
`Python3xx\Scripts` that precedes `~/.local/bin` will shadow the binstub (both
`.ps1` and `.cmd`) and silently re-introduce SAC blocks and arg mangling. When
diagnosing, check `Get-Command <name> -All` resolves to `~/.local/bin` first;
if not, uninstall the shadowing package from the offending Python.

### Rules

1. Deploy **both** `<name>.ps1` and `<name>.cmd`; the `.ps1` body uses `@args`,
   the `.cmd` body uses `%*`. Current legacy bodies launch `python.exe -m <pkg>`;
   migrated bodies delegate through PATH `uv` under the managed-Python contract.
2. Write the `.ps1` **after** (or alongside) the `.cmd` in the same dir so it is
   the preferred resolution; never deploy a `.cmd` without its `.ps1` sibling.
3. `uninstall` removes **both** files; `status` reports the `.ps1` as primary
   and warns if only the `.cmd` is present.

Reference: `Write-Binstubs` in `plugins/agent-bridge/scripts/install.ps1`,
`Deploy-Binstub` in `agent-codespaces`, `Deploy-Binstub` /
`Deploy-GlobalBinstub` (+ static `bin/agent-worktrees.ps1`) in
`agent-worktrees`, and the `init.ps1` binstub deployers in `agent-containers`
and `agent-mcp`.

## Deploy manifest (schema_version 3)

Written atomically (temp file → move). One shape for all plugins:

```jsonc
{
  "schema_version": 3,
  "service": "<plugin>",
  "deployed_at": "…Z",
  "deployed_by": "<machine>-<platform>",
  "source": {
    "kind": "local" | "marketplace",
    "path": "<plugin dir>",
    "repo": "copilot-extensions",
    "plugin": "<plugin>",
    "version": "<pyproject version>",
    "commit": "<short>|null",   // local only
    "branch": "<branch>|null",  // local only
    "dirty": false              // local only
  },
  "venv": "<venv dir>",
  "runtime": "python"
}
```

## Source = where the installer runs from (no flag)

The footprint's source is **inferred from the installer's own location**, never
a flag:

- plugin dir under `~/.copilot/installed-plugins/copilot-extensions/…`
  → `source.kind = marketplace`
- anything else (a git checkout) → `source.kind = local`

Run the installer from the marketplace plugin dir → marketplace takes over;
`update` keeps pulling from marketplace. Run it from a local checkout → local
takes over. Switching is an explicit act: invoke the installer from the other
location. `status` always reports the current `source.kind`.

An explicitly prepared merged-source payload may additionally carry
`runtime-source.json`. Native Python-runtime installers consume this optional
identity to select a distinct immutable generation while retaining the
original package version in `source.version`; `runtime_version` and
`runtime_source` identify its deployed source assembly. Source-kind inference
and installation ownership are unchanged; payloads without a source receipt
retain their ordinary package-version behavior. Source readers pin the complete
receipt across construction and publication, and deferred source stamps use the
canonical leased snapshot publisher rather than copying a checkout reference.
See the [source preparation tool](../tools/prepare_runtime_source.md) for the
single owner of preparation syntax and metadata semantics. Preparing this
payload does not change Copilot's plugin-content source or disable hooks.

The explicit Worktrees updater's internal `PreparedRuntimeSource` input keeps
the actual installed payload/command owner separate from that prepared artifact.
Registered, module and engine plans resolve the installation root and incumbent
scope through the owner; the prepared artifact must independently pass its own
runtime-scope/machine gate. Commands, deadlines and source-qualified target come
from the admitted artifact. Execution holds the existing owner's managed
`command_binding.py --run-lifecycle` custody, including on the same artifact's
module install fallback. This does not create an installation cell, data root,
new driver, or a public alternative installation command.

Validated complete applications use that owner's existing deferred-runtime
lifecycle admission. The owner checks, management lease and inherited ticket
remain enforced, but no unfinished legacy-manifest reservation is written:
the application installer owns its selectors and completion receipt while the
original command binding remains intact. Legacy native publishers below still
complete their ordinary manifest publication.

SSH, Machines and MCP's native publications under that transaction pin pass their
unbound schema-3 manifest to the original installed owner's existing
`command_binding.py --publish-legacy --write-manifest` operation. The borrowed
management lease supplies ownership validation and atomic publication; a refused
SDK call cannot fall back to replacing the manifest directly. Machines captures
its original source locator before constructing an immutable snapshot, and MCP
retains that locator before activation.
`source.path` therefore retains the owning publisher while `source.version`
remains the prepared package version and `runtime_source` identifies its exact
code assembly. Ordinary unpinned and cell publication retain their separate
existing paths; this does not declare those publishers migrated.

The POSIX installer engine exposes `render_deploy_manifest` with the existing
manifest writer's eight inputs. It returns the same JSON without staging or
publishing into the runtime root, allowing the source caller to use the owning
SDK's publication transaction. The equivalent PowerShell builder is
`Write-DeployManifest -PassThru`. Ordinary `write_deploy_manifest` retains
its own existing staging, publication-evidence and atomic replacement paths.

The full canonical source pin crosses that child boundary in the call-scoped
`COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN` environment entry. Its version-1
capability declaration is the literal `SOURCE_PIN_ENV` assignment in the exact
prepared `versioned_runtime_source.py` that the native frontend will execute,
not a package-version inference or a declaration from a different payload.
The installed owner's existing read-only source CLI first validates the full
pin and assembly. The receiving source CLI then enforces the transaction pin
independently of any frontend-local `--expected-source-identity` sample; neither
can override the other. Revalidation precedes each installer attempt. Native
initialization must invoke that validation whenever the transaction pin is
present, even if `runtime-source.json` disappeared since planning; absence
cannot downgrade the transaction to a package-only build.
Old callers without the entry retain the existing CLI contract; an older
prepared helper without that declaration refuses before installer execution
rather than silently ignoring a required pin. Nothing retires the existing
explicit CLI pin.

A package-version match alone cannot skip a prepared-source update. Its receipt
must match the full source identity, select that completed source slot or its
strictly named distinct repair generation, record the actual selected runtime
version, and name its venv. A healthy selected repair remains current for the
original exact source pin; a foreign receipt or incomplete repair does not.
Source-backed engine construction routes the canonical health-repair-required
outcome through its existing distinct-generation repair owner rather than
rewriting the damaged slot. Ordinary package-only behavior is unchanged.
An ordinary update's requested adopted-Manager recovery survives that fallback,
its control process and final settlement. Runtime-only callers retain their
disabled recovery setting; health repair does not silently broaden that scope.
Completion-probe subprocess failures,
including timeouts, become explicit receipt failures on the collected step,
not exceptions that abort the remaining update portfolio. Native candidate construction and
health remain the installer's responsibility. Ordinary runtime updates clear
inherited transaction pins. This is provider-side, unprofiled legacy-runtime
execution support: Manager's non-marketplace suite-update preflight remains
capability-aware and owns acquisition and whole-portfolio preparation. Fresh
legacy engine repair may prepare its source before inventory is available, using
the same trusted Manager toolkit and incumbent publication custody. The original
service-source lease and exact commit/tree survive repair through suite
preparation/execution; the Manager checkout is only the policy SDK, never an
implicit service-source choice. Its native repair is runtime-only and verifies
the actual selected completed source slot before ordinary suite orchestration.
See [Manager's source contract](../worktree-manager/README.md#independent-runtime-source-acquisition).
Namespaced source execution and profile-specific target selection
are not inferred from this internal API.

> **Self-stage caveat (#935).** When the `install-contract:v4 self-stage` prologue
> re-execs out of the marketplace payload, the installer's *live* path is a
> throwaway `~/.<name>/.install-stage/…` dir — which would read as `local`. The
> resolver therefore honors **`COPILOT_PLUGIN_STAGED_FROM`** (the real payload path
> the prologue recorded) so a staged marketplace install still resolves to
> `marketplace`. Keep this env-fallback in the byte-identical resolver.

The source-kind resolver is the one block tagged for byte-identical replication
across plugins:

```
# === install-contract:v3 source-kind … ===
… Get-SourceKind / _source_kind …
# === end install-contract:v3 source-kind ===
```

## Non-Python plugins (extensions and payload runtimes)

Most plugins here ship a **Python** runtime (a venv + package + binstubs). Some
ship no Python at all (**no `pyproject.toml`**). The Python-specific rules above
— `uv pip install`, the venv build, SAC-safe venv launchers, `_build_info.py`
stamping, `~/.local/bin` binstubs — **do not apply** to these. There are two
shapes:

### Plugin-contributed extension (preferred — no install scripts)

A Copilot CLI session extension can be shipped **inside the plugin** and
discovered directly by the CLI, with **no install step**. Place each extension
at `extensions/<name>/extension.{mjs,cjs,js}` in the plugin; the CLI scans an
**enabled** plugin's `extensions/` dir at session startup and loads it as a
`plugin`-source extension. The canonical example is **context-handoff**
(`plugins/context-handoff/extensions/context-handoff/extension.mjs`).

Prefer `@microsoft/copilot-sdk/extension` for `joinSession` and
`@microsoft/copilot-sdk` for shared SDK exports such as `approveAll`. Copilot
CLI 1.0.113 resolves these names to its bundled SDK; older CLI loaders resolve
only `@github/copilot-sdk`. Keep extension entrypoints self-contained and use
dynamic imports with a legacy fallback only when the Microsoft SDK package
itself is missing (`ERR_MODULE_NOT_FOUND`). Missing dependencies inside a
resolved SDK, missing exports and other initialization failures must propagate,
not select a different SDK. Do not install a separate SDK package into extension
payloads to mask a namespace mismatch.

Such a plugin ships **no `scripts/install.*`**, no deploy manifest, and copies
nothing to `~/.copilot/extensions/`. `copilot plugin update <name>` (or repo
`enabledPlugins` auto-install) is the entire deploy. Two conditions gate
loading, both handled outside the plugin:

- the plugin must be in `enabledPlugins` (a marketplace plugin's `extensions/`
  dir is only scanned when enabled);
- `experimental: true` must be set in `~/.copilot/settings.json` (the CLI gates
  *all* extension loading on it) — ensured by the **agent-worktrees** installer
  (`Ensure-CopilotExperimental`), not by the extension plugin.

Because it ships no install or init scripts, `check-install-contract.py` does not
include it (the checker only scans plugins that have `scripts/install.*` or
`scripts/init.*`).

### Payload runtime with installer (legacy)

The older shape deploys a non-Python artifact **outside** what the CLI can
discover from the plugin dir — so it needs an installer to place the payload and
record a footprint. It is identified structurally by having `scripts/install.*`
but no `pyproject.toml`. Prefer the plugin-contributed-extension shape above for
new extensions; reach for an installer only when the artifact genuinely must
land somewhere the CLI will not scan from the plugin. When an installer is used,
the Python rules still do not apply, but what does:

1. It is still a **runtime** (it deploys beyond what `copilot plugin update`
   does), so it **must** ship `scripts/install.{ps1,sh}` plus an **install
   skill** that runs `install.* update` from the source dir. The two-step deploy
   (payload update → run installer) is unchanged.
2. It **must** write a `schema_version` 3 deploy manifest with a `source` block,
   written atomically (temp+move). `venv` is `null`; `runtime` names the payload
   kind (e.g. `"extension"`); add an `extension_path` (or equivalent) pointing at
   the deployed artifact.
3. It **must** carry the byte-identical `# === install-contract:v3 source-kind`
   resolver block, exactly as the Python plugins do — `update` still re-installs
   from whatever footprint (marketplace vs local) the installer was run from.
4. Output stays ASCII unless the script establishes a UTF-8 context (the
   installers here use `[OK]` / `[WARN]` markers).

`check-install-contract.py` scans plugins that ship a runtime entrypoint —
`scripts/install.*` or, failing that, `scripts/init.*`. Plugin-contributed-extension
plugins (no install/init scripts) are not included at all. For a
payload-runtime-with-installer plugin it detects the absent `pyproject.toml` and
skips only the `uv pip install` check; the manifest and resolver checks are
still enforced.

## Within-plugin consolidation

A plugin's own `scripts/*` and `src/<pkg>/installer.py` ship together, so they
may share freely. Secondary entry points (e.g. `init.ps1`/`init.sh`) should
delegate to the canonical `install.*` rather than duplicate the deploy logic.

## Shared installer-engine helpers (`libs/installer-engine/`)

### Project-owned managed Python

**Required target; not a claim that existing launchers have migrated.** The
[installer vision](../visions/installer/README.md#uv-managed-python) and
[binding invariant](patterns/README.md#design-invariants-binding-contracts)
replace the ambient-Python prerequisite with per-project `uv` management.
The [implementation and qualification plan](../efforts/active/source-managed-runtime-installs/managed-python.md)
retains the existing setup, engine, bootstrap and application owners.

The [finite-controller target](../visions/installer/README.md#finite-installation-controller)
separates three stages. The native shell seed establishes tooling and stages
sources; the prepared managed interpreter runs finite installation management;
installed applications then use their own runtime/service owners. On Windows,
PowerShell reaches the existing uv prerequisite owner (a supported package
manager or Astral's official standalone installer), performs core Git
checkout/copies and invokes the real per-app setup entrypoints.
Do not require a Python-backed SDK to acquire that first Python, or require
an installed/running Manager/application daemon to run the controller.
The normal Manager entry establishes Manager first and then composes the
selected repository's declared apps/plugins. Independent per-app setup remains
available. A separately packaged helper is optional and reuses the same engine,
not another installation algorithm or mandatory service.

This staging preserves native foreground-command ownership, failure,
cancellation/deadline and cleanup obligations. The seed is not a substitute
implementation of later Python/helper pipe, process/Job or installation
protocols; after the execution base exists, their existing owners retain them.
Source/feed/seasoning, repository hosting policy-before-acquisition and OS
execution policy remain in force. Application service activation is a separate
accepted handoff, not an installation-controller startup prerequisite.
This is the required layering, not a qualification of current cold-entry paths.

- An installable Python project declares compatibility in `pyproject.toml`
  (`requires-python`). Its release/setup inputs select a compatible version;
  locks and native wheel targets must agree with the selected interpreter.
  A shared library uses its consuming project's environment, not another
  independently installed interpreter.
- Explicit setup first resolves `uv` from PATH, establishing it through the
  existing prerequisite owner when absent, without executing Python.
  It asks `uv` for managed Python
  matching the addressed project's requirement, reusing an existing compatible
  managed installation or acquiring one through the supported setup path.
  A bare `uv venv`/`uv run` default that can choose system Python is insufficient:
  managed-only selection and the project requirement must be explicit.
  The prerequisite owner must make `uv` available in fresh terminal, hook and
  service/task PATH environments after setup exits; a temporary PATH change
  around a privately vendored executable is not durable command exposure.
- Bootstrap standard-library helpers have declared setup inputs too. Establish
  that managed foundation before the first Python-dependent evaluator,
  installation-context, process or dependency helper. Neither an installed
  application nor the Manager is a prerequisite for obtaining it.
- Retain the selected interpreter/version in construction inputs and normal
  runtime records; create the package's isolated environment and use the
  existing uniform runtime resolver to choose the completed application
  generation afterward. Slot-local `install` and external `uninstall` entries
  invoke PATH `uv` with that generation's declared project/environment inputs
  and `--managed-python` (`install` also precompiles `.venv` bytecode with
  `--compile-bytecode` into the slot-scoped external
  `<app_root>/cache/python/<slot>` prefix, skipping `--compile-bytecode` only
  on Windows slot paths of 220+ characters where `uv`'s worker `cwd` would
  exceed `MAX_PATH`). Ordinary staged app launchers verify `uv.lock`,
  `.venv/pyvenv.cfg`, and the staged slot `.venv` interpreter, then execute
  that slot `.venv` interpreter directly with `-I -X utf8` and the same
  slot-scoped `-X pycache_prefix=...` (falling back to `-B` outside a
  `versions/` parent, and falling back to `uv run --no-sync` in PowerShell
  only for Windows executable paths of 250+ characters where `.NET
  Process.Start` enforces `MAX_PATH`). On the direct-interpreter path, slot
  launchers never prepend the slot's versioned `.venv/Scripts` or `.venv/bin`
  directory onto `PATH`, so inherited child processes resolve bare CLI commands
  through the stable global shims even after `current-version` advances (on the
  rare Windows PowerShell `uv run --no-sync` fallback for interpreter paths of
  250+ characters, `uv run` itself may still prepend `.venv/Scripts` onto
  `PATH`). Never assume a system Python path,
  reverse-engineer `uv`'s storage layout or select Python from PATH, a
  launcher registry or a sibling runtime. A discovered path recorded as
  evidence is not a hardcoded deployment location. Different projects can use
  different versions; compatible managed base installations may be shared
  without sharing mutable package environments.
- Read-only status/discovery and ordinary launch use already-prepared
  environments only. Missing environments produce an actionable setup result,
  not a download, implicit repair or fallback to ambient Python. Explicit
  installation owns permitted acquisition, offline reuse and clear network,
  unavailable-version, unsupported-platform or OS-policy failure outcomes.
- Preserve existing artifact/dependency admission, seasoning and OS execution
  policy. Managed Python is not permission to disable code integrity, compile
  native helpers or add per-launch interpreter-attestation gates. Ordinary
  updates must not remove a managed base interpreter still used by a retained
  environment or live process.
  SAC-enforcing Windows migration requires a successful supported managed
  interpreter path under that policy, not only an actionable refusal.

<a id="path-python-evaluator-bootstrap"></a>

### Explicit Python handoff and compatibility evaluator bootstrap

The ordinary Manager bootstrap carries its uv-managed Python selection into
finite installer children as `COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON`. This is an
absolute executable path, not a version request, acquisition permission or
persistent installation selector. PowerShell restores its caller's previous
value on success or failure; POSIX exports it only within the bootstrap process
tree. Queued installations clear stale inherited hints through the existing
runner's context-key handling. Each finite Manager request scope then uses the
explicitly launched application's base interpreter, not the draining worker's
hint, and restores the previous environment afterward. The strict legacy
request-context record is unchanged, so older prepared Manager sources still
accept it. Self-install uses the same finite interpreter scope.
The standalone Windows install-only participant also establishes its own finite
base-interpreter scope. Its queue and the bootstrap-update queue clear the
worker's hint without requiring newer private APIs from a prepared Manager.
Manager's in-process `setup`/`register` CLI also qualifies its own prepared base
interpreter against the Python 3.11 helper floor rather than scanning PATH for
another Python. Its core install child receives that executable through
Windows `-BootstrapPython` and the finite bootstrap environment. The POSIX
Worktrees receiver consumes the explicit environment input at initial
admission and subsequent bootstrap-helper selection; an invalid, unsupported or
excluded selection never falls back to a current runtime or PATH interpreter.
POSIX qualification checks the resolved executable and interpreter prefixes,
including an executable directly at the excluded root, within the existing
version probe rather than relying only on the candidate's parent directory.
Legacy POSIX callers without an explicit input retain their existing discovery.
Windows also honors the explicit evaluator in versioned helpers and deployment,
before discovery of a signed base. Its qualification preserves target/runtime
exclusions and fails without another discovery attempt. Signed-base discovery
for legacy construction remains separate.
This evaluator handoff does not waive application/project, lock or ABI
compatibility admission, bypass source/feed policy or require a
Manager/application daemon.
The finite core child explicitly forwards the caller's stdout/stderr alongside
Windows no-window flags; it does not depend on implicit console handles for
installer progress or failure diagnostics.
These helpers are stdlib-only. Using the base interpreter keeps an inherited
helper hint independent of a retired Manager package environment; managed-base
retention remains with the toolchain owner.
Manager cold/passive resident launches remove the finite hint through their
existing environment scrubber instead of retaining the updater's selection.
The installation-context caller-owned adapter, PowerShell daemon-instance
transport and the evaluator selector below consume it without rediscovering
PATH Python. The process transport applies the hint only at its existing lazy
helper startup: a live helper retains its original interpreter and custody,
and a conflicting nonempty hint refuses before another request without
breaking that owner.
The installation-context and evaluator adapters' optional `-Python`
argument overrides the inherited value. Invalid paths and interpreter execution
failures are terminal, not permission to fall back. The original process,
private-pipe, Job/group, startup/deadline and cleanup protocols are unchanged.

This closes the setup-process handoff portion of
[uv-managed Python](../visions/installer/README.md#uv-managed-python), not the
whole migration. It neither publishes a global Python preference nor changes
installed application interpreters. Independently installed, fresh-terminal
and legacy callers without a supplied selection retain the compatibility path
below until their installation owners carry the same explicit selection.

### Legacy PATH evaluator adoption

The no-selection fallback below is remaining migration work, not the managed
target above. Its PATH requirement must not be copied into new setup plans as
an architectural prerequisite. Historical source and native validation credit
remain valid only for the behavior they actually exercised.

`bootstrap-python.ps1` is a standalone, read-only selector for the existing
explicit interpreter or compatibility `python` application on PATH that
evaluates the owning payload's stdlib SDK.
`sync-installer-engine.py` delivers byte-identical copies only to the declared
Containers and Codespaces adopters. Loading the file or delivering a copy does
not opt a caller into another evaluator or change its installer selection.

Without an explicit selection, `Resolve-EvaluatorBootstrapPython` uses ordinary application-only `Get-Command`
lookup, preserving PATH order without executing candidates, compiling native
code, consulting the registry, verifying signatures or pinning interpreter files.
Aliases and functions do not override the application. The compatibility
`-ExcludedRoots` parameter is accepted but does not filter interpreters.
The earlier compiler-free amendment assigned supported Python provisioning and
durable PATH hygiene to upfront setup; this implementation still has that
Python prerequisite. The
[current amendment](../efforts/active/lean-runtime-dependencies/compiler-free-execution.md#python-prerequisite-boundary)
instead requires setup-owned, project-declared managed Python. It preserves the
removal of per-launch interpreter attestation; it does not qualify this existing
PATH selector as migrated.

The result retains `Status`, `Reason`, `Python` and `Guard` for caller
compatibility. `selected` / `explicit-python` returns the supplied absolute path, while
`selected` / `path-python` returns the resolved compatibility application path
and a null guard; `unavailable` / `python-not-on-path` has neither. Only command
absence becomes `unavailable`; unexpected discovery errors propagate.
There is no interpreter acquisition, state write, persistent admission cache
or mandatory Manager dependency. Missing Python produces a prerequisite
diagnostic directing users to the existing setup flow, not an installer or
compiled evaluator fallback. Actual interpreter/SDK startup failures remain
terminal and visible. SDK execution retains isolated no-site startup in a fresh
process; ordinary plugin package-site initialization is unchanged. OS code
integrity enforcement and package integrity are separate and remain intact.
Process containment, lifetime, endpoint, lock and cleanup guarantees also remain.

Codespaces' and Containers' Windows runtime gates opt in for their initial
`status` and selected-context `validate` reads. They pass the same explicit SDK
expectations and the native evaluator's explicit Copilot home, even when `HOME`
differs from `USERPROFILE`. They retain complete JSON and generation checks.
Missing payload evaluator support fails explicitly. Path inputs requiring native
environment/drive semantics still select the legacy PowerShell SDK **after**
the PATH prerequisite is satisfied; migrating that SDK path and the existing
publication/installer paths remains open compiler-free work. This selector
change does not qualify the whole dispatcher as compiler-free. POSIX dispatch
is unchanged.

`libs/installer-engine/bootstrap-file-guard.ps1` is an **unused, repository-only**
building block for the compiler-free migration. Its stock .NET
Framework/Windows PowerShell and CoreLib 10/PowerShell Core adapters open a
no-follow file or directory handle
with read sharing only, queries the same retained handle's volume/file identity,
and returns the `SafeFileHandle` to the caller for disposal. Directory guards
include directory-list access: attribute-only opens do not enforce sharing
exclusion. Native errors,
unsupported binding shapes, reparse points and object-kind mismatches throw;
none becomes an unavailable-interpreter result. The Core adapter validates the
existing managed `CreateFile` and file-information wrappers, their signatures,
record layout, import and native-library search policy; it passes the exact
`SafeFileHandle` to the identity query rather than substituting a raw handle.
Unsupported assembly/binding shapes and 32-bit hosts refuse explicitly. The file is not
distributed by the installer synchronizer and no runtime gate invokes it.

The Core-only final-path operation calls an existing managed array-pin wrapper
with the same retained handle and a fixed 32,768-character buffer. Native
failure, overflow or invalid termination throws without returning a path;
the temporary handle reference is always released. It returns the native path
as data, not a canonical-path admission verdict. This operation is not
qualified on Windows PowerShell.

These primitives do **not** establish ordinary ancestors,
drive mapping, publisher trust, complete Python/source closure or a safe helper
handoff. Its native tests cover held-file write/rename/delete exclusion,
directory rename/delete exclusion, same-handle final paths and release/error
controls, not interpreter admission.

The likewise **unused, repository-only**
`libs/installer-engine/bootstrap-file-trust.ps1` composes that guard with
existing Windows PowerShell or Core WinTrust bindings. Unsupported assembly,
method and record shapes refuse before loading a library. The Core adapter
constructs the stock by-reference record with existing Marshal APIs, not
typed pointer assignment or emitted interop, and preserves the actual returned
provider-state handle even when invocation throws after verification. It pins its own
System32 library reference, refuses an ambiguous or redirected loaded module,
and supplies the retained file handle with no UI and cache-only URL retrieval.
Publisher extraction uses the actual verified provider/signer state while
that state and the caller's file guard remain alive. Provider state closes
before its inputs and the library reference are released; cleanup failures
throw, and no trust result is returned before cleanup completes. Neither
helper compiles or emits interop code.

The Core loader uses the existing CoreLib managed `LoadLibraryEx` and
`FreeLibrary` wrappers. Their exact signatures, LibraryImport exports,
UTF-16 input, last-error preservation and BOOL return marshalling are checked
before invocation. The load passes the absolute System32 path, a null reserved
argument and the original `0x800` dependency-search flags directly.

The public three-argument `NativeLibrary.Load` alternative was rejected:
an absolute path does not preserve the requested dependency-search flags
on its first attempt.
[CoreCLR](https://github.com/dotnet/runtime/blob/v10.0.0/src/coreclr/vm/nativelibrary.cpp)
uses altered-search-path loading there. A matching module path is not a
substitute for the explicit System32-only loader contract. Neither public
NativeLibrary load nor free replaces the checked stock wrappers in this helper.

Both adapters parse the x64 Windows
[provider signer](https://learn.microsoft.com/en-us/windows/win32/api/wintrust/ns-wintrust-crypt_provider_sgnr)
and [provider certificate](https://learn.microsoft.com/en-us/windows/win32/api/wintrust/ns-wintrust-crypt_provider_cert)
ABI while the verified state remains alive. Windows PowerShell also exposes
managed provider records whose layouts are checked; Core does not expose those
records in its inspected WinTrust scope. Header definitions and a managed
record roundtrip alone do not qualify Core provider calls: the native packet
must exercise actual verified signer/certificate extraction and state cleanup.

The signer primitive reports native verification status and the verified leaf's
publisher; it does not select or execute Python, enforce a publisher policy, or
admit canonical paths, ancestors, drive mappings or the complete interpreter
and helper closure. Native controls distinguish the held file from a different
reported pathname, reject unsigned/modified input and exercise state/error
cleanup. The [bounded test flow](testing/optional-stock-windows-bootstrap-building-blocks.md)
does not qualify complete PowerShell Core prerequisite parity or enable either
helper for callers.
The existing selector and its compiled verifier remain unchanged
until the [compiler-free prerequisite gates](../efforts/active/lean-runtime-dependencies/compiler-free-execution.md#python-prerequisite-boundary)
are satisfied.

### Binstub publication failures

The simple binstub writers reject unavailable supplied resolver sources and
propagate directory, copy, write, permission and rename failures. Bash writers
reject directory destinations, including links to directories, before publishing
any member of the requested resolver/command family; a successful move into a
directory is not publication.
Bash callers must not depend on `errexit` surviving a conditional invocation;
PowerShell publication operations terminate on error even when the caller normally
continues. Each resolver or generated command is staged beside its destination
and published only after its complete write succeeds. Windows replacement uses
`File.Replace` for an existing file and a non-overwriting move for first
publication, not `Move-Item -Force`. Temporary cleanup is attempted on failure;
sharing or permission failures remain errors rather than a successful install.
Success is reported only after all required files are published.
This contract includes independently deployed Python companion and resolver
bundles, not only generated command files.
This is per-file atomicity, not a multi-file transaction or selector rollback;
the lifecycle caller still owns candidate health and activation ordering.

Dispatch and Index's POSIX callers use the shared ordinary-file publication
backup/restore helpers while holding their existing installation publication
lock. Required late-write failures restore prior selectors, manifests and
command files only while each target still belongs to that attempt; completed
candidate generations remain reusable. An unchanged selector or matching file
bytes alone is not ownership evidence. An unexpected selector, foreign target,
unsafe destination or restoration I/O failure is reported, with unrecovered
backups retained. Shell writes stage the exact destination basename in a private
sibling directory, move it to the destination parent and verify the resulting
file identity. A directory-target race must fail rather than move the staged
file inside that directory and report success. Cleanup removes only identified
owned stages and empty private directories; unknown artifacts retain recovery
evidence. This mechanism does not roll back service state or broaden the
caller's supervision authority.

### Source-stamp redirect transactions

Source-qualified installers use the canonical `versioned_runtime.py` command
`--root <installation> publish-redirects --payload-dir <snapshot> --version
<generation> --expected-source-identity <selected-json>`. When a caller also
publishes `payload-origin`, it supplies that value in the same transaction.
Source-only fast stamping may omit `--version` to preserve its existing
no-version-update contract.

The helper stages every requested UTF-8/LF marker and recovery copy before
replacing a live file. Its kernel publication lease has a different key from
selector/outer installer locks. It revalidates the complete selected source
receipt inside that lease, before each replacement and before commit, rather
than trusting only the generation string. Replacement failures restore the
previous requested marker set, including prior absence. Observed concurrent
changes, unsafe temporary/recovery files or restoration failures are explicit
errors with recovery files retained; they never authorize overwriting a peer.
Temporary cleanup failures are reported separately from an already-committed
publication. Default stdout is empty; `--json` names the exact published markers.

Outer installer recovery can request `--ownership-receipt <file>` from redirect
publication, activation and Index session-stamp publication. The canonical
`versioned_runtime_publication.py` companion records a versioned, root- and
target-bound JSONL receipt using the actual created stage descriptor before
rename. It persists and fsyncs physical identity, mode, size, modification time
and content hash before mutation, including recovery-stage writes. Reading the
destination after a producer returns never confers ownership: a peer's new file
with identical bytes remains foreign.

The receipt header is published with an atomic no-replace rename that preserves
the staged file's identity and single link. On Linux, the publisher uses libc's
`renameat2` when available. If libc lacks that symbol, the publisher uses the
kernel's `renameat2` syscall only for a known architecture and pointer width.
If neither path can publish the receipt, the publisher fails without replacing
the target.

Native Python validates opaque producer receipts and performs their recovery;
shell `stat` output is not interchangeable with native Python file identity.
Required missing, corrupt or insufficient proof refuses the whole restoration
set and retains recovery evidence. Failed producers can still supply complete
proof of their own partial writes or recovery. Redirect and Index publications
share the redirect lease; selector activation retains its selector lease.
Default calls without a requested receipt participate in the same relevant
serialization. Recovery acquires those publication leases in a consistent order
without reacquiring the caller's installation lock. The optional receipt does
not change ordinary stdout or JSON output.

This is serialized publication with recovery on caught failures, not simultaneous
multi-file visibility, process-crash journaling, or rollback of service state.
Callers retain source admission, their outer lifecycle locks and subsequent
activation duties. Machines' source fast-stamp keep/replace decision shares the
full stamp lock; it cannot decide against an unlocked stale marker view.
Python-free legacy stamps remain unchanged; their native failure-preserving
publication counterpart is tracked in #7250 rather than gaining a new Python
prerequisite.

Source deployment manifests retain the full identity selected and validated
before commitment. Prepare mutable-input metadata and content hashes before
activation, or obtain them from the already-pinned receipt and validated
immutable payload afterward. Re-reading the mutable origin after selectors or
redirects commit must not turn a valid installation into a reported source
validation failure. Runtime-source provenance does not replace the separate
marketplace payload's command-binding ownership.

### Captured native human output

#### Persistent installer diagnostics (initial Worktrees boundary)

Worktrees' native entrypoints initialize their packaged
`installer-diagnostics.ps1` / `.sh` before admission and optional human-output
initialization. This diagnostic exception permits only private per-user state
under `~/.copilot-extensions/installer-diagnostics/<attempt-id>/` before
installation admission. `attempt.json` explicitly records `UNATTRIBUTED`;
neither this record nor inherited correlation identifiers confer installation,
publication or cleanup authority. An installation association must follow the
existing installation owner's validation; discovery alone is not attribution.

The representative engine updater reserves a fresh private attempt before
spawn and returns its exact reference through `InstallerRun.diagnostics` and
the existing update event stream. `launch-request.json` is caller evidence,
not an installer-entered record. Actual correlated writer records and private
logs establish `installer_entry: observed`; absent or unverifiable evidence
retains explicit `missing_diagnostics` and `missing`/`unknown` status.
`launch-result.json` records the caller's native exit and returned, spawn-failed,
timeout or interrupted outcome without completing inherited writers. Parser,
signature or policy refusal before native entry therefore never masquerades as
successful installer logging. Diagnostic presentation uses stderr and does not
replace protocol stdout or native process ownership.

Module and runtime reconciliation also reserve private, per-app caller
attempts. Non-Worktrees installers are not given a producer identity by this
reservation. On the Windows runtime path, the caller collects at most 4 KiB
per stream before presentation, plus the last 4 KiB of stderr. It retains
recognized phase labels and a redacted stderr log from complete lines.
For a failed or interrupted launch that exceeds the stderr prefix, it also
retains a separate redacted stderr tail from complete lines. It treats the
first nonblank tail record as a possible fragment or credential continuation.
The capture retains the leading fragment for this decision; the caller omits
it once. At the boundary and throughout the tail, the caller omits split
credential headers and their possible values, including chains of headers
separated by blank records. Records containing only Unicode whitespace or
replacement characters do not end a credential chain.
It drops the oldest complete records if redaction exceeds the 4 KiB limit.
For a failed or interrupted launch, the caller also scans cleaned redacted
stderr lines (including the cleaned `stderr_tail` after dropping the uncertain
boundary record) for recognized `Source wheel phase:` (`phases.stderr_tail`,
retaining explicit `state=failed` over later non-failure markers) and
`Installer phase:` (`phases.installer` / `phases.installer_tail`) markers
without overwriting prefix or explicit failure phases, and attaches an optional
bounded `diagnostic` excerpt inside `caller_output` using a strict structural
exception/installer-failure prefix, safe-character, and non-credential allowlist
(preferring cleaned `stderr_tail` and falling back to `stderr` prefix only if
the tail yields no allowlisted line; skipping credential-header continuations
across blank lines and header chains and omitting paths, URLs, assignments,
quotes, cookies, credential substrings, control/escape characters, traceback
boilerplate, and omission placeholders while keeping full redacted stderr in
the private `caller-stderr*.log` files; sized to keep both `launch-result.json`
and update telemetry event details within their serialized bounds; omitted if
no allowlisted line survives or on success).
The caller does not archive opaque stdout.
This evidence is not an
installer-owned log or proof that the installer entered. The terminal record
keeps relay exit, native installer exit observed before cleanup, and a matched
deployment receipt separate. If the relay exits without a receipt and the
installer has not exited, the native installer result and publication remain
unverified. A relay failure never authorizes a fallback install.
Caller announcements and missing-diagnostics warnings are bounded best-effort
notifications, not synchronous writes on the installer path. At most one raw
descriptor writer is outstanding per caller module, with a 50 ms presentation
wait and no queued replay or buffered-stdio lock. A stalled reader may lose the
notice but cannot withhold launch or interpreter exit; the exact private
reference and missing/unknown state remain in the result and event stream.
The canonical Python producer applies the same bounded presentation rule to
entry announcements, fixed phase labels and missing-diagnostics warnings.
Phase archival writes occur before optional presentation, so a notice lost to
backpressure does not erase private producer progress.

The retained Worktrees publication receiver can record `installation.json`
only inside its existing governance and candidate/rollback retention custody,
after verifying the published manifest, explicit selection, installed package/
generation, completion-marker fingerprint and private diagnostic writer/log
path. Original attempt metadata remains `UNATTRIBUTED`; exact references can
then carry `VALIDATED_INSTALLATION_RECORDED` and minimal historical publication
metadata. This is neither current serving proof nor a deployment receipt,
authorization or new cleanup authority. An association refusal warns and reports
missing diagnostics without failing installation or changing rollback.

Each native or retained writer has a separate correlated start record.
PowerShell bootstrap uses filesystem-only path composition and explicitly
qualified native JSON cmdlets, avoiding provider and broad command discovery
on the cold child's pre-output path without prewarming its modules.
The packaged `installer-diagnostics-native.cs` contains the shared native
presentation classes. If the optional PowerShell diagnostic helper is missing
or malformed, the entry still forwards healthy stdout/stderr through that same
writer, retaining the requested encoding. Redirected fallback messages have a
50-ms presentation bound; pipe modes are restored after each native operation.
Actual backpressure, write failure or unavailable native support sets
`COPILOT_EXTENSIONS_DIAGNOSTICS_PRESENTATION_MISSING`; redirection alone does
not. Missing presentation support never replaces the native result or adds a
reader thread, output worker, Python prerequisite or lifecycle owner.
Sanitized text archives omit known credential patterns and sensitive context/
witness records; they never intentionally dump the environment or invocation.
Private `.raw` files are transport, not sanitized archives or export artifacts.
Their `.pending` marker is retained because direct-child exit does not prove
every inherited writer has settled. Recovery must not delete them or claim
complete archival processing without the existing owner's settlement evidence.

The Worktrees Python entry enters its in-process diagnostic boundary before
implementation imports and argument parsing. Without inherited correlation it
creates its own `UNATTRIBUTED` attempt; an inherited attempt must match the
existing plugin/schema/ID and private filesystem contract. POSIX directories
require current-user ownership and mode 0700; Windows directories require a
protected TokenUser-only full-control DACL. Files require ordinary, single-link
identity and user-only access, including read access. Existing public, foreign
or linked state is refused rather than repaired or treated as available logging.
Native Windows metadata, logs, raw captures and handoffs also set TokenUser
ownership explicitly at file creation; private inherited access alone does not
establish that ownership. Existing files are validated, not re-owned.
The CLI entry explicitly announces its exact diagnostic directory on stderr.
Generic in-process writers do not announce by default, preserving their original
stream bytes. The optional construction progress callback reports fixed labels
before fingerprinting, authority/lease waits, retained-input preparation,
construction, preparation and health verification; it does not log inputs,
change a deadline or alter construction/cutover ownership.

Worktrees also opts its retained Windows construction children into durable
capture through the existing guardian. The helper comes from the admitted
frozen plugin's packaged diagnostic closure, never ambient module discovery.
The existing `SyncProcessOutput` pipe readers preserve both original child
streams and write borrowed private regular-file descriptors before queueing
each chunk. There is no second pipe reader or deferred-until-cleanup archive.
Non-regular archive sinks are refused without changing the native result.
Ordinary non-streaming completion retains its root-and-pipe-EOF wait; streaming
execution retains its existing direct-child completion and owned output
settlement. This is not a new whole-Job natural-exit requirement.
The original strict Job owner terminates and verifies every owned writer before
the final bounded drain and sanitized snapshot, including after caller death.
The guardian's JSON completion protocol is not an archived child stream.
Capture setup/write failure continues draining, preserves the native result and
reports missing diagnostics; private raw/pending files remain conservative
incomplete evidence rather than gaining automatic retirement permission.
Optional helper-import failures, including syntax and import-time exceptions,
are guarded separately in the guardian and parent warning-propagation path.
Native execution, completion validation and settlement stay outside those
guards. The helper-unavailable fallback warning is also bounded and once-only.
Other engine consumers remain opted out.

Python text/binary tees preserve original stream descriptors, encoding,
`isatty`, flush and protocol output. They sanitize bounded logical records
before archival writes and never hand the archive descriptor to subprocesses.
Direct descriptor writes remain with the original stdio owner. Root failures
record their class and native child exit where available; subprocess exceptions
do not stringify their command/arguments. Available captured error output is
sanitized separately. Logging failures warn and report missing diagnostics
without replacing the original exception or result. Interpreter termination
outside this boundary remains incomplete evidence, not successful installation.
The same packaged private-filesystem/redaction closure accompanies source,
staged and retained/frozen Python entrypaths; no additional Python is introduced
into the native pre-bootstrap flow.
If the optional Python helper itself is missing or fails to import, entry and
implementation reuse one warning-only fallback: capture uses inherited streams,
diagnostic callbacks do nothing, and missing diagnostics remains explicit.
The fallback warning has the same bounded raw-write presentation rule.
Implementation imports, parser results, construction ownership and native
failures remain outside the optional-helper exception boundary.

An explicit text/binary flush also persists bounded incomplete logical and
decoder state to a private, non-inheritable `<writer>.producer.pending`
checkpoint journal. It retains credential/oversize context separately from
sanitized archives and fsyncs the checkpoint before returning. A conservative
partial preview omits the final incomplete token, partial credential shapes and
incomplete URL authorities; exact unfinished state stays private. Recovery
reads only a bounded, fixed-byte tail and writes a separate sanitized recovery
log. A torn append can expose an earlier complete checkpoint with explicit
truncation status; an unknown complete record refuses recovery. Neither active
writer recovery nor normal completion permits raw deletion or implies tree
quiescence.

Contextual PowerShell staging retains its existing windowless launch and drains
currently available bytes from both channels fairly into separate files. Its
final drain snapshots available bytes instead of awaiting descendant EOF.
The same drain forwards child progress to its original stdout/stderr channels
through incremental decoders and the admitted producer writers. Presentation
does not depend on successful raw capture or sanitized archive publication;
storage warnings are deferred until a final stream boundary rather than
inserted into a split character. Native capture setup remains independent of
whether diagnostic storage initialized successfully.
Diagnostic forwarding to parent pipes uses checked, scoped nonblocking native writes,
restoring the original mode shared by aliases before returning to installer
execution. Each channel has a 256KiB queue and a bounded 16-by-1KiB native write
batch. Bytes already present in the capture buffer are enqueued directly when
next in order and within capacity; earlier backlog is replayed in bounded 8KiB
ranges from the existing private raw file, without a second spool or whole-file
backlog copy. Replay never reads beyond the recorded range or refreshes the
single final native-byte snapshot. It uses only the original remaining child
budget, and cannot turn an already-exited child's success into a timeout.
Storage failure retains the original direct-presentation path where possible;
a lost range is reported rather than overtaken by later output.
Indefinitely blocked or slow parents can still lose optional live presentation.
For retained Windows installers, console forwarding is best-effort even when
archival is disabled. A failed relay is detached and reaped, and incomplete
forwarding adds a fixed warning to the returned stderr. This warning does not
replace the producer's exit, readiness, or publication receipt.
The guardian signals captured child activity separately from forwarding, so
relay loss does not expire the caller's quiet window while the child is still
producing output. The absolute execution deadline still applies.
`presentation-loss.json` and
`COPILOT_EXTENSIONS_DIAGNOSTICS_PRESENTATION_MISSING=1` distinguish that loss
from capture failure and preserve the primary native result. These records do
not confer cleanup or installation authority.
Changing the declared human-output writers rebinds diagnostic presentation
before subsequent output. A new captured child also receives fresh presentation
state after the previous state settles within its remaining budget; a transient
cutoff cannot permanently suppress a later child's healthy channel. Prior loss
snapshots remain in the private `presentation-loss.history.jsonl`, rather than
being erased by that reset. Canonical shared staging/error-rendering blocks
retain their existing behavior; this is not a replacement for every installer
output owner.
Retained Python-publication children receive explicit separate regular-file
destinations. Sanitization reads a fixed written-byte snapshot, never descendant
EOF. After the publication owner settles, that handoff opts into replay through
the existing finite runtime byte relays. Each channel presents at most 256KiB
in a 500-ms delivery window, separate from relay creation and its existing
bounded retirement. Slow/unread sinks, unavailable relay support and safely
refused startup create a writer-specific `presentation-loss.json` record;
the complete private raw snapshot and native result remain. Ambiguous creation
or unverified relay retirement still propagates exact custody, not a fabricated
cleanup success. Storage-only capture remains stdlib-only and does not opt in.
Python archival records over
64 KiB are replaced with an explicit omission marker rather than retaining
unbounded partial credential-bearing text in memory. Diagnostic I/O failure
sets `COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING=1`, warns on stderr when possible,
and preserves the primary native result. It is not a reason to block installation.
Native host parse/signature/policy failures before entry execution still
require caller-owned launch diagnostics.

Bash accepts whitespace in caller-reserved JSON correlation without requiring
bootstrap Python. One early EXIT handler composes available lease release and
native diagnostic completion, retaining the original exit code and explicitly
warning about a secondary cleanup failure.

Header redaction consumes folded credential values before replacing their
`Authorization:` or `http.extraheader=` prefixes. Erasing a scheme on one line
must not expose its credential on the next; native helpers and the Python
archive adapter cover LF/CRLF and header/scheme continuations.

Only completed attempts older than 30 days may be pruned. Active/incomplete
writers, unsettled transport, foreign records, links and reparse points remain
protected. Completed records are flushed by their writers; this is not a
hardware power-loss durability guarantee. Worktrees updater events retain the
exact representative launch reference even on failure, explicitly without
asserting current installation authority. Caller-reserved attempts remain
incomplete until the existing native owner can bind positive tree-quiescence
evidence to complete writer/raw reconciliation; this initial boundary does not
invent that handoff or prune those attempts from root exit alone.

These helpers are canonical in `libs/installer-engine/`; the initial adoption
list in `tools/installer_engine_ref.py` is deliberately limited to Worktrees.
`tools/sync-installer-engine.py` synchronizes helpers and the existing canonical
redactor projection. This initial boundary
does not assert complete coverage of legacy staging, every diagnostic producer,
every standalone installer, or all interrupted-capture recovery paths.

Declaring PowerShell installers source their packaged
`installer-human-output.ps1` after strict error setup and before installer
output. Only an explicitly requested, redirected child initializes UTF-8;
ordinary standalone invocation does not load the helper and retains its
existing output encoding. Requested missing helpers fail closed. The initializer
changes only the producer's stdout/stderr text writers, preserving native
command decoding and pipeline stdin encoding.
`tools/sync-installer-engine.py` vendors this helper. On `dev`, the exact strict
prologue that sources it is the declaration: no digest-bound file is tracked, so
editing an installer never requires regenerating one. Materialization writes
`<entrypoint-stem>.human-output.json`, binding the declaration to both shipped
files (for example, `install.human-output.json` or Containers' and MCP's
`init.human-output.json`). Standalone adopters declare their actual entrypoint;
using the output initializer does not adopt the shared installer engine.
Release materialization validates every sourcing entrypoint and any present
declaration before any owner rewrites the tree, including when the
source and destination are the same promotion scratch tree. It refreshes the
entrypoint digests after all owning materializers finish (including the engine's
own installer, which has no engine reference) and refuses conflicting helper
assets. The helper is packaged with the installer, under the same
native execution-policy and payload-ownership requirements.

Containers' PowerShell Docker-version preflight uses its existing asynchronous
dual-stream native helper. It retains native decoding and `--version` arguments,
then writes diagnostics through the producer's stderr text writer instead of
letting raw child bytes bypass the declared encoding. A failed Docker probe
reports its exit code as a non-fatal warning, not a successful version check;
Docker remains optional for installing the CLI. The POSIX preflight likewise
preserves stderr and reports nonzero status without aborting installation.

MCP's PowerShell construction-shell and GC count subprocesses likewise use its
existing dual-stream helper, forwarding diagnostics through the producer's
text writer. The preceding GC command's explicit stderr suppression remains
unchanged. Scalar count output retains its single-line shape. Construction
ownership, failure decisions and the MCP stdio protocol are not changed.

Budget Guidance's PowerShell construction-shell call uses the same existing
dual-stream helper and producer-writer boundary, retaining diagnostics even
when the native command succeeds. Its actual self-staged installer preserves
requested UTF-8 output and literal forwarded arguments; the staging/watchdog
authority and runtime CLI JSON are unchanged. POSIX has no corresponding
PowerShell text-writer boundary.

Machines' actual PowerShell producer also admits requested UTF-8 output. Its
construction-shell diagnostics use the existing native helper, while its
finite Python lifecycle producer initializes only its own requested text
writers, preserving JSON and the original encoding-error policies. The
shared legacy decision child used by Machines and Index suppresses automatic
PowerShell module-preparation progress, not diagnostics or refusal status.
Staging, receipt validation and lifecycle authority are unchanged.

This declaration admits the existing Python updater's human-stream adapter;
it does not replace signature/provenance checks or change `-File` arguments,
script identity, exit handling, runtime construction or activation. Missing,
unknown or stale declarations retain inherited native streams with a bounded
presentation-gap notice. Such a producer is not reported as successfully
captured or universally time-framed.

The human-output adapter retains the updater's installer process-tree owner,
inactivity protection and deployed-version receipt judgment. Streaming output does not turn
a zero exit with a missing target receipt, an expired deadline or a failed
cutover into a successful operation.
`tools/check-install-contract.py` exercises the legacy Worktrees registered/module
execution seam, human-output adapter, owned runner and receipt judge with a fake child boundary.
It checks matching, missing and stale receipts plus busy and deadline outcomes;
it does not replace native process-tree or other installer validation.
The same guard checks that the legacy monitor result adapter forwards prior
liveness and reports a failed, busy or refused transition as incomplete.
Its fake transition does not validate the native wrappers or a live cutover.

Bridge, Dispatch, Vault, Pull Requests, SSH, Budget Guidance, Worktrees and
Codespaces emit ordinary
progress-helper lines for install/update action identity instead of decorative
blank/banner blocks. Existing start/completion locations and useful action
names remain; Dispatch's superseded-install line retains its qualification as
skipped progress. Captured parents normalize these helpers to running, done or
skipped diagnostics with elapsed time. Only the parent's actual completion
records an operation duration and result. This is emitter-side cleanup, not
generic banner recognition or suppression of arbitrary empty child lines.
Stamp actions likewise use the existing progress helpers, retaining whether
runtime construction is deferred to first use or to explicit setup. Containers,
MCP and Machines initialize with ordinary progress, without a second decorative
completion banner before cleanup; the admitting parent records the final exit
only after cleanup. Bridge's provisioning action follows the same convention.
Status/uninstall presentation and programmatic CLI/protocol streams are
unchanged.
Worktrees and Codespaces retain explicit dev claims, distinct repair
generations and first-use deferral in their construction progress. Codespaces'
runtime-only provisioning identifies itself as provision rather than install.
These lines describe the selected action, not completed construction or health.

### External dependency seasoning

External build, runtime, development and selected optional dependencies must
have been released for at least **604800 seconds (seven days)** before their
literal floors/pins are declared or their registry artifacts are installed.
Attributable repository-owned source dependencies are exempt; their external
dependency closure is not. Unknown or future upload timestamps never prove age.
The declaration audit also attributes an ordinary versioned first-party
dependency when the exact plugin test consumer explicitly installs that
inventoried project's literal source path. Removing or redirecting that
consumer binding revokes attribution; a package name alone is never exempt.
Being a local path is not attribution: local wheels, archives and unattributed
projects are refused, except Manager's temporary exact-checksum
[dbus-next 0.2.3 wheel](../worktree-manager/vendor/README.md).
Source-directory admission verifies project identity,
resolved containment and the recursive local dependency graph, including
symlink escapes and hidden requirement-file references.

The CLI authenticates its own canonical repository or materialized payload
anchor. In a materialized repository, transitive sibling references retain the
roster-owned plugin's embedded `libs` namespace; only explicitly named,
identity-matching projects enter the admitted graph, not unrelated directories
or another payload's libraries. Other callers provide separately attested
absolute roots with repeated
`--trusted-source-root` options before `--`; the Python API's
`trusted_source_roots` defaults to empty and does not infer trust from the
requested path or working directory. Python 3.10 can use the proper TOML parser
bundled in its standard `ensurepip` wheel without installing bootstrap packages;
an interpreter without an available parser fails before dependency writes.

Trusted registry-only tooling can select `--registry-only` before `--`.
This skips product-root discovery and passes no trusted local project roots
to the same canonical installer policy. It is mutually exclusive with
`--trusted-source-root`; ordinary CLI source admission is unchanged. Local
projects, editable sources and configured local-source mappings remain refused.
The selected registry, resolver cutoff, dependency resolution, caller-required
hashes and retained-input checks still apply. In particular, metadata-validator
bootstrap must not derive unrelated product graphs merely to install its
hash-pinned registry toolchain.

`tools/check-dependency-age.py` audits canonical declarations against public
release metadata; configured-feed availability remains an installation check.
Dependabot's seven-day cooldown is complementary, not a substitute for that
guard or the resolver cutoff.

The declaration audit has one reviewed required-transitive prerelease exception:
`opentelemetry-semantic-conventions==0.66b1` in
`tools/typecheck-otlp-requirements.txt`, only while that same lock pins its
requiring stable SDK to `opentelemetry-sdk==1.45.1`. Other files, versions,
ranges and conditional parent pins remain subject to the stable-only rule.
Every artifact of the reviewed pin must still be non-yanked and at least seven
days old, with known timestamps. Checker preparation retains its mandatory
SHA256 hash lock and canonical installer cutoff; this declaration exception
does not relax installation integrity or enable an optional runtime dependency.

`installer_dependency_policy.py` is the canonical stdlib-only installer policy,
with private settings-projection and configuration-retention primitives in
`installer_dependency_config.py`; both ship beside each versioned runtime helper
and the shared engine. The native
UV configuration probe is bounded, captured without printing credential-bearing
settings, and fail-closed on an unsupported projection. Installation uses the
stronger of seven days or the configured global cutoff, preserves stricter
package cutoffs, and refuses disabled/weaker package overrides. Index-specific
cutoffs are unsupported because UV can assign a synthetic age to artifacts
without upload timestamps; flat indexes are unsupported because they bypass
timestamp filtering. UV's exclusive millisecond-resolution cutoff may
conservatively reject an artifact exactly on the seven-day boundary. The
installer does not add an epsilon that could admit younger bytes.
Supported UV cutoff projections include legacy absolute/relative values and
structured timestamps with an optional relative span. The structured form
uses the earlier captured timestamp or relative boundary for the enforced
global cutoff. Each effective package cutoff must be at least as strict as that
global boundary. Every admitted package override, including environment and
configuration-file values, is frozen to an absolute CLI cutoff before execution;
span metadata never excuses a younger executed override. Retained
comparison accounts for that intentional span-to-absolute conversion, preserving
the admitted timestamp and every other resolver setting even as probe and
execution clocks advance.
On Windows, an installer-selected absolute native UV `.exe` path is resolved without
traversing links before configuration probing and retained execution. Both
use the same physical target of that selected command; another UV on PATH is
not substituted, and no PATH, mitigation, index or seasoning setting is
changed. This handles an otherwise usable WinGet UV binary whose link is
rejected by inherited RedirectionGuard. Missing targets refuse explicitly.
Python-owned construction applies this same selection before its own strict
path resolution, so a traversing caller cannot fail before SDK admission.
For a named native Windows command (`uv` or `uv.exe`), the SDK uses the
read-only `SearchPathW` API with the process's existing system search policy,
then resolves that exact logical result without traversing its links.
Manager's default availability check uses the same selection before `is_file`;
`shutil.which` can otherwise hide a guarded but usable WinGet entry.
No PATH or search-mode setting is changed, and lookup failure never substitutes
another UV. Non-Windows, explicit relative paths and non-native wrappers retain
their existing behavior.
The existing two-file SDK closure includes a generated projection of
`agent_procutil._interpreter.physical_executable` in the configuration helper.
Regenerate it with `tools/sync-installer-engine.py`, then fan runtime helpers
out with `tools/sync-versioned-runtime.py`; the SDK sync check rejects drift
from the canonical primitive rather than maintaining a separate resolver.
`--reinstall` forces actual resolution rather than
trusting a previously installed, potentially newer package. Skipping dependency
or isolated-build resolution is not an age-enforcement fallback.

`run_uv_install` owns admission and execution as one lifetime. UV consumes
private retained source metadata, recursive requirements and configuration,
with an explicitly captured environment, rather than reopening the caller's
mutable inputs after preflight. The retained resolver must match the native
configured resolver, including index order/authentication, TLS, workspace
constraints and stricter package cutoffs; an unsupported merge or mismatch
refuses installation. `prepare_uv_install` is only a preflight API, not an
installation boundary.

`run_uv_compile` and `retain_uv_compile` expose the same retained transaction
for bounded `uv pip compile` exports. They admit `PipCompileSettings` directly,
not a renamed install projection. Positional requirements files (including
recursive includes) and attributable `pyproject.toml` metadata are copied and
revalidated with the effective resolver. Exports force `requirements.txt`,
hashes, a fresh resolution (`--upgrade`, ignoring existing output pins), and no
header or source annotations. An explicit output path remains relative to the
original effective working directory, never the temporary snapshot. Without
an explicit output, UV writes to the caller's captured standard output;
ambient file redirection, package omissions, index-URL emission, directory
dependencies (editable or not), local artifact mappings and unsupported compile
options refuse. Metadata-only project inputs remain supported; every positional
input is canonicalized into the retained graph, including absolute path aliases.
Recursive requirement/constraint include targets are likewise rewritten by
canonical identity rather than lexical text substitution.
Already-retained include targets do not pass through lexical remapping again.
`prepare_uv_compile` is only
preflight. This is candidate lock construction, not target-profile approval,
wheel acquisition, feed qualification or runtime activation.

`retain_uv_source_compile` is a separate, explicit candidate-export mode. It
retains the attributable first-party project graph using the same transaction.
It derives `--no-emit-package` only from unconditional local mappings required
by each owning project's unmarked base dependencies, never from the inspected
project set alone. Root metadata does not suppress its own registry identity.
UV still resolves local dependencies' transitive requirements. Effective
omissions must match exactly, source mappings cannot be disabled, and ambiguous
identities, direct local directory requirements (including inactive markers or
unselected extras), conditional/alternative local mappings, mappings used only
by optional or conditional branches, context-only project mappings, local
artifacts and remote sources refuse. Source mode refuses explicit `--project`/
`UV_PROJECT` contexts; discovered configuration cannot add projects outside the
compiled input graph.
Editables remain private metadata inputs, never references back
to live code. Ordinary compile exports keep their directory-dependency refusal.
The caller independently verifies the selected source, retains the transaction
through output consumption, and binds its own lock/trigger before assembly.
An export alone proves neither source approval nor governed acquisition.

The repository-only `tools/runtime_source_lock.py` adapter binds this candidate
export to the existing installation-owned source-mode request and independently
selected `SourceIdentity`. It uses the existing receipt/assembly validator,
compares the complete selected identity before and after retained resolution,
checks the actual selected interpreter's marker environment and freezes target,
capability, extras, fallback trigger, exact pins/hashes and requirements digest.
Native candidate mode refuses universal or overridden platform resolution,
including `UV_PYTHON_PLATFORM`, rather than letting a lock for another marker
environment pass as the selected interpreter's lock. Before compilation, the
retained copy must cover the existing installer's complete source inventory and
match the independently verified original digests; checking the original again
after resolution is not sufficient to detect a transient edit during copying.
The caller holds the retained payload through candidate consumption. Deadline,
resolution, integrity and output-limit failures return no candidate and release
invocation-owned inputs. The deadline begins before retention entry and bounds
UV settings probes and per-chunk source copying, not only the compiler child.
Ordinary callers retain their existing default preparation behavior.
No artifact manifest or successful publication is
needed. This is not an origin authenticator, feed acquisition boundary,
complete inspected-wheel profile, reusable admission receipt or installer
entrypoint. Existing source selection and subsequent governed acquisition own
those decisions; the private candidate's installation policy is not a public
release record.

The internal native wheel-lock parser keeps its single-file, SHA-256-only
default. A composition owner may explicitly request file matching by the
already-recorded target tag order: every filename must match its package and
version, SHA-256 remains mandatory, known auxiliary hashes must be well formed,
and package markers must apply to the selected environment. The unique
best-ranked compatible file is retained; ties refuse. This is not a second
resolver or permission to acquire from any recorded URL.

`retain_source_wheel_lock` may instead receive an explicit positive
`max_diagnostic_bytes`. This opt-in captures `pylock.toml` and verbose selection
diagnostics from the same held native compile, with caller-supplied finite
stream limits and the shared deadline. Each final exact package/version must
name one compatible selected wheel whose SHA-256 appears exactly once in its
pylock package; missing, ambiguous or unsupported output refuses rather than
ranking alternatives or running another resolver. Retained first-party
metadata must be static. The existing single-file and target-tag paths retain
their defaults.

The fixed stdlib capture worker keeps UV in the existing installer's
Job/process group and settles all descendants before retained input cleanup,
including on stream overflow or timeout. Private control files live only in
the invocation-owned retained root. Normalized source records exclude raw
diagnostics and URLs, and downstream source-profile assembly enforces exact
file records when present. None of these facts authenticates a source, admits
a file or enables a production caller.

Retain complete admitted projects before merging their declared build-resource
directories. A resource may be a package subdirectory of another admitted
project; its presence must not make that parent look fully copied while its
`pyproject.toml` and other build inputs are still missing.

Retained temporary inputs have an explicit lifetime. Garbage collection and
interpreter shutdown do not retire them; their retaining owner must exit the
contexts after owned children settle. An abandoned context leaves its inputs
intact rather than treating finalization as proof that deletion is safe.

Retained-input cleanup preserves an active exception or a nonzero UV child
result, including captured output and the original exit status. A secondary
filesystem cleanup failure is reported independently as `retained-input-cleanup`,
not as dependency-seasoning rejection. Cleanup failure after otherwise successful
execution raises `RetainedInputCleanupError` and makes the CLI fail; it never
turns an incomplete cleanup into success. Context-owned runtime construction
uses the same exception-preserving cleanup path.
Explicit removal does not treat an inaccessible parent as an absent directory.

The deployment CLI and immutable runtime engine select non-editable retention.
Explicit editable operands, including requirement-file entries, are refused.
Admitted local `tool.uv.sources` mappings are preserved but their editable flags
are disabled only in private retained metadata; the original checkout is unchanged.
Deployment retention enforces non-editability through that private metadata
without appending `--no-editable` to the caller's native UV argument list.
Ordinary retained-source API callers keep their explicit
editable-install behavior unless they select non-editable retention.

Absolute, non-editable source-only installations retain the common source/resource
layout without reproducing unrelated caller-directory or staging ancestry.
An unrelated caller uses a separate private working directory; its effective
configuration and target interpreter are still captured before relocation.
Relative operands, requirement files, dependency groups, explicit project
contexts, source-bearing configuration/metadata and editable installations
retain their existing relative layout. This includes relative source traversals
that leave and re-enter a project, rather than rewriting those declarations.
This reduces backend build-path depth without relocating the checkout or
weakening source attribution, seasoning or resolver-equivalence checks.

Agent SSH's deferred-runtime snapshots materialize development source pointers
to the libraries copied inside the snapshot before publication. Both stamp
implementations keep this metadata transformation runtime-free; first use must
not depend on the original checkout or references outside the retained payload.

Editable source retention supports static `setuptools.build_meta` projects
using the repository's `src` layout. Retained metadata selects compatibility
editable mode and references the original live `src` through a same-volume
relative package directory; installed imports survive snapshot cleanup and
observe subsequent source edits. Retained `setup.cfg` preserves existing raw
configuration values while setting `egg_info.egg_base` to the private project
directory, so build metadata cannot be emitted into the live `src` tree.
Malformed or unreadable/unwritable retained configuration refuses installation;
the original configuration is never rewritten. On Windows the private snapshot
is a sibling of a shallowest admitted project or build-resource root on the editable source
volume, outside every copied input. A volume-root input with no outside
temporary location fails explicitly. This avoids long parent-relative paths from an unrelated
temporary directory; setuptools requires relative package directories.
Dynamic metadata, other editable backends or
layouts, competing editable-mode settings and mixed source volumes on Windows
fail explicitly rather than installing references to disposable source trees.
On Windows, editable metadata is staged beside the common source ancestry so
setuptools' relative metadata renames stay short. Retained filesystem copies,
TOML I/O and cleanup use native extended paths where needed; UV arguments and
file URLs retain ordinary canonical spelling. This preserves the configured
resolver and attribution boundary rather than bypassing retention for long
snapshot paths. Parent-relative config selections are normalized lexically
before extended prefixing, preserving explicit `--config-file` and
`UV_CONFIG_FILE` behavior.

The policy does not replace the adopter's configured feed, disable TLS
verification, or retry against a public index. A selected extra's dependency
failure fails construction; retrying the base package in the same partially
populated candidate is not successful installation. Unsupported pip fallback
paths must refuse rather than resolve unseasoned packages.

The repository's locked npm projects, including the rasterizer and workflow
helpers, use
`worktree-manager/scripts/picker-snapshot/install.py`. It queries npm's configured
registry for every locked dependency, including transitive and optional entries,
checks age and binds the admitted artifact to the lock's integrity before
`npm ci`. Strong SRI evidence uses a valid SHA-256, SHA-384 or SHA-512 digest;
matching SHA-1-only metadata and locks are not sufficient. Missing or
SHA-1-only registry integrity additionally requires npm's tarball verification
against the strong lock digest. npm's configured default-registry
host substitution is preserved; private registry identities are never written
into the shared lock. `npm ci --before` alone is not an age gate for locked
versions. Installation disables dependency lifecycle scripts and must import
the explicitly selected health modules successfully. No-argument use installs
and checks the rasterizer; other projects supply `--directory` and repeat
`--health-module` for their selected consumers.
Installation consumes retained manifest and lock bytes in a private, same-volume
snapshot with the project's npm configuration. Only its health-checked
`node_modules` is published; admission, install, health or publication failure
preserves the prior dependency tree. A concurrent manifest, lock or configuration
change refuses publication rather than installing an unaudited closure.
Inputs are rechecked after the candidate tree's rename, before retiring the
previous tree; a mismatch at that linearization point rolls publication back.

### Inert exact-profile preparation

For operator evidence, feed lag, licensing boundaries, and retention or
rollback decisions, see [Operating governed Python artifacts](governed-artifact-operations.md).

`tools/runtime_profile.py` provides a repository-only versioned exact-record
validator and pure selector. It is not shipped in runtime payloads or invoked
by an installer. Its [reviewed contract](../efforts/active/governed-python-artifact-promotion/exact-profile-contract.md)
defines the schema and explicit boundary: canonical whole-record identities,
release/target/mode compatibility, complete asserted wheel metadata graphs
with extras/markers, and externally supplied whole-record approval references.
Record validation/selection does not authenticate approvals, verify a source
release, download wheels, detect hardware, resolve dependencies or activate a
generation. `runtime_profile_wheels.verify_profile_wheels` separately checks
the complete retained wheel set against the exact record, as described below.

Actual consumers still need integration with the existing installation authority
and verified release/configuration channels, followed by admitted byte/metadata
checks and immutable construction. Candidate release-input generation is a
separate concern (#6941); neither constraints nor this inert record prove an
approved, available CPU/accelerator closure. No production caller is enabled by
these preparation and inspection APIs.

The installation-context Python `resolve_runtime_profile_policy` API and
`runtime-profile-policy` CLI now resolve configuration intent through the
existing installation owner. No profile/approval file is required for the
CPU-first, artifact-preferred, governed-source-permitted baseline. Optional
`runtimeProfiles` settings in the existing owner-bound deployment policy can
disable source fallback or explicitly select a capability. Retained capability
and explicit unprofiled migration remain distinct. Optional
`downloadOrigins` restricts artifact delivery to the selected index
origin and those exact HTTPS file origins. Missing/empty values use
configured-feed delegation: the admitted feed's current exact-file metadata
selects artifact links, with bounded HTTPS redirects and no CDN enumeration.
Nonempty restrictions enter the acquisition policy identity. This is not an
index allowlist, profile approval or a new policy file.
See the
[library contract](../libs/installation-context/README.md) for fields and
readiness/refusal behavior. Its owner/effective-policy digest is an invalidation
input, not whole-record approval, source-byte authentication, a feed permission
or an admission receipt. Explicit profile settings therefore hold ordinary
publication until a profile-aware lifecycle enforces them; a valid configuration
cannot silently be ignored by an older construction path.
This includes explicit management admission and borrowing an existing custody
ticket; managed-only publication without profile settings is unchanged. Pending
installation-mode activation never yields profile intent for the legacy root,
even when the underlying mode resolver reports readiness.
Native constructors do not yet consume this new API;
the actual closure, authority composition and constructor acceptance stay open.

`tools/runtime_profile_release.py` adds the repository-only release-channel
adapter. An optional `runtime_profiles` extension in the existing
`python-artifacts.json` index carries schema
`copilot-extensions.release-runtime-profiles`, version 1, and a nonempty
`profiles` array. Pre-signing artifact validation checks each complete record
against its validated first-party bundle: the raw manifest digest, artifact ID,
`<component>:<version>` release identity, payload digest, component, primary
wheel and every selected first-party wheel digest must agree. An unused optional
vendored library need not enter the applicable closure. Records use the fixed
`promotion-main` approval reference and artifact mode. Source mode remains independent of
artifact infrastructure and is not implemented by this adapter.

`select_release_profile` retains the exact bounded index bytes under the
installer's existing private temporary-input owner, then invokes
`publish_python_artifacts.verify_attestation_subject` against the independently
selected repository and pinned hosted Main workflow/source identity. It checks
the same bytes after authentication before constructing its internal
whole-record approval mapping. Caller-supplied approval maps, ambient producer
hints and a subject's own signer declaration cannot establish approval.
Selection additionally requires the independently selected source release,
artifact/manifest pair, target, component, roots and capability. Returned
evidence identifies the attested subject digest and producer; it is not feed
admission or an installed-generation receipt.

Exact target equality remains the default. An explicit
`allow_compatible_target` selection revalidates the signed profile's complete
closure against an independently supplied target: platform/architecture,
implementation, Python minor and device remain in the same family, every
wheel must support the requested tags and Python version, and marker-dependent
dependencies and extras must still yield the same complete closure. The
returned profile and approval identity remain the original signed record.
This pure selection does not prove that the target belongs to the actual
interpreter, inspect wheel bytes, or enable an installer.
The installation-policy planner accepts the same explicit opt-in and forwards
it to the authenticated selector; it rejects a non-boolean option even when
the release is unavailable. The caller still independently identifies the target
and admits the bytes, and source fallback retains the resolved owner policy.

`tools/artifact_release_discovery.py` owns the existing read-only source
artifact-channel lookup separately from publication tooling. Promotion reuse,
tag lookup and readiness retain compatibility adapters over this owner, and
the opt-in admission toolkit includes it. The reader binds the frozen Dev tag,
content tree, independently acquired trusted Main history, original attestation
and complete immutable asset set before returning index data. It downloads no
executable bundle. Only an actual channel 404 returns absence; permission,
integrity, malformed or conflicting evidence never becomes a fallback trigger.
`discover_promoted_source` derives the channel from the caller's independently
acquired Main commit, not a supplied Dev guess. The stdlib
`promotion_source_history` reader checks its bounded regular pipeline-state blob,
single parent, recorded Dev/release/tag association and existing Git objects.
Its content-only tree calculation is the same primitive used by promotion,
excluding pipeline state and coverage baselines through a disposable index.
Fetched tooling is never imported or executed to obtain these facts.
This extraction is not an ordinary Worktrees installer connection or enablement:
the installer still owes actual source/provider selection, admitted tooling,
profile planning and current-policy custody through publication.

The producer does not yet generate or publish real profile records, and no
runtime caller uses this adapter. Composition with the resolved adopting-policy
baseline, independent source authentication/locking, actual governed acquisition,
seasoning/revocation, measured production limits and consumer integration
remain prerequisites. Existing indexes without the extension retain their
original validation path and neither install nor update requires profiles.

`tools/runtime_profile_wheels.py` adds repository-only actual-byte verification,
not an approval adapter. `verify_profile_wheels` requires the complete exact
filename-to-binary-stream set, caller-supplied total archive/unpacked byte
budgets and a per-metadata-file budget. It compares every archive's SHA-256 and
actual Requires-Python, Provides-Extra and Requires-Dist with the validated
record. The shared wheel inspector checks distribution/version/tag identity,
safe members and each RECORD entry without extracting or executing code.
`tools/runtime_wheel_inspection.py` owns this semantic layer over the shared
stdlib archive inspector. Runtime admission imports it without loading promotion
or publication tooling. The promotion adapter invokes the same inspector and
additionally binds inspected members to the selected first-party source.
Runtime RECORD entries support SHA-256, SHA-384 and SHA-512; weak/unsupported
algorithms refuse, while archive locks remain SHA-256. Distribution aliases and
runtime versions compare by normalized identity. First-party promotion retains
its locked generator, exact version spelling and SHA-256 RECORD policy.
The shared filename grammar lives in the static-admission module so byte
inspection never imports builder/feed machinery. A third-party wheel's
generator is not an approval source.

Streams remain caller-owned and must remain immutable under retained custody
through subsequent construction. Verification detects changed bytes during its
own inspection, but produces no admission/reuse receipt and grants no trust to
a path, feed, release or record. The caller still owes authenticated approval,
source/feed/seasoning/revocation evidence, real device eligibility and the
installation-authority integration. Explicit test budgets are not production
acquisition defaults or permission to enable a consumer.

### Closed inspected-wheel construction

`runtime_profile_wheels.profile_wheel_inputs` composes the same complete-profile
verification with `WheelInstallInputs`, inert construction data containing the
whole canonical profile binding and actual inspected distribution versions.
The caller retains the existing `WheelSnapshot` context through installed
health. This is not an approval token: the existing authority still owes
authenticated release/profile/feed/target admission before invoking a consumer.
No production installer selects this mode automatically.

`installer_wheel_snapshot.retain_wheel_bundle` accepts a previously acquired,
independently selected ZIP containing exactly `wheels/<filename>` for the
caller's complete wheel/hash map. It verifies the aggregate SHA-256 before
opening members, rejects duplicate/extra/unsafe members, and checks each wheel's
size and digest before handing it to the same `WheelSnapshot` owner. The outer
archive and original unpacked files may disappear once retention succeeds.
The existing bounded ZIP reader preflights the actual central-directory extent
and count before `ZipFile` builds an index, and validates each complete compressed
stream rather than a prefix truncated to a forged member size. Malformed filename
encoding produces `WheelError`, like other invalid transport bytes.
`open_wheel_bundle_snapshot` exposes the same adapter for a caller-owned private
root. Its inclusive storage budget counts both unpacked and retained wheel
copies; all operations share the caller's absolute deadline. There is no
network call, new receipt, resolver, approval or live activation. Existing
release/profile/feed admission and actual distribution obligations remain the
installation owner's responsibility; a selected ZIP is not their substitute.

`tools/core_runtime_profile.py` assembles an inert core release-profile
candidate before transport construction:

```text
tools/run-python tools/core_runtime_profile.py --manifest core-manifest.json --native-profile native-profile.json --wheel-dir wheels --output profile.json
```

Run it with the repository's profile-tooling interpreter (`packaging` is
required). The existing native lock supplies the exact target, backend,
acquisition policy and external wheel pins. The core manifest supplies
first-party content identity and root/extras/conditions; every first-party
distribution must be represented in the native lock. The producer inspects
retained wheel bytes, derives current first-party metadata from them and
requires the complete applicable closure to satisfy the unchanged external
pins. A new dependency requirement cannot silently select another version.
Missing, changed, incompatible or unreachable inputs refuse the candidate.
The output binds the exact raw manifest digest and passes the existing
whole-profile and release-binding checks. Publication is atomic and refuses
an existing output; the destination directory must support hard links.

The `promotion-main` field names the intended release channel, not an
approval. This command neither authenticates source/release admission nor
acquires dependencies, signs, publishes, installs or activates anything.
Its caller retains those existing authorities and distribution obligations.

For the pre-signing hand-off, `--artifact-index python-artifacts.json` makes
the same command emit a new artifact-index candidate instead of a bare profile.
The release-profile owner's `with_release_profiles` preserves every existing
source/artifact field and profile, checks the additions against the exact
manifest binding and refuses duplicate profiles. It does not modify the input
subject. The CLI reports both the profile and new index digests.
Candidate subjects obey the same inclusive byte limit as the existing source
release reader; the producer and reader share the artifact owner's limit.

Existing profiles, including those for another artifact, remain data for the
existing full-set pre-signing validator; this composition step is not their
renewed approval. Place the new subject with its unchanged artifact files in
the existing staging flow, revalidate the whole index and acquire fresh
attestation through the existing release owner. The old subject's attestation
cannot approve changed index bytes. No dependency bytes enter this index
hand-off, and the default profile-only output remains unchanged.

`tools/core_release_inputs.py` provides a retained-input adapter for the
first-party core in the existing source-keyed Release. Given independently
selected Dev, Main and content-tree identities and the source owner's ancestry
check, `retain_released_core` authenticates the source index and its unique core
bundle through the existing promotion attestation owner. It validates the
manifest/entry binding, exact archive member set and wheel digests, then yields
private retained index, manifest and wheel paths for the native producer.
Those inputs remain held and rechecked until the context exits; callers must
stage any output until that exit succeeds. The native producer still validates
the selected source and actual wheel metadata. This adapter does not select or
authenticate the source checkout, approve a runtime profile, provision
third-party materials, publish a delivery, or enable an updater.

For a delivery that already holds the first-party wheels,
`retain_reconstructed_core` uses the promotion owner's canonical bundle writer
to reconstruct the selected core ZIP from those held wheels and the exact
manifest bytes. It checks the selected entry's identity and digest within the
caller's byte, count and deadline limits, then holds the temporary ZIP until
the context exits. The caller must still authenticate the source index,
perform any required attestation check on that ZIP, admit the source and
profile independently, and stage consequential output until custody checks
finish. Reconstruction itself grants no authority and performs no download.

`tools/core_release_delivery.py` combines that adapter with the native
producer in one local candidate operation:

```text
tools/run-python tools/core_release_delivery.py --repository <owner/repo> --source-checkout <repo> --source-commit <commit> --main-head <main-commit> --guarded-feed --materials <materials-json> --material-dir <materials-dir> --uv <uv> --output <delivery.zip>
```

The caller independently selects the committed source and Main head and
provides materials and the native selection inputs. The command checks
ancestry, reads the selected commit's release state, and derives its content
tree through the promotion owner before authenticating the matching source
Release. It stages the delivery until retained release-input and material
custody checks have completed, then publishes locally without replacing an
existing destination. Its JSON result includes an **unattested** candidate
index and delivery digest; neither the changed index nor its delivery is
approved by the original Release attestation. This command does not obtain
materials, authorize a profile, sign, upload, install or activate anything.
It also accepts the existing `--native-lock` and `--offline-wheel-pool`
selection modes instead of `--guarded-feed`.
Both this command and `core_native_delivery.py` accept the optional
`--layout manager-isolated` described below; the default remains the
single-environment delivery.

`tools/core_native_delivery.py` connects that candidate producer to the
existing native resolver and delivery owners:

```text
tools/run-python tools/core_native_delivery.py --source-checkout <repo> --source-commit <commit> --main-head <main-commit> --core-manifest <manifest> --wheel-dir <wheels> --native-lock <pylock.toml> --materials <materials-json> --material-dir <materials-dir> --uv <uv> --output <delivery.zip>
```

It composes the selected Git source, checks it against the exact core
manifest and first-party wheels, and projects the applicable core requirements
for the running interpreter. Core source binding hashes independent closure
directories with at most four workers, bounded by available CPUs; it retains
the same content identity and repeats source validation before publication.
`--native-lock` selects a bounded existing UV
`pylock.toml`; its exact bytes remain held and rechecked, and that mode does not
run dependency resolution. The lock supplies candidate filenames and digests,
not approval or a download origin.

Alternatively, replace `--native-lock` with `--offline-wheel-pool <pool.json>`.
The JSON object maps each wheel filename to its `sha256:<hex>` digest; the
files must be alongside the object. The producer retains and inspects this
bounded pool, then runs the retained native compiler with first-party exclusions
and `--offline --no-index --no-cache` against a held index listing only that
pool. Each selected local wheel URL must name the actual retained file and
digest; those local URLs
are not included in the output. The selection is only a closed-pool candidate:
an incomplete pool can hide feed candidates, and it cannot prove upload age or
approval. The result reports `selection: offline-wheel-pool`. Resolution
failures report a bounded, redacted diagnostic; timeouts do not expose the
command or captured output.

Neither of those modes lets UV resolve directly against an online feed:
native UV redirects are not constrained by the wheel acquisition owner's
origin allowlist. Alternatively, `--guarded-feed` captures one affirmatively
trusted native HTTPS feed and runs UV against a private loopback index. The
existing acquisition owner fetches candidates with its origin, redirect,
seasoning and resource guards; each requested wheel is inspected from
immutable bytes and direct dependency URLs are refused before UV sees it.
Withdrawn files and wheel records with syntactically invalid tag components
are not advertised as candidates. Unsafe filenames, mismatched projects and
over-budget tag expansions still refuse the index.
The guarded native index also omits wheels incompatible with the selected
interpreter's actual tags. It first binds the retained UV interpreter and
native target to that same interpreter, and validates incompatible records'
filename, project, any present digest, metadata and duplicate-name evidence. Existing
per-project candidate and metadata budgets bound raw index entries; the global
request-derived candidate cap applies after native compatibility filtering.
Configured HTTPS feed redirects use that same owner's metadata and artifact
delivery policy, including public-index refusal and cross-origin credential
isolation. Explicit nonempty download-origin restrictions still constrain
artifact destinations.
Native non-index selection settings and first-party exclusions remain in
force. Initial selection and final readback share entry validation and the
same native tag projection. The recheck binds all compatible candidate records
and their metadata, plus the index's transport identity; changes to incompatible
wheels do not invalidate that selection. Malformed incompatible entries still
refuse readback. The observed project indexes are rechecked after selected-wheel
acquisition and source validation while the delivery is held; source is
validated again afterward. The index check is a snapshot, not a lock on
subsequent feed changes. The mode
reports `selection: guarded-native-feed`, does not expose feed credentials
or loopback URLs in the delivery, and fails closed on unsupported native
source or index settings. It retains and rechecks the inspected bytes actually
served for each selected lock entry instead of downloading them again. The
acquisition owner validates the captured transport and exact selected records,
then reapplies file-admission rules against the selected wheel's actual upload
time and rechecked seasoning cutoff. Selection and the final index recheck share
request, redirect and metadata budgets. A stopped resolver reports only
allowlisted, nonsecret failure categories or a generic refusal; raw exception
text, feed locations and credentials are never included. Deadline expiry is
reported separately when no earlier failure was retained.

For a retained request-opening failure at the resolver-stop boundary, the
existing error mapper derives its known `project-index` or `wheel` stage from
the exact broker function code identity in at most 16 retained traceback
frames. It reads no frame locals, paths or source files and performs no live
probe. It reads only exact known exception types and already-recorded `errno`,
`winerror` and TLS certificate `verify_code` integers from the retained
exception context; unknown subclasses and arbitrary messages are never
formatted. The scalar is fixed when the resolver stops.
The existing version-1 refusal's `reason` remains an ASCII scalar of at most
128 characters, with the form
`guarded request [stage=wheel,type=TimeoutError,errno=10060,winerror=none,tls=none]`.
Here `tls` is the recorded certificate verification code, not exception text;
`none` means absent or invalid, and an unrecognized cause has type `unknown`.
Codes are bounded signed or unsigned 32-bit integers. The selected producer's
pure `safe_guarded_request_reason()` validator lets a downstream CLI preserve
only this grammar without copying the allowlist. Older producers retain their
fixed categories; older consumers can retain their generic redacted refusal.
No new CLI argument or JSON field is required. These observations perform no
probe or retry and change no refusal, deadline, transport, admission or cleanup
behavior. Unknown owner frames retain the existing fixed refusal; unrelated
or late worker failures retain their opaque class category. These observations
do not reconstruct a historical cause or qualify a delivery.

For a reproducible producer profile, the caller may explicitly supply
`--nonsecret-feed-url` with `--guarded-feed`. The value must be the exact
affirmatively trusted HTTPS index and must be nonsecret throughout, including
its path: the resulting identity is publicly reproducible rather than keyed.
This mode refuses query/userinfo, credentials, multiple indexes and explicit
download-origin restrictions before guarded feed requests. The existing keyed
feed owner still performs acquisition and late revalidation; a separate capture
records the stable anonymous policy in the candidate profile. This is not feed approval,
attestation, publication or permission to expose a confidential URL. The
portable identity binds core content rather than the enclosing source commit;
the caller must still authenticate the currently selected source on every run.

The selected-lock and offline-pool modes reacquire their selected external
wheels through the same governed feed and origin guard. The source-derived roots and
complete inspected closure still have to agree, and unused or first-party
registry entries refuse. The existing feed
owner requires an affirmatively trusted non-public HTTPS index and uses
system certificates; `--download-origin` supplies an optional exact HTTPS
artifact-destination restriction for guarded selection and acquisition.
The selected external wheels, first-party wheels and caller-selected
source/notice materials are retained and checked through candidate creation.
An active third-party local source mapping is refused before resolution;
the producer never silently substitutes a registry origin. This includes the
current Linux Manager `dbus-next` wheel workaround, whose removal requires the
separate affected-feed qualification in #7606. Linux core generation is not
qualified by the Windows path.

An optional `--artifact-index <index>` composes the delivered profile into an
unsigned index candidate in the same retained-input transaction. The index's
Dev identity must match the selected Main source's recorded last promotion;
the original index and release-state bytes remain held through final guarded
feed verification and are rechecked before delivery publication. The result
includes `candidate_index`, its `candidate_index_sha256`, and the
`source_index_sha256`. The index digest uses sorted, compact ASCII JSON. The
caller must independently authenticate the original source index and establish
its release association; the Dev identity check does not authenticate it.
Existing artifact/profile data is preserved, and the changed subject requires
the release owner's full validation and fresh attestation. This index does not
bind the outer delivery digest or select its distribution channel.

The output is an inert delivery envelope; its reported `approval` is
`unattested`. Its selected Main commit establishes ancestry only, not
authentication. Feed qualification, material clearance, source/release
admission, attestation, publication and installation remain separate
responsibilities. The output directory must already exist and support hard
links; existing output is never replaced.

`tools/runtime_profile_bundle.py` provides the matching repeatable transport producer:

```text
tools/run-python tools/runtime_profile_bundle.py --profile profile.json --wheel-dir wheels --output core.zip
```

It freezes the exact profile, retains and inspects every selected wheel through
the existing owners, then emits sorted `wheels/<filename>` members with fixed
timestamps and no recompression. It reads the completed candidate through
`retain_wheel_bundle` before atomically creating the output, without replacing
an existing path. The destination directory must already exist and support
same-filesystem hard links. Input filenames, archive/metadata/expanded sizes,
wheel count, aggregate temporary storage and the common deadline remain bounded.
The CLI reports the existing profile lock ID, transport SHA-256 and byte length;
the profile is not modified or promoted to an approval record.

The producer does not acquire dependencies, select a feed, approve a profile,
install a runtime, publish an asset or change a channel. It does not replace
source-material/notices packaging: the enclosing distribution owner must retain
those materials and its publication authority. In particular, producing a
third-party-inclusive transport does not authorize uploading it through the
public first-party publisher. This command supplies a reproducible candidate
for an existing build/publication pipeline, not automatic pipeline activation.

`tools/runtime_profile_delivery.py` adds the complete candidate envelope around
that unchanged transport:

```text
tools/run-python tools/runtime_profile_delivery.py --profile profile.json --transport core.zip --transport-sha256 sha256:<digest> --materials materials.json --material-dir materials --output delivery.zip
```

`materials.json` is an explicit filename-to-record map. Each record contains
`kind` (`source` or `notice`), `wheels` (a nonempty list of affected selected wheel
SHA-256 identities), `sha256` and `size`. The caller selects and qualifies the
required materials; the command never infers legal sufficiency or obtains
distribution rights. An empty map explicitly selects no accompanying files,
not a claim that none are required. The envelope contains the canonical,
unchanged `profile.json`, `wheels.zip`, `materials/<filename>` and a bounded
`delivery.json` binding their exact bytes. Existing profile identity remains
the selection identity; the envelope digest is a transport identity, not a new
provenance or approval authority.

The producer retains inputs, writes deterministic sorted members, then reads
the entire candidate through `retain_profile_delivery` before atomic,
non-replacing publication to the local output path. The reader requires an
independently selected outer digest and the exact selected profile. It rejects
changed, omitted, duplicate, unsafe or unexpected files, preserves material
bytes without unpacking or executing them, and yields the original retained
wheel snapshot plus read-only material handles/paths for the context lifetime.
The existing wheel inspector verifies the full dependency closure and metadata.
Byte/file/storage bounds and one deadline cover assembly and readback.

For a core containing the self-contained Worktree Manager wheel, callers can
select `--layout manager-isolated` on both the transport and delivery commands
(or pass the same `layout` to their APIs). The envelope uses version 2 and
retains the unchanged, complete parent profile and wheel set. The reader
derives a shared closure and a Manager closure from that profile, verifies
each with the existing wheel inspector, and yields both as
`DeliverySnapshot.environments` alongside the held wheel snapshot. Every
parent wheel must belong to at least one derived closure; a shared root cannot
depend on Manager. Consumers construct each environment from its exact
snapshot subset, while retaining and independently admitting the parent
profile. Derived closures are not separately approved profiles. Version 1
remains the default, and its single-environment collision refusal is unchanged;
older readers reject version 2, so publishers must migrate consumers first.

This is packaging, not pipeline activation, release approval, acquisition,
installation, service cutover or license clearance. The existing public
first-party publisher is unchanged. An aggregate distribution must still use
its authorized channel; neither a self-described manifest nor this command
authorizes public redistribution or replaces consumer-side feed admission.

On Windows, original and retained wheel handles allow shared reads but deny
writers and deletion for their held lifetime, including extended-length paths.
NTFS read-access updates can advance handle change time, so that timestamp is
not treated as a byte revision under this native read guard. Path/handle
identity, birth time, size, mtime and full SHA-256 custody checks still apply;
non-Windows change-time checks remain in place. Original handles close after
the complete set is copied; retained handles close before owned cleanup.

The Python engine's explicit `numbered_candidate(wheel_inputs=...)` path uses
the same `_candidate` and `_construct` owners, independent venv creation,
construction/retention leases, owned children, installed health and completion
boundary as source construction. It retains the source graph for bootstrap
process ownership and validates the existing extras/local-package selection.
It does not introduce another allocator, mutable venv, cutover or fallback.
Mutable dev construction refuses this mode.

Only with inspected `wheel_inputs`, an explicit `local_packages=()` selects no
first-party distribution. This supports a separate immutable build-tools
environment while retaining authenticated source for process ownership and
identity. Local extras are refused for that empty selection. Ordinary source
construction keeps its existing primary-distribution inclusion.
`WheelSnapshot.subset()` borrows an exact nonempty subset of the existing
read-only handles; the original snapshot owner must remain open.

The canonical dependency-policy owner projects only the complete retained
wheel set into a private hash-required requirements file. Named local wheel
URLs carry the exact SHA-256 fragment as well as `--hash`. UV runs offline,
without indexes, ambient UV/PIP/Python configuration, caches, dependency
resolution, source discovery, interpreter downloads or build backends, using
copy link mode and the exact candidate interpreter. Ordinary source policy
continues to reject `--no-deps`; there is no blanket seasoning exemption.
The policy owner resolves a caller-relative UV path or selected command name
to an absolute executable before changing to the retained working directory.

The existing `.runtime-input-origins.json` uses schema version 2 for this path
(source receipts remain version 1). It binds the full profile/lock, mode,
release, source-or-artifact, target and policy data, actual distribution
versions and SHA-256-qualified origins. UV currently records local wheel hash
fragments in `direct_url.json` URLs with empty `archive_info`; installed health
requires that exact hash-qualified origin and rejects conflicting archive hash
fields. It also requires the exact complete installed distribution set, with no
unexpected or duplicate distribution. Receipt/binding/origin/version changes
refuse reuse. The health child reads that existing owned receipt and compares
its canonical wheel evidence with a parent-supplied SHA-256 binding; fresh
origin maps have their own parent binding. Complete profiles/maps never enter
argv, so valid large closures do not hit native command-line size limits.
These bindings check consistency, not authority. Source content plus the whole
wheel binding enters the existing
immutable construction identity, so a changed policy, target or profile cannot
reuse a numbered identity. A new retained copy of unchanged cached bytes can
reuse a healthy runtime without a feed request or reconstruction.

This component does not authenticate a profile, acquire/cache wheels, select
hardware, admit a feed, supply production budgets or choose verified-source
fallback. Missing or rejected inputs never trigger an automatic source or
public-index fallback. Those authority/acquisition and consumer-enabling
contracts remain required.

### Exact-wheel acquisition preparation

The stdlib-only `installer_wheel_acquisition.acquire_wheel_inputs` mechanism
acquires already-selected filenames/hashes, never resolves or substitutes a
dependency. It checks each initial link and redirect before issuing a request,
preserves file upload-time/seasoning and yanked/withdrawn decisions, hashes
streamed bytes and hands them to the existing exact `WheelSnapshot` owner.
Index credentials stay on their own origin; receipts contain opaque feed/policy
identities and origin-chain hashes, not credentials or URLs.

A connection reset before response headers gets at most one retry per URL hop.
Each attempt consumes the shared request budget and deadline and repeats the
same origin and credential checks; the retry is not recorded as a redirect.
Certificate, HTTP-status, integrity and partial-body failures are not retried.

The configured feed may delegate its project metadata and selected file delivery
through HTTPS redirects. Metadata cannot redirect to a public PyPI index.
Only a current metadata entry matching the independently selected filename and
SHA-256 can delegate a wheel link; subsequent streamed bytes must match that
same lock. Empty destination restrictions do not mean a wildcard source
allowlist: no alternate feed is selected and no unlisted artifact is requested.
An explicit nonempty `downloadOrigins` selection retains stricter artifact
destination enforcement. Native acquisition identity includes this delivery
contract and the selected restrictions, invalidating older admission evidence.

Callers declare inclusive package/request/redirect/candidate, metadata,
per-wheel/closure and total temporary file-content budgets and one monotonic deadline.
One invocation-owned worker uses the existing installer process owner; DNS,
headers and body reads cannot renew the deadline. Its frozen helper/control
bytes count against storage and are removed after child settlement, before
snapshot copying. Peak storage is the greater of control plus downloads and
the original/retained wheel copies. No service, proxy or alternate constructor
is introduced. Filesystem allocation/metadata overhead remains a separate
measurement before enabled defaults. A windowless Windows caller uses the
existing process primitive to select a console interpreter for captured worker
protocol, without allocating a visible console. Native extended paths preserve
long selected wheel names. The same deadline caps closed-wheel constructor children and
retry waits through installed health; ordinary source child defaults are
unchanged.

The same worker overlaps up to eight package transfers, bounded by the selected
`AcquisitionLimits.max_workers`; one selects serial acquisition. Request,
redirect, aggregate metadata, closure and temporary-file limits are shared
atomically, never multiplied by concurrency. Each transfer keeps the existing
per-project feed precedence and origin-scoped credentials. Failed transfers
cancel further work; the pool settles before the worker reports its original
failure or releases private inputs. The outer owned-process deadline remains
the bound for blocked native DNS or socket operations. Evidence preserves the
selected input order, regardless of completion order.

`admit_retained_wheel_inputs` applies the same first-owner index, hash,
seasoning and withdrawal rules to an independently selected, already-held
`WheelSnapshot` without downloading its wheels again. It validates each listed
link's HTTPS/origin policy but does not follow or attest an unused wheel
redirect. Its distinct evidence records zero downloaded wheel bytes; it is not
an acquisition receipt or approval. If the selected records omit a Python
hint, callers must compare any returned feed hint with inspected wheel metadata
using the existing semantic metadata owner before consumption. The worker and
selected borrowed copies share the caller's storage budget and the earlier of
the two custody deadlines; the enclosing delivery and any unselected wheels
remain the caller's budget.
This is one metadata pass, not a freshness lease: the installation owner must
recheck current policy at any later publication boundary and retain the actual
wheel owner throughout consumption. Consequential output stays staged until
the admission context exits successfully. No existing installer selects this
path automatically.

The shared `installer_native_feed.py` captures a caller's retained native UV
settings using only the standard-library installer resources. It owns parsing,
captured credential/OS-trust inputs and supported feed-policy refusals, not
configuration precedence, profile approval, source authentication or resolution.
Its caller supplies the existing secret-safe keyed identity operation; capture
does not create a credential key or another approval store. The pure public-index
rejection policy is shared with the existing build-tool trust owner through
`installer_feed_policy.py`, without importing network acquisition into that
owner. Canonical installer synchronization ships both helpers with each Python
adopter. Their presence does not enable artifact/profile consumption.

The native policy identity treats exported certificate DER values as a set:
ordering and repeated identical certificates do not change trust. Other
transport fields and any genuinely added, removed or replaced certificate
remain invalidating. This does not rewrite existing receipts or force a stale
profile to match; profiles whose previous representation produced another
identity require normal independent current-policy admission.

An owner may supply its independently selected first-party package tuple to
native capture. The only admitted constraint exception is the single ordinary
file retained under that transaction's configuration root, named by its exact
arguments, containing precisely those sorted canonical names with impossible
`<0,>=0` bounds. The selected registry wheels must exclude those names. The
names enter the native policy identity; all other constraints, overrides,
workspace constraints and package routing remain unsupported. Native compile
uses `--constraints`, while installation retains its existing option spelling.

The inert shared `installer_packaging_seed.retain_packaging_seed` supplies the
admission toolkit's restricted `packaging>=23` bootstrap. It inherits the actual
owner's held native compiler settings, applicable CLI resolution options and
frozen seasoning cutoffs, rather than
reading ambient configuration again. A fixed metadata-only project lets that
same native UV compiler select one exact governed-feed wheel without running a
source backend. The bounded stdlib inspector refuses dependencies, extras,
non-pure/platform wheels, entry points and paths outside Packaging's Python
package/dist-info layout before the existing offline constructor can execute it.
The owner callback must verify the independently authenticated selected source
and supplied revocations and return the actual current installation policy.
It runs before resolution/construction and throughout retained health/custody.

The additive `source_verifier(payload, SourceIdentity)` keyword lets that
authenticated source owner perform the complete fresh source check, rather than
also hashing the same origin through a second raw-pin owner. It is an in-process
callback, not a serialized receipt, cached grant or source-integrity exemption.
The admission adapter binds it to the exact origin payload and identity and
still checks current installation policy and revocations separately. Native
feed, wheel, interpreter and tooling checks remain unchanged.
Omission preserves the original source-aware owner callback and raw pin check.
The adapter selects the keyword only when the actual executing helper's
signature declares it; an older helper uses that equivalent original path
without new syntax or an effectful probe/replay. Provider expansion and the
conditional adapter ship together; no baseline contract is retired.

This uses the existing installation-owned `.source-build-tools` namespace and
third-party-only immutable constructor, not a shared mutable venv or another
approval mechanism. Its exact binding includes source, effective policy,
native lock, inspected wheel/acquisition, interpreter bytes/facts and invoked
installer/runtime tooling bytes. Changed bindings cannot reuse the old
generation. Windows probes use an explicit native executable path for long
immutable-slot names. This component does not activate an ordinary runtime,
ship a complete toolkit, connect an ordinary installer or establish production
feed availability, enabled budgets or installation savings.

The repository-only `runtime_feed_configuration.retain_native_feed_inputs`
composes an existing release selection with freshly resolved installation
policy and the canonical retained UV preflight. It does not implement another
configuration-precedence reader or execute dependency compilation. Native
interpreter facts, effective indexes, credential inputs, TLS roots and seasoning
are captured before HTTP. Effective policy identities exclude retained paths
and the advancing current-date cutoff, but bind semantic seasoning and actual
source/trust policy. Named environment credentials, retained URL credentials,
bounded netrc input and native UV credential lookup remain private.

The initial adapter supports Windows/Linux system certificate trust plus
captured native explicit CA certificates. Linux system trust includes roots
exposed only through OpenSSL's hash-named certificate directory; capture loads
them eagerly, bounded per file, file count and total size. An oversized
directory or an empty platform root set is acquisition-unavailable, never an
empty trust store. If UV omits certificate bytes from
its settings projection, capture uses only the retained transaction's absolute
`SSL_CERT_FILE`, with ordinary-file, mutation and 1 MiB size checks. Ambient
certificate-file settings never replace that selection; unprojected
`SSL_CERT_DIR` remains explicitly unsupported. Legacy projected DER
certificates retain their existing handling. Unsupported proxy/bypass, keyring,
bundled-root/Darwin trust providers, resolver-altering constraints, metadata
overrides and package-specific index routing defer explicitly before HTTP;
they are never silently ignored or translated into different settings.
Unsafe trust, source ambiguity, corrupt metadata or digest mismatch remain
refusals, not availability. A typed acquisition-unavailable outcome is input to
the existing authority, not permission to change mode or waive a restriction.
No production caller or enabled default budget is supplied.

`AcquiredWheels.construction_inputs` binds validated acquisition facts into
`WheelInstallInputs` and the existing owned generation receipt without mutating
the approved profile/lock. Actual policy/file bindings enter construction
identity and installed health; changing or stripping them cannot reuse that
generation. Legacy wheel inputs without this optional evidence keep their
existing receipt shape. Per-attempt request, redirect, byte and storage counters
remain available through `AcquiredWheels.evidence()` but do not enter stable
generation identity or installed health; unrelated index growth must not
invalidate the same admitted policy and exact wheels.
This consistency binding is not approval or offline
reuse authority: authenticated admission, supplied revocation, source fallback,
real release/client integration and measured production budgets remain parent
gates.

### Authenticated source-build preparation

The repository-only `runtime_source_build.retain_source_runtime_inputs` composes
the selected runtime-source acquisition owner with canonical source preparation,
the retained native compiler and the same governed feed worker.
`retain_installation_source` chooses the existing configured-source provider or
registered-marketplace provider from the actual runtime-source selection.
Provider errors never select another provider. This composition uses no artifact
index or fabricated release selection; unavailable or unsupported native evidence
remains unavailable rather than guessed.
Manager's existing `source_config.default_root` owns its configuration root;
`self_install.default_root` re-exports that same function. Reading configured
runtime-source policy therefore needs no Manager installer import and preserves
the existing environment/home precedence. These narrow primitives do not yet
package a complete installer toolkit or enable an ordinary installer.

One native source lock includes declared runtime/build requirements and the
frontend's `packaging` dependency. Its actual installation owner validates
the held native indexes, credential/trust providers and supported configuration
before the compiler can make package requests. The same retained transaction
then resolves dependencies and supplies acquisition; no second resolver pass
or artifact selection is introduced. `retain_source_configuration` exposes
that existing pre-execution boundary without running the compiler; its native
configuration identity is included in new source locks for later owner
revalidation. It is not a source-lock candidate or an approval.
Its optional `source_verifier(payload, SourceIdentity)` delegates complete
fresh origin authentication to the actual retained source owner, bound to that
exact path and identity. The default still independently reads the source
identity. The source-build adapter composes that verifier with current native
configuration and revocation checks once per verification, instead of hashing
the same origin again in each nested layer. Requirements, retained source and
compact build bytes remain independently checked; nothing is cached or shared
between publication boundaries. This is an additive in-process toolkit hook,
not a CLI, wire-protocol or live-verifier ABI change.
Exact native wheel witnesses must be
unambiguous; inspection precedes backend execution. A separate numbered
build-tools environment runs the existing frontend offline, with owned
deadline-bound children. The existing verified source-copy helper supplies a
compact build workspace, avoiding Windows backend working-directory limits;
both retained and compact source hashes remain checked around backend execution.
Built runtime metadata must agree with authenticated
static declarations. The final complete runtime profile contains only its
reachable runtime closure, not build-only packages. Generation identity binds
source, lock, build and actual acquisition facts through the existing receipt.
Wheel completion uses `runtime_source_wheels.retain_source_profile`, not a
second source-profile builder. Its optional admitted build role must match
the same source, target, component, declared build roots, exact packages and
acquired files before backend execution. Only that explained build-only
closure may be excluded from the final runtime. Its tools binding records the
actual admitted profile, not fabricated promotion-toolchain provenance; the
ordinary promotion-toolchain and generator checks remain unchanged.
Only this exact offline build role overlaps independent library projects, with
at most four caller-owned builds. Their fresh cache-publication validation
callbacks run serially on the calling thread; no source, policy or byte check
is reused across projects. The application builds serially after every library
has settled. On refusal or interruption, no new project starts and all started
builds settle before retained source/tooling custody closes. Pending validation
replies are tracked before enqueueing and refused before executor shutdown,
including a request interrupted after dequeueing. Associated-wheel
and ordinary non-offline paths preserve their serial validation and collision
checks. This scheduling does not extend any per-wheel or whole-operation bound.
When native source output lacks an asserted Python hint, acquisition retains
the selected index hint and source admission compares it with actual wheel
metadata before running a backend; artifact profiles retain their exact check.

Keep the returned context open through installed health and recheck `verify()`
before consumption. Pass its `local_packages` selection to the existing
constructor alongside its wheel inputs. Current owner/source policy and byte custody remain live
checks before each backend and around consumption, through the existing
candidate verifier's nonserialized owner hook, not an approval map. This explicit composition does not enable a
production consumer, persistent offline discovery, source-cache GC, activation
or a live-feed exception. See [source preparation](../tools/prepare_runtime_source.md)
and [validation coverage](testing/wheel-input-inspection.md).

### Explicit registered-marketplace source authentication

`runtime_marketplace_source.retain_authenticated_marketplace_source` is a
repository-only provider for an actual installed native Git/GitHub marketplace.
It resolves effective registration, installation ownership and the native
installed ledger through their existing owners. The reusable
`plugin_resolve.inventory.native_git_inventory_item` proves only cache
consistency: remote/ref, real commit/tree, catalog and complete referenced bytes.
It does not authenticate the origin behind a local remote URL. Ordinary
registered inventory and acquisition retain their existing behavior.

The provider independently acquires the exact cached commit through
`worktree_manager.runtime_source.acquire`, requires its fetched Main ancestry
and tree, and runs canonical source preparation. The installed payload's actual
assembly and version, including the ledger version, must match that prepared
payload. It retains the acquisition lease and private prepared inputs and
rechecks policy, runtime-source preferences, registration, ledger, cache and
both payloads through consumption. Keep its context open and call `verify()`
at the existing backend, health and publication boundaries.

This initial provider supports root catalogs with `plugins/<plugin>` payloads
and absent/Main/full-commit refs using the existing Main acquisition semantics.
Other refs and layouts remain explicitly unavailable, never reinterpreted as
the latest branch tip. Missing native evidence is unavailable; attributable
corrupt, foreign, ambiguous or changed evidence refuses. It neither refreshes
the native installation nor changes runtime-source preferences, requires
artifact publication, maps the marketed engine to the distinct Manager identity,
or enables bootstrap. Bootstrap-safe packaging, normal installer integration,
production feed/closure qualification and measured installation savings remain
separate gates.

### Source origin before admission tooling

`runtime_source_authentication.retain_installation_origin` acquires and prepares
the actual configured or registered-marketplace source before profile selection
and without importing Packaging. Its acquisition-only policy snapshot has no
source-fallback trigger; even a policy disabling source fallback can admit
origin discovery. Only `AuthenticatedSource.for_plan` associates that same held
origin with a subsequently selected, currently permitted source plan. The
source builder can consume it without acquiring another source or losing the
original verification callback. Existing explicitly planned provider APIs
retain their prior behavior.

`runtime_admission_bootstrap.retain_origin_tooling` composes that held origin
with the existing retained native source-compile settings and restricted
Packaging seed. It captures metadata/settings without resolving the runtime
or executing a backend, then lets the seed's existing native compiler,
governed acquisition and immutable constructor admit the tooling dependency.
Current origin, actual installation policy and supplied deny-only revocations
are checked throughout this context. Shared revocation checks remain deny-only;
neither an empty deny set nor an origin snapshot approves runtime construction.
Seed interpreter probes have a separate 30-second ceiling, clipped by the
invocation deadline. They use the existing owned-child runner and caller-supplied
process ownership utilities, so timeout settles launcher descendants before
returning; a long integration deadline does not become a long probe timeout.

The stdlib feed owner rechecks the exact held compiler with `--show-settings`,
its retained environment and working directory. Fresh feed, credential, TLS
and resolver-selection facts must agree with the original captured policy;
this probe never resolves dependencies or executes a backend. The source-lock
producer preserves its configuration callback, and source construction invokes
that original lock's verifier before tools construction and through consumption.
The restricted seed uses the same feed recheck, including when its caller
retains only an acquisition origin rather than a source configuration.

The admitted seed's `verify()` callback is valid only while its constructor
custody remains open. `borrow_installation_origin` lets the admitted interpreter
reuse the acquisition owner's original origin facts and live callback without
reacquiring its exclusive source lease. It independently checks actual policy
and prepared-source identity, never chooses a source provider or performs
release discovery, and refuses use after its own context closes. Facts alone
are not authentication: the invocation owner must retain and bind them to its
actual verifier across the private process boundary.

`artifact_bundle_validation` owns canonical read-only bundle, wheel, manifest
and source validation; promotion re-exports its prior validation API. Its
trusted builder comes only from the bundled toolkit, never fetched source or
publisher tooling. Candidate-root resolution and hashing use explicit root-bound
calls without reconfiguring the imported builder's module globals. This preserves
independent candidate inputs and the release loader's namespace-mutation refusal.

For source-backed suite preparation, Manager self-update, and Manager's
released-wheel verifier, matching the incumbent toolkit's executable build
inputs permits its reuse. When a published Main candidate changes those inputs,
Manager acquires the same commit and tree independently from the canonical
release repository and runs that release's toolkit in a private checkout. The
producer's byte comparisons still verify candidate helpers and mirrors against
their independently acquired counterparts. Wheel attestation, member hashes,
and the selected source closure remain required. A source that cannot be
independently admitted does not supply its own trusted builder. The fallback
does not alter source selection, installation authority, or the existing child
environment contract. When the PR service is selected, the verifier includes
its build hooks in toolkit selection without adding them to the Manager wheel.

An offline local promotion still verifies retained wheel contents against the
bundled builder. Its lease and manifests bind the selected generation and its
bytes; they do not authorize a new executable builder or a network fallback.

The first-hop release keeps its build helper byte-compatible with the earlier
Manager. Worktrees keeps its cold-bootstrap toolkit outside the wheel's
`scripts/` resource scan, so the earlier helper does not package it into slots.

`artifact_release_discovery.read_selected_source_artifact`
checks actual artifact entries, the selected bundle's attestation and source
binding, and its raw manifest digest. A missing component is absence; conflicting
version, asset, manifest, profile or source evidence is a failure.
`plan_discovered_installation_profile` maps the retained acquisition's real
Main history through channel discovery, then supplies these actual release and
artifact facts to the existing policy planner. Missing profiles never erase an
available artifact. The acquisition owner remains live throughout selection;
neither this plan nor a downloaded manifest authorizes construction.

Artifact feed capture also returns an invocation-bound `verify()` callback.
It rechecks the actual installation policy, the original UV invocation's
configuration and the held compiler's settings. Both native preflights share
the original evaluation instant; neither resolves packages. Changes to the
original configuration cannot hide behind its immutable retained copy, and
the callback refuses after custody closes.

`runtime_artifact_inputs` composes the actual selected bundle with its exact
third-party closure. It reselects the attested subject, checks acquired promotion
history, attests and source-validates the first-party bundle, and obtains only
the remaining distributions from the current native governed feed. First-party
wheels need no registry identity. The combined retained snapshot is inspected
against the complete approved profile, including actual dependency metadata.
Its live callback retains source, policy, bundle, feed and revocation checks;
closed custody refuses. First-party-only profiles do not require a feed request.

Copied-toolkit controls exercise real acquisition under `-I -S`, reject ambient
semantic imports, invoke the admitted tooling interpreter, and borrow the held
origin through Worktrees' private live-verifier pipe. A current seed revocation
is refused from that child and again at the seed's context exit. These helpers
remain inert: they do not activate tooling or an ordinary runtime, connect the
native install entrypoint, or complete the ordinary consumer's publication path.

Worktrees' separate `runtime_install_admission.py` qualification API composes
the retained origin and seed with an admitted semantic child. The original
process retains their actual live verifier; the child borrows the acquisition,
plans from its real source checkout and producer, and passes source-built or
selected artifact inputs plus a second verifier to the existing native lifecycle. Its parent
waits for settlement before releasing either context. Artifact mode does not
request source fallback or require that fallback be enabled.

The ordinary Worktrees Python install/update entrypoint routes a standalone
legacy CPU installation into this API only when its existing, owner-matched
deployment policy requires profile-aware publication and the frontend supplies
an exact attributed source. This bounded route requires an explicit `cpu`
backend in the deployment policy; it never infers a migration choice from an
unprofiled incumbent or an implicit default. It retains the policy through source acquisition
and keeps the existing source selection, input deadlines, health and rollback
owners. A refusal does not retry through the plain installer. Unprofiled
installs, managed or namespaced publication, explicit prepared inputs and
repair retain their existing paths and gates. This does not enroll a host or
authorize feed changes or activation. Complete native installer and
artifact-mode qualification, feed-lag handling and production rollout remain
separate.

The selected installer engine loads the process owner from the authenticated
source's separate `agent-procutil` distribution. The admission adapter does
not import an ambient process owner or introduce another embedded copy. The
installation-context helper code is loaded once per process, while each live
verification still resolves current deployment policy and ownership.

### Worktrees source-profile lifecycle boundary

Worktrees' Python lifecycle accepts the shared builder's complete source-profile
binding without flattening its source lock, acquisition or build-tool evidence
into a bare profile. The native boundary checks their source/component
association and independently resolves the actual `agent-worktrees` installation
policy and runtime root; Manager's source-management root does not become the
runtime owner. The existing constructor retains the original wheel inputs.
Its health callback rechecks current policy, and the same frozen policy travels
through the existing governance handover to candidate settlement and native
helper publication. Direct prepared-profile inputs retain their prior contract.
Closed-wheel repair also retains the original source descriptor.
The source/wheel association is checked before constructing publication
governance. Explicit standalone profile-aware policy requires the matching
current policy and a live input verifier; a policy snapshot alone is refused.
Managed publication still requires its independent management lifecycle.
Artifact-profile association separately retains its attested manifest,
whole-profile binding and exact third-party acquisition subset. Artifact mode
requires live admission custody and travels through the same governance
handover; it does not weaken the independent managed-publication gate.
The Worktrees consumer refuses third-party receipts that only list wheel
names and digests: the governed feed-policy ID and each selected file's feed,
upload time, delivery origins, size and non-withdrawn admission state must
survive the handover. This is a consistency check, not a substitute for live
feed and retained-byte verification.

The lifecycle's optional `input_verifier` keeps a caller's live verification
callback in that caller while the actual candidate interpreter owns publication.
Its finite invocation scope uses two private inherited pipes, not a listening
service or a persisted approval receipt. The caller services fixed bounded
verification requests while waiting for the candidate's actual outcome.
The short idle poll applies only before a frame starts. An in-progress frame
is retained until its existing invocation deadline, rather than discarded
when the next idle poll would expire.
Candidate governance carries the verifier contract through its existing JSON
handover and rechecks the live owner at its publication boundaries. Missing,
closed, mismatched, expired or refused custody fails closed. Source declares
`INPUT_VERIFIER_ABI = 1`; a required verifier refuses unsupported source before
construction rather than replaying an older invocation.

Native helper subprocesses prepare an inventory, not the public copies. Their
read-only governance can preserve the contract without borrowing the live pipe,
but cannot acquire publication custody or publish a manifest. Actual helper
copy publication remains in the candidate and rechecks its live verifier.
Cancellation retains the existing wait-for-actual-outcome behavior. Omitting
this optional verifier preserves the prior explicitly prepared-input path;
the ordinary profiled route uses the verifier without changing unprofiled
selection. Installed-state qualification and rollout remain separate gates.

### Explicit Manager source-install integration

The repository caller `runtime_source_manager.install_manager_source_runtime`
composes that held transaction with the actual Manager `self_install` lifecycle.
It accepts only the base Manager installation owner, passes the authenticated
prepared payload and complete first-party/runtime wheel set, and rechecks source
policy at candidate health and immediately before publication. Installed
interpreter markers must match the selected target before completion; the
selected interpreter and UV executable are forwarded through installation and
repair rather than rediscovered from the caller's interpreter, PATH or SDK.
Command-name UV inputs are resolved once before admission, and that absolute
selection is retained through both installation attempts.

The existing standalone candidate adapter accepts these optional closed inputs
without importing repository tooling or `packaging` during bootstrap. It derives
the source generation's `.profile.<lock-id-prefix>` before admission and retains
the existing construction, health, repair, retention and selector-recovery
owners. Matching selected profile generations retain `already-current` reporting.
Update detection compares the package version after removing generated source,
profile and repair identity suffixes; those suffixes do not invent a new release.
Ordinary source installation remains unchanged.

Across invocations, `runtime_source_reuse.retain_source_runtime_reuse` can
borrow the selected completed generation under the existing retention lease.
It reads bounded, ordinary constructor evidence, verifies its full receipt
and installed payload against the completion identity, and compares the
current authenticated source, owner, native configuration, target, component,
extras, local package selection, build profile and final profile. Configuration
identity includes native resolution, prerelease, fork and dependency modes.
Feed identity also binds the captured authentication headers through the
existing machine-keyed opaque digest. Account changes and credential rotation
invalidate reuse without persisting credentials in constructor evidence.
Obsolete selections are unavailable; missing receipts on completed generations,
malformed or changed evidence are integrity refusals, not permission to rebuild
around them.
Present but malformed completion markers are also integrity refusals; only
genuinely absent completion evidence permits cold admission. Reuse rechecks
completion identity during consumption. Closed construction and reuse clamp
each construction/retention lock wait to the held wheel-input deadline rather
than restarting an independent wait budget.
Nonordinary selected slot paths refuse rather than becoming apparent absence.
Reuse validates installed input evidence, including recorded URLs and archive
digests, before invoking module health. Evidence mismatches or malformed origin
metadata are integrity refusals, not permission to reacquire source inputs
through the health-repair path. Module-health failures remain repairable.

`WheelReuseInputs` is read-only constructor evidence, not cached wheel bytes
or approval. The same engine can health-check its exact existing generation,
including installed distributions, versions and archive origins, but cannot
construct a missing runtime or a repair from this type. A genuine installed
health failure releases receipt custody before normal source admission
reacquires actual bytes and enters the existing distinct-generation repair
path. The Manager lifecycle still owns publication and selector recovery.

The optional `revoked_inputs` callback supplies current, immutable digest
denials; it cannot approve inputs. Source admission checks it before installing
build tools and before each backend, and installation/reuse rechecks it at
health and immediately before publication. It covers source, lock, profile,
build and runtime wheel identities. This callback does not query a feed for
fresh server-side revocations; a consumer requiring that evidence must obtain
it through its current authority before proceeding.

This is an explicit repository API, not a new CLI mode or default bootstrap
selection. Its caller still owns source/feed authentication; constructor input
objects and receipts are not approval. The settings-only warm path makes no
package-feed requests, resolves no dependencies and rebuilds no runtime;
configured-source authentication may still access its selected Git origin.
Default marketplace/bootstrap integration, production dependency/native
qualification and measured cold/warm speedup remain separate gates.

### Local wheel applications

The explicit `--install-source` adapters accept locally prepared Manager or
Worktrees inputs without changing ordinary bootstrap selection. Native entry
points advertise support through their read-only `--describe-source-inputs`
descriptor; callers must not send the option to an older executable that does
not advertise it. PowerShell entry points use `-InstallSource`. Other services
can continue using their existing source installers.

Bridge and MCP also provide application-local install entries in explicitly
prepared snapshots (`--project agent-bridge` / `--project agent-mcp`, followed
by the matching profile `--component`). This does not add `--install-source`
support to an older native installer or change ordinary suite selection.
The installed callback executes from its physical flat or nested slot, checks
its installation root and selected generation, and never invokes the outgoing
installer to stop or remove the incumbent.

`tools/local_install_source.py` freezes one full Git commit and builds associated
first-party wheels. For a source selection with `--main-head`, it consumes the
canonical version-preserving local composition, archives that Git tree without
materializing it again, and leaves the selected source's changefiles untouched.
On Windows, the canonical promotion owner's Git calls enable
`core.longpaths=true` for that command only, including scratch checkout,
staging and removal. They do not rewrite repository or global configuration.
The snapshot retains the original `source_commit`/`source_tree`, the selected
`main_head`, and `composition` containing `main_seed` and the composed `tree`.
The prepared native-profile snapshot preserves that association; installation
checks that it does not change while its exact wheel inputs are held.
An unseeded source selection retains its historical materialization behavior;
`--finalized-main` retains the existing Main-ancestry check. Neither local path
allocates package versions or publishes a release. Its default selects Manager only.
Archive text conversion uses LF unless repository attributes explicitly select
another EOL; Windows snapshot inputs use native filesystem paths. On Windows,
construction uses a compact disposable copy of the selected build inputs and
a toolchain; the copy must match the retained inputs, which are checked again
before the record is published.
Repeated `--project` options select a bounded set, such as
`--project standalone:worktree-manager --project agent-worktrees`; `--suite`
is a separate, explicit portfolio-wide choice. A first-party-only snapshot is
preparation data and refuses runtime installation until its native profile is
complete.

The local builder loads the canonical artifact builder independently of the
release controller. Its existing toolchain owner accepts an optional absolute
`uv` executable and monotonic `deadline` for governed preparation. Interpreter
discovery, environment creation, retained installation and version readback
share the caller's remaining budget, checked before publication and success.
The caller still owns process-tree containment. Existing callers without a
deadline retain their prior policy and behavior. These preparation
primitives do not change Manager's ordinary bootstrap or source routing.

Manager wheels also carry an explicit, non-routing complete-profile provider.
`runtime_source_prepare.prepare_application_inputs` accepts an independently
admitted, immutable first-party snapshot and identity, fresh output, selected
absolute native Python/UV and an explicitly prepared tooling interpreter.
The installed provider invokes canonical `local_install_profile` compilation,
admission, wheel inspection and application emission from its own declared
assets, never tools from the acquired checkout. It preserves the caller deadline
and existing 180-second native child cap. The caller retains source/feed authority
and consumes the returned actual snapshot through `manager_inputs`; returned
paths and consistency checks do not grant approval or install a runtime.

The tooling interpreter must already supply the canonical preparation
dependencies, including `packaging`; the provider does not install host
dependencies. This boundary completes associated first-party inputs, not Git
acquisition or first-party wheel production. Missing assets report provider
unavailability; invalid declarations, conflicting source/target/wheel facts and
worker failures refuse without source/PATH substitution. Authentic resource
repair and immutable candidate health remain with their existing owners.
Ordinary bootstrap, configured-source routing and automatic policy are unchanged.

The existing packaged-assets receiver supports explicit version-two `groups`
for these multiple canonical roots. Each group retains basename-only files,
contained relative roots, link refusal and no-overwrite publication. All groups
are preflighted before copying. Version-one declarations and the separate
legacy source-only preparer remain supported; a single-group-only receiver
refuses a multi-group declaration instead of silently omitting resources.
The canonical build-toolchain API accepts an explicit `uv` executable and an
optional monotonic `deadline`. Interpreter selection, environment creation,
retained dependency preflight/execution, installed-version verification and
lazy marker queries share that deadline; public metadata requests retain their
existing per-request ceiling within the same remaining budget. An expired
candidate is not published over an occupied toolchain. Default callers retain
their existing source policy and invocation. `reuse_only=True` retains the same
source/interpreter provenance and installed-package queries but refuses a
missing environment before allocating staging or provisioning a replacement.
This API support alone does not
qualify a packaged complete-input provider or ordinary Manager routing.
Local source construction and the existing plugin, standalone and core artifact
owners also accept the selected UV/deadline. They pass them to the same locked
toolchain and wheel constructor, checking expiry before starting construction
and before publishing the completed artifact/source manifest. Default callers
retain their previous invocation. An explicitly expired zero source deadline
is not replaced by a fresh default budget.

Packaged resources may use `copilot-extensions.packaged-assets` version 2 to
declare exact, portable relative file paths under one `canonicalDir`, including
`.` for the repository root. Materialization preserves those paths beneath
`payloadDir`; it checks every source and destination before copying any member,
rejecting traversal, links, aliases, file/directory conflicts and occupied
outputs. Version 1 remains basename-only. A standalone consumer's declared
canonical inputs participate in its changefile/bump calculation.
Manager wheels and their static validator also retain `.toml`, `.txt` and
`.lock` metadata specifically under `scripts/runtime-source-tools/`, including
the sdist resource path. These layout primitives alone do not declare or qualify
a complete preparation/install execution path.
Manager's own `packaged-assets.json` declares the bounded toolkit file set,
including the canonical construction/profile owners, fixed source-identity
fragments and trusted build selectors. Its
wheel preserves their repository-relative layout. The provider uses Manager's
declared Python 3.11+ interpreter and runtime dependencies, including explicit
`packaging`; it does not depend on checkout imports or provision a parallel
tooling environment. Backend builds still use the existing locked toolchain.
The installed raw-preparer caller recognizes this nested resource layout as
well as the prior flat layout without changing its receipt protocol. Complete
application preparation uses those same packaged owners; configured-source
routing remains separate work.

`local_install_source.prepare_applications` admits one clean merged source and
composes it once with the selected Main seed. It first checks prior completed
outputs through the existing validators; a valid hit returns that unchanged
snapshot/wheel/profile portfolio. Otherwise it builds the explicitly selected
first-party projects once and calls the existing complete-profile owner for
each component. One selected UV executable and monotonic deadline cover the
portfolio. Component extras are explicit inputs to that same profile owner.
The complete-profile worker uses the invoking provider's interpreter through the
caller-owned process adapter and shared monotonic deadline. The build-toolchain
context remains held, including the compact Windows workspace.
The cold parent needs no ambient Packaging installation. The worker checks its
actual native marker environment against the selected parent interpreter and
binds its source-record inspection to the parent's exact record. Existing
source checks run before exposing build inputs and again after profile work;
the completed application map is not published until that lifetime settles.
This adds no second tooling environment or dependency policy.
Containers and Machines ship the same canonical Python source-application SDK
alongside their native initializers through the existing installer-engine
adopter fan-out. Prepared-application validation does not substitute their
legacy native installers or change their existing profile and host contracts.
For development-source complete applications, that same full canonical Git
tree is archived, but extraction writes only the existing selected build-input
closure and project-roster/core-selection metadata. Every archive member still
receives path/type validation, and excluded members cannot hide colliding paths.
Selected payload/dependency bytes and the recorded composition tree are unchanged;
this is an export-footprint optimization, not another builder, cache or source
approval. Ordinary source-composition CLI calls and finalized Main exports keep
their full-tree behavior.
The provider CLI explicitly loads sibling tools from its own script directory
under isolated Python (`-I`); neither the caller's working directory nor
`PYTHONPATH` supplies those modules.
Complete-application preparation retains this same toolchain at
`inputs/build-tools`, including on Windows after the compact source workspace
settles. Standalone first-party builds keep their previous workspace lifetime.
Retaining the toolchain does not itself select prior application outputs or
qualify their native reuse.
Construction and reuse select the running interpreter's stable base executable
through the same canonical toolchain resolver, rather than keying the toolchain
to a replaceable Manager venv path. The profile worker still verifies the actual
native target against the invoking interpreter.
The process interface accepts `--application-extras` as a JSON object mapping
selected component names to extra-name lists. The Manager transport forwards
that explicit selection unchanged; invalid, duplicate or unselected extra
inputs fail before source admission. Installed profile policy remains with the
component owner, not the preparer or Manager.
The CLI selects this mode with `--prepare-applications --branch dev`,
`--main-head <full-commit>`, repeated `--project` selections, `--uv` and
`--timeout`; Main selections use `--branch main` without reseeding finalized
versions. It never acquires a different source. It returns each owner's completed
`snapshot` path, not the first-party
build directory. After all profiles complete, it rechecks their source,
composition, repository provenance, locked application and construction
associations, then checks source admission again before writing
`applications.json`. Failure leaves no completed portfolio receipt.
That completion record binds the snapshot map and complete output bytes with
the existing runtime fingerprint primitive. It establishes local byte custody,
not source, feed or release approval. Reuse examines at most 4,096 direct sibling
attempts and validates at most 32 matching completions, without a second index,
cache root or identity. The same retained toolchain must pass current
feed/interpreter provenance and installed-package queries in reuse-only mode.
The canonical worker then checks the freshly composed source, original build
toolchain, artifact closure and actual wheels; native target, selected extras
and current profile-source policy; complete profile closure; locked application
construction; and unchanged completion bytes before and after validation.
It neither constructs another environment nor resolves a profile, invokes a
backend or regenerates an application on a valid hit. Missing, damaged or
incompatible prior outputs permit fresh preparation without modifying them.
Worker timeout, unexpected failure, a foreign returned map or a changed incoming
source remains an error, not permission to replay construction.
Focused substituted-actor controls cover this orchestration; they do not
qualify actual backend/profile execution, ordinary updater routing or rollout.
Manager's preparation transport invokes this packaged provider once for the
selected portfolio, carrying the frozen Main seed and absolute monotonic
`--deadline`. Its existing installer process owner retains and settles the child
tree; no detached worker or second executor is introduced. Provider progress is
stderr-only so stdout remains one bounded snapshot-map receipt. Manager refuses
missing tooling, UV, Main metadata, unexpected components, foreign snapshot
paths and late receipts. A reused portfolio must have one preparation parent
directly under the same applications root and the same per-component layout;
mixed-preparation maps refuse. This transport does not itself install an application
or establish runtime-generation retention; callers retain their existing source
custody. Ordinary suite routing remains a separate consumer.

Manager's independent Dev self-update consumes this complete snapshot through
the same native input context used by `runtime_install.py --install-source`.
Acquisition settles and revalidates before installation; retained source/wheel
inputs then span the existing Manager installer, publication and cutover owner.
The default config/data root and independent service policy remain unchanged.
Explicit-profile dry-runs require the requested lock and local-package selection,
not merely a source-equivalent selected generation. A changed input detected on
context exit reports failure without replaying installation. The standalone
Dev bootstrap now enters that same complete-input context after checking its
declared process helper. Its original payload remains the source-digest and
repair-ownership subject; the acquired payload and application go to the
existing installer without changing its root or executor. Input custody settles
before requested-command dispatch. Raw attributed Dev payloads require explicit
complete `--install-source` inputs instead of falling back to raw construction.
Main/custom-ref transport and recovery-only entries retain their existing paths.
Actual cold-bootstrap and installed-host qualification remain open.

Worktrees' raw source lifecycle reads the selected generation through its
already-vendored versioned-runtime SDK before process-helper packages are
installed. Both direct-slot and nested application `.venv` interpreters are
checked against that SDK's slot resolver; inspecting an empty or existing
installation does not import an ambient `agent_procutil` package.

`--reuse-install-source <absolute-prior-snapshot>` selects existing first-party
inputs instead of provisioning a build toolchain or running first-party backends.
The source commit/tree, Main seed, composed tree and repository provenance must
match. Each selected project's source identity, complete artifact/source closure,
build policy and seasoning, native compatibility tags and actual wheel bytes are
checked through the existing validators. Wheel inputs remain held during copying,
and the selected prior record is rechecked before returning a new snapshot.
Missing, changed, corrupt or incompatible explicit inputs refuse without silently
falling back to a build. Omission preserves normal construction.

This first-party-only switch is distinct from the complete-application reuse
above, not release-index discovery or new approval authority. It does not reuse or
approve a native dependency profile; complete that profile through its existing
owner before runtime installation.

**Explicit artifact-first application Source.** The selected preparation
provider may instead expose `local_install_closed_wheels.CONTRACT` with schema
`copilot-extensions.closed-wheel-source-preparation`, version `1`, and its
`prepare` function. Callers must discover that declaration from their actual
selected tooling owner before using this path. An absent/withdrawn declaration
is unsupported; do not infer support from a newer payload or retry the ordinary
builder. The installed application owner separately advertises
`closed-wheel-source/v1` in its existing application-install capabilities.

The callable accepts one admitted repository/full Git commit, one explicitly
declared independent project, fresh output, complete existing wheel paths and
independently selected digests, native target, explicit runtime roots, original
artifact provenance, policy/acquisition identities, selected absolute UV and
one monotonic deadline. It admits the existing Git source through the canonical
archive/extraction owner and computes the actual Source identity. Reserved
deployment metadata refuses before stamping. The source-associated application
wheel must match the original static Python, package-data, runtime-metadata and
entry-point declarations. The inspected complete closure must exactly equal the
selected roots, extras and native target. An independent SDK is an explicit
runtime input, not a substitution for an unselected development extra.
Static setuptools association supports the existing src layout and an explicit
flat package-discovery root with nonempty include selectors; selected package
Python members must match the wheel exactly. Unsupported discovery forms still
refuse rather than executing a backend to discover their meaning.
Wheel filenames may hint which archive needs that application association;
they never admit its bytes or exempt any dependency from the complete closure
and emitted-input inspection before application locking.

Preparation preserves the application's original bytes, including development
`tool.uv.sources` mappings and local artifacts. A recorded `input_mode` of
`closed-wheels` selects only the application as local source while the existing
freezer, retained-input and construction owners use the independently inspected
runtime wheels. No rewritten manifest or handwritten lock is involved.
Source extraction prefetches metadata and canonical dependency/resource hints,
then exports only the unchanged canonical validator's complete application
closure. Hints never admit inputs or execute candidate code. Prefix lookup is
bounded by each member's path depth, not the number of selected roots.
All archive entries,
including excluded ones, retain path/type/collision checks; archive identity and
bytes stay bound across passes under the original absolute deadline. Development
metadata outside that build-export contract retains the original full, data-only
extraction under the same deadline, never a fallback around archive refusal.
Metadata discovery and selected extraction use sequential digesting archive
passes instead of header seeks followed by another full read. Moderate stream
buffers avoid repeated large tail copies between small members. Each pass binds
all bytes, including excluded payloads and trailing padding, while the same
entry validator retains its path/type/collision checks. Final archive identity
and full-byte rechecks still precede publication and completion; parsing,
draining and rechecks share the original deadline. No accepted Source cache or
metadata-only substitute for byte validation is introduced.
Fresh closed-wheel Git Source reaches the final snapshot without copying that
same payload again. Closure refusals retain the original Source layout and do
not start snapshot emission. After admission, only that invocation's fresh
Source and its record are moved into the final snapshot. The preparer retains the canonical
closed-source file inventory and complete byte fingerprint before emission,
then compares the package graph, full file set and bytes after the real lock
and readback. Generated development data remains included. Source identity,
complete wheel inspection and all final emitted-input checks still apply;
this is not reuse of an earlier Source or installed runtime.
The existing profile/application owners emit the real associated snapshot and
run the selected UV offline under the existing finite process owner.
One inspected-wheel scope remains open through emission, offline locking and
final readback. The emitted profile and Source record must stay exact, and
the emitted snapshot wheel files and separate application-lock wheel copies
are independently recaptured against the inspected digests before completion.
Retained private copies never stand in for that
final emitted-byte check; all checks share the original absolute deadline.
One constructor-fact call derives its Source hash and wheel-qualified payload
hash from the same fresh file read. Later calls and the enclosing Source and
retained-wheel scope checks still independently observe the actual inputs.
Generated projects carrying a complete admitted construction profile omit the
relative resolver-age cutoff: their retained local-wheel lock must remain usable
when configuration discovery changes or installation happens later.
Acquisition seasoning remains with the profile owner; ordinary application
projects without that construction binding retain their existing age policy.
The result uses the same Source/profile readers and application construction
bindings; the original artifact provenance remains separate from the computed
runtime identity. Association changes during retained use refuse.
The ordinary source/building path retains its existing graph discovery and
local-artifact release-age rules.

This path builds no backend, acquires no dependency, creates no tooling or
application environment, publishes no selector/command and invokes no
application/setup callback. It currently prepares one independent application.
Declared `application-sources` behind unselected optional extras remain inert;
only applicable dependencies in the inspected root/extra/target closure require
their separate owning preparation. A selected missing or unassociated input
refuses rather than silently resolving through the registry. Occupied output refuses,
and partial output remains retained after failure or an uncertain child result;
there is no automatic replay. Preparation, installed protection and actual
readiness remain separate acceptance stages. Existing state-preserving
replacement and independently scoped outgoing retirement are unchanged.

`tools/local_install_profile.py --prepare-profile` completes one selected
component's native dependency closure through the existing configured-feed
compiler and acquisition owners. Supply `--component worktree-manager` or
`--component agent-worktrees`, the first-party snapshot through
`--install-source`, a fresh `--output`, and the selected absolute `--uv`.
Consume the returned `snapshot` path, not an inferred output directory.
Manager wheels that embed their declared `first-party-core` libraries require
only the application distribution, not separate wheels for those libraries.
Profile preparation binds the embedded Python, package data and license notices
to the retained source closure through the canonical wheel/source validator.
Those libraries remain complete construction inputs and contribute to source
identity; unbundled libraries still require their associated distributions.
Existing feed policy, artifact seasoning, source identity and installation
custody still apply; a local snapshot is not independent authorization.

Source profiles support the standard public PyPI default and explicitly
configured public or internal HTTPS default indexes. The retained native
compiler and acquisition owners enforce the same seven-day artifact cutoff,
TLS and exact-wheel integrity for both, including Microsoft internal feeds.
Supplemental or changed feed evidence still refuses this single-default
profile. This source-profile capability does not relax other consumers'
governed-feed-only admission.
Acquisition permits the selected public index itself, but still refuses
substituting another selected feed with a public index, including redirects.
Unreadable or malformed UV configuration is not an implicit public default,
including when revalidating a completed application for reuse.
Reuse retains the full current configuration through the same native compiler
owner before accepting a prior profile. It uses the selected UV executable,
the caller's configuration-discovery directory and the original deadline.
One retained configuration serves the portfolio: two bounded settings probes
and existing local credential inspection, with no resolution, download or build.
Invalid index field types and supplemental environment or project indexes
therefore refuse reuse as they do fresh preparation.
The prior profile must match both source approval and captured acquisition
policy identities, including global and per-package seasoning cutoffs.

An application may declare a first-party SDK association in its existing
`pyproject.toml`, separately from its ordinary dependency/extra declaration:

```toml
[tool.copilot-extensions.application-sources]
fleet-manager = "standalone:fleet-manager"
```

Values use the existing canonical project selectors, not registry URLs or UV
vendored-library paths. The selected application wheel carries this source
constraint into native profile derivation. Only applicable dependencies require
their declared associated input; an unselected optional extra stays inert.
A missing input or a wheel from another project refuses before registry
compilation/acquisition, even if its distribution name matches. The existing
repeated `--project` source preparation supplies complete associated applications
through their normal builders/resources. Dependency-age attribution resolves
the same explicit declaration to the actual contained, inventoried application,
checks its distribution/version/extras and audits its external closure. A familiar
package name without that source declaration is not an exemption.

Worktrees' Windows-native source entry accepts optional `-InputTimeout` with
`-InstallSource`; its existing native driver and Python consumer forward this
as `--input-timeout`. The positive finite duration defaults to 600 seconds.
At closed-input custody opening, the consumer converts it once to an absolute
monotonic deadline and passes it to `project_inputs`. Retention, inspection,
construction and health retain that same deadline: progress cannot renew it,
and an expired handle cannot be extended. This selects only the closed-input
lifetime; preparation, child/lock waits, inactivity and outer-runner budgets
are independent and unchanged. Manager and generic consumer defaults are unchanged.
Native feed capture may retain repeated default/configuration references to
one selected index. The source-profile comparison accepts them only when
both the index URI and captured credential identity are identical, preserving
every reference. Different supplemental indexes or credential identities
remain refusals.

#### Native configuration-selector handoff

The canonical `libs/installer-engine/installer_driver.py` carries
`AGENT_DISPATCH_INSTALLATION_CONFIG`, `AGENT_INDEX_INSTALLATION_CONFIG` and
`AGENT_INDEX_CONFIG_ROOT` through the existing request context and trusted runner.
Relative selectors resolve against the original filesystem working directory
before staging; absent selectors remain absent. Empty or unsupported
selector-looking fields fail rather than silently selecting defaults.

An explicit installation-policy file must be bounded, ordinary and bound to the
selected plugin's exact installation root. Index's configuration-directory
selector remains a directory location, not an installation-root alias; an absent
directory can remain an explicit future location. Other plugins' admitted
selectors are transported without rebinding them to the current plugin.
Authenticated native re-entry must retain the admitted selectors as well as the
existing source, argument, project and incarnation bindings. Changed, missing or
foreign active selectors refuse before native installation effects.

Selector-aware installers retain their pre-driver refusal with an older provider
that cannot transport these fields. Updated providers preserve transport; they
do not teach an older native consumer a new policy schema or prove service
readiness, first-provision behavior, non-admin operation or live lifetime.
No scheduler, broker or account enrollment is part of this transport boundary.

The completed snapshot contains a copyable, locked UV application with its
associated wheels and slot-local install entries. `install --stage` creates
only the nested `.venv`; it does not run setup, publish globals, select a
generation or start a service. Regular installation runs the component's
setup, publication and startup owners. Global command shims follow the
existing selected generation and invoke its slot-local UV project without
dependency synchronization. Construction and reuse retain the canonical
health, completion, retention and rollback checks.

For a prepared application, numbered construction copies its retention
bootstrap from the emitted application's canonical `runtime/` closure into
the slot-local `.runtime-bootstrap`. It does not require the source plugin to
adopt the legacy shared Python installer or carry those helpers in `scripts/`.
Historical non-application construction continues using its declared payload
helpers; missing application resources are not a reason to fall back to them.

Flat historical slots remain supported alongside nested applications.
Manager wheels carry the launchers' complete operational bin-resource closure,
including pane helpers and mux configuration. Shell callbacks and companion
handoffs resolve the immutable owning slot from those installed assets, using
its flat or nested interpreter without following a selector or resolving a UV
project at the asset directory.
Resource-packaging hooks on ordinary source installations use the existing
isolated source-build fallback rather than the static-project wheel cache.
On Windows, the shared standalone build helper uses normalized extended-length
paths for build, wheel staging and installation copies, including UNC roots.
Archive member names remain relative; metadata-only setup still works before
an optional wheel command is installed. No machine long-path setting is changed.
An explicitly prepared application installs its first-party wheels offline
without running those first-party backends. Neither path upgrades, stops or
removes unrelated service installations.

### Prepared downstream application adapter

The explicit repository API `install_source.install_application` composes the
same retained `project_inputs`, numbered constructor and copied application's
regular `install.py` owner for a selected downstream component. It requires a
complete prepared Source/profile/application snapshot, matching invocation
payload, expected generation/hash, selected base interpreter and absolute UV
and runtime paths. It refuses missing applications, changed construction inputs
and the Manager-specific lifecycle before construction. The existing native
session protocol and ordinary bootstrap callers are unchanged.

An independent application needs no plugin manifest. Without `plugin.json`,
the source reader uses its ordinary `pyproject.toml` project name and version;
the normalized distribution name must match the selected component. Existing
built-in standalone aliases retain their mappings. A present plugin manifest
remains authoritative for other components: malformed or mismatched plugin
metadata never falls back to the project declaration. Source/profile byte
association and independent source approval remain required.

Select the API from the exact admitted immutable source, not an installed
module with the same name. That module's `APPLICATION_INSTALL_CONTRACT` declares
`copilot-extensions.prepared-application-install` version one. Missing or unknown
support means this optional adapter is unavailable; never attempt installation
and then replay through a guessed legacy path.

The same module exposes `--install-application` for process-bound consumers.
It requires `--install-source`, `--component`, `--payload`, `--root`, `--uv`,
`--base-python`, `--health-module`, `--expected-runtime-version` and
`--expected-payload-hash`; `--repair` selects a distinct repair generation.
Application-owned setup/start arguments follow a literal `--` separator.
The CLI forwards to this existing API and emits its JSON result, without an
alternate constructor, activation path or legacy retry fallback.

The adapter retains wheel and candidate/process custody through setup,
publication and startup, and requires the application's successful installation
receipt. The existing application owner handles selector/launcher rollback.
That rollback covers publication failure before startup. Callbacks run outside
the selector-publication lease. Startup failure retains the selected candidate
and launchers, leaves last-known-good at its prior value and reports an unknown
startup outcome for application-owned reconciliation; it never infers that a
failed callback had no effects.
The selected and completed-slot application declarations must also agree before
callbacks execute. Changed setup/start/command declarations refuse reuse and
select a distinct repair generation; completed slots are never rewritten to fit
new declarations. Ordinary application installation makes at most one such
construction retry when an existing candidate has a classified content or
health repair requirement. Retained incoming inputs are checked again before
that attempt, using the same acquisition/construction deadline. A healthy
selected repair generation for the same source/profile can be reused.
For agent-containers, removing the former no-op `__source-start` callback is a
classified repair when every other declaration field is identical. This lets a
retained source select its intended declaration in a distinct slot without
replaying the removed callback or rewriting the completed slot. Other valid
callback differences still require explicit repair.
Malformed incumbent selection metadata is not an admission requirement.
Explicit `--repair` starts directly with a distinct generation and does not
add another repair attempt. Fresh-construction failures, changed incoming
inputs, deadlines and actual permission/I/O failures remain failures.
The retry surrounds candidate entry only: setup, publication, startup and
retention-exit failures never replay application execution.
Application callbacks still own service readiness, irreversible effects and
partial-transition recovery. A thrown exception is not proof of no effects and
does not authorize replay. This entry neither acquires/authenticates source nor
builds a downstream project's initial snapshot, grants deployment authority or
provides a new service supervisor. Its caller retains independent source
approval and the application's installation ownership throughout consumption.
It is a supported composition entry, not a complete packaged installer toolkit.

### Protected native ownership handoff

The optional [Linux installation-owner entry](../libs/installer-engine/protected-installation.md)
composes that same adapter from an independently installed root-protected
bootstrap, policy, seed and prepared Source. Its
`copilot-extensions.protected-installation` version-one `linux-root/v1`
declaration belongs to the actual selected provider and native entry.
Missing or unsupported protected semantics refuse without invoking the
ordinary controller with elevation or trying a legacy installation form.
Ordinary callers remain unchanged. The provider does not install its own
trusted seed, grant privilege/deployment authority or establish positive native
qualification; Windows and macOS are explicitly unsupported by this provider.

### Bridge and MCP application startup

Bridge starts its selected Source frontend on a fresh endpoint. It keeps the
incumbent route and running identity unchanged until topology readiness and
the new listener are ready; only then does it publish under the existing
routing lock and attach surviving Session Hosts. A displaced or failed
candidate cannot publish. The incoming frontend observes the predecessor's
native exit rather than sending drain/shutdown requests; owned cold recovery
and shared relay adoption remain fenced until that exit is confirmed. A
superseded frontend uses its own existing host-preserving drain, waits for
nonpreservable work and releases only its generation's Host claims during
shutdown. The successor retries compatible Host attachment after native exit.
This outgoing-provider behavior cannot be retrofitted into an older running
binary by the incoming installer: uncertain legacy convergence remains
retained, not a reason to steal claims or stop the incumbent first. Legacy
and passive-cutover startup retain their existing entry paths. Frontend
readiness does not imply that optional credential sources are configured.

MCP setup prepares configured bridges before selection without overwriting a
separate `AGENT_MCP_HOME`; `AGENT_MCP_INSTALL_DIR` owns the application slots.
Ordinary application startup preserves its existing on-demand policy: no
wanted, owned incumbent means no automatic resident server. A wanted
replacement must actually serve its selected generation and retain the
configured data-socket endpoint. An already healthy exact generation reuses its
native owner and fixed data handle. A failed data-handle publication restores
only the candidate-owned route before owned candidate cleanup when no data
commit occurred; an observed committed owner is retained rather than rolled
back. An existing fixed handle without attributable route ownership refuses
before spawning. Candidate generation endpoints skip occupied socket and endpoint
paths instead of unlinking an existing generation. Setup, selection and serving remain separate
failure boundaries; a reused completion record does not substitute for
serving readiness.

### Bounded wheel inspection

`libs/installer-engine/installer_wheel_inputs.py` is a stdlib-only input
inspector, vendored with the Python engine. Callers supply explicit positive
archive, expanded/member, individual/aggregate metadata, member-count and expanded-tag
limits, plus a finite monotonic deadline. It streams the archive digest and every RECORD
member digest, bounds metadata before parsing, and refuses duplicate/ambiguous
members, unsafe paths, encryption, links, malformed headers and changed source
files. It neither extracts package contents nor runs package code or a backend.
Promotion uses the same archive verifier while preserving its additional
source/toolchain identity checks.
Stored and raw DEFLATE streams are consumed independently of `ZipExtFile`'s
declared-size truncation, checking full length, CRC and end-of-stream before
metadata parsing or hash acceptance. Trailing-dot/space path components refuse
as Windows aliases; decompression failures remain structured integrity errors.
On Windows, reserved device names and invalid filename characters also refuse.
Metadata-directory suffixes are checked case-insensitively, and local-header
offsets are bounded before a member is opened. Header parsing follows PyPA's
[core metadata `compat32` convention](https://packaging.python.org/en/latest/specifications/core-metadata/),
preserving raw dependency fields rather than decoding email encoded words.

Compressed tags are deduplicated and bounded before Cartesian expansion,
including the selected filename's tags. Member ancestry uses a deadline-checked
component trie rather than repeatedly joining every prefix of deep paths.
ZIP32/ZIP64 preflight bounds actual central-directory entries and directory
bytes before `ZipFile` allocates an index; the aggregate metadata budget also
caps that directory. Declared entry counts cannot bypass the actual scan.

The complete-profile verifier above uses this bounded core through the shared
promotion inspector, not a separate per-wheel semantic facade. Its existing
byte budgets retain their total-closure and per-metadata-file meanings; callers
may additionally supply `WheelLimits` and a shared monotonic `deadline`.
The initial archive hash uses the smaller of the remaining closure budget and
the optional per-wheel archive limit; default runtime inspection derives its
archive cap from the caller's closure budget rather than promotion's cap.
Per-metadata-file limits do not reduce a separately supplied directory/aggregate
budget. Without explicit `WheelLimits`, the archive budget bounds the directory
and the three individual file ceilings bound metadata; first-party promotion
retains its own stricter directory budget.
Record validation and its dependency walk share the same deadline and bound
compressed filename and target tags before calling the packaging parsers.
Runtime RECORD policy permits SHA-256/384/512, while
source-binding member facts always retain SHA-256 and first-party promotion
still requires SHA-256 RECORD entries. Neither facts nor a matching digest
authenticate the profile, admit a feed or authorize cached input. A successful
inspection is not a retained snapshot: construction must still own immutable
input custody and obtain authenticated selection/acquisition evidence. No
installer selects or activates this preparation API automatically.

### Shared engine delivery

A canonical pair of files, `libs/installer-engine/installer-engine.ps1` and
`.sh`, carries the installer logic that was mechanically duplicated across
every Python runtime plugin's own `install.*` before this existed: native
command capture, the transient-uv-race retry helpers (SRE module mismatch
`#6785`, `pyvenv.cfg` corruption `#6852`), signed-venv creation, `uv`
self-bootstrap, schema-version-3 deploy-manifest writing, and a minimal
self-provisioning binstub writer (`Write-SimpleBinstub`) for a plugin with no
scheduled-task/service lifecycle. Adoption is **opt-in and byte-vendored, not
imported** at ship time, but there are now **two valid dev-time authoring
forms**:

- **Byte-vendored form** — the adopter keeps a real
  `scripts/installer-engine.{ps1,sh}` copy in its own tree, byte-identical to
  canonical and kept in sync by `tools/sync-installer-engine.py` (`--check`
  verifies; write mode repairs or refreshes the local copies).
- **Canonical-reference form** — the adopter's `install.sh` / `install.ps1`
  sources `libs/installer-engine/installer-engine.{sh,ps1}` directly while
  working on `dev`, and keeps **no** plugin-local engine copy there.

Adopters that scrub generated build residue before a package attempt must do so
before every bounded retry, not only before entering the shared helper. The
PowerShell helper accepts `BeforeAttempt`; Bash accepts a shell-function name
through `INSTALLER_ENGINE_BEFORE_ATTEMPT` and its source-path argument through
`INSTALLER_ENGINE_BEFORE_ATTEMPT_ARGUMENT`. A failed callback stops installation.

Regardless of the dev-time form, the **shipped payload is always materialized
back to a real local `scripts/installer-engine.{ps1,sh}` copy** before release:
`materialize_main.py` / `preview_release.py` copy canonical into the plugin's
own `scripts/` directory and rewrite the wrapper back to the local source line,
so the installed artifact never reaches across a plugin boundary at install or
runtime. `tools/sync-installer-engine.py`'s own `unregistered_adopters()`
check also fails closed if a plugin references or carries installer-engine
content without being registered in the tool's `ADOPTERS` tuple, so a
hand-added adopter cannot drift silently forever.

Referenced Python support assets are materialized with the engine. The same
canonical dependency-policy bytes also fan out through
`tools/sync-versioned-runtime.py` to runtime plugins that have not adopted the
shared shell engine; those installers must not invent a second policy.

`agent-worktrees`' packaged non-editable launch fallback follows the same
contract: the authoritative launch-wrapper scripts live under
`worktree-manager/bin/` on `dev`, but release/preview materialization copies the
manifest-declared wrapper set into `plugins/agent-worktrees/bin/` before ship,
so `deploy_wrappers()` in a packaged payload never depends on a sibling
checkout being present.

The engine deliberately does **not** cover per-service concerns that
genuinely differ across plugins — scheduled-task/service lifecycle,
sibling-plugin installs, or any bespoke per-service config — those stay in
each plugin's own `install.*`, which sources the vendored engine file for the
shared primitives and supplies its own config/parameters around it. Vendoring
(byte-copy + `--check` drift detection) was chosen over a runtime
git-fetch/import specifically to preserve this doc's existing
self-containment constraint (a plugin's installer must not reach across a
plugin boundary at install time) — see the `vendored-installer-engine`
effort's Journal for the full git-fetch-vs-vendoring reasoning.

### Python-owned construction foundation

For the earlier pre-runtime Windows admission boundary, the canonical
`agent-procutil` package also carries native daemon/owned-child helpers, and
`single-instance-lease` carries the native counterpart of `OperationLock`.
They reuse WMI outside-Job admission and the exact existing kernel lock
protocol; owned writers enter their strict Job atomically at creation.
Their API and qualification boundary are in the
[procutil bootstrap reference](../libs/agent-procutil/README.md#windows-bootstrap-and-shell-admission).
Those helpers still require setup-provided Python; they do not supply the
Python-free first-toolchain stage required by the managed-Python target.
They do not themselves construct a driver foundation or migrate any first-use
publisher. Bootstrap source admission, durable interruption fencing and
immutable publication remain consumer obligations.

The finite Windows standalone consumer is
`libs/update-driver/scripts/foundation-produce.ps1`: it composes those primitives
with source-bound progress, frozen canonical acquisition and immutable
construction under the same authority. The
[producer contract](../libs/update-driver/README.md#finite-windows-foundation-producer)
owns its API and qualification boundary. Ordinary first-use publication and
queue-aware foundation upgrades are not enabled by that consumer.

`libs/installer-engine/installer_engine.py` is the in-progress Python ownership
seam for the mutable-dev-slot effort, not a completed installer adoption.
After input validation, first-touch construction requests the runtime root
itself with mode `0700` before `.installer-inputs` can create parent directories.
POSIX construction/retention/publication leases likewise request their root
with `0700` before their private lease directory. `exist_ok` never repairs an
existing root's mode or owner; existing consumers retain all refusal checks.
No process-wide umask is changed. The Windows private-lease DACL creator and
its ownership/repair admission remain unchanged.
Construction follows the complete transitive local `tool.uv.sources` graph.
The canonical dependency policy's `retain_uv_install()` transaction is the
single owner of its source snapshot, resolver configuration and admitted argv;
the Python lifecycle retains that context through child settlement and installed
health. It verifies the copied file coverage and content against the admitted
source identity, and records the transaction's actual non-editable installation
origins, not a second snapshot's paths. `freeze_inputs()` also retains the
pristine source payload for an installed preparation callback, independently
of UV's rewritten build metadata. Its completed file work renews the existing
snapshot inactivity deadline; every time check reads that current deadline.
An inspected closed-wheel input's absolute deadline remains an independent
ceiling and cannot be renewed by snapshot progress.

Ordinary immutable Python-engine candidates can reuse locally built wheels
without changing raw-source delivery. `installer_source_build.py` positively
admits static, pure-Python `setuptools.build_meta` projects with ordinary
`setuptools`/`wheel` build requirements. The same retained native UV settings
and frozen seasoning cutoffs admit a private copied build-tool environment.
Its actual installed bytes and modes, selected interpreter/target, UV, build
helper and build environment identify subsequent offline, no-isolation builds.
An open build requirement or a backend version alone is not a cache identity.
All selected build-requirement groups are provisioned before the offline
construction loop. Local preparation, network-capable tool acquisition and
offline source/tool hashing, copying, builds and verification have named
progress and independent process allowances using the configured constructor
child timeout; their numeric defaults and the outer request lifetime do not
change. Acquisition time does not consume the offline allowance. Offline
deadline errors identify that phase and retain their original cause; integrity
refusals are not relabeled as timeouts or cache misses. Unsupported backend
fallback and subsequent runtime installation run outside the offline phase:
this boundary does not claim that the complete installation is network-free.
Per-request update-driver custody stays with the constructor and its admission
handoff. Its witness is excluded from the offline builder environment and cache
identity, so a new update request does not invalidate unchanged project wheels.
Other build-environment changes remain part of the identity.
The base interpreter is resolved in the caller's context before changing child
directories. Native `uv cache dir` selects the retained transaction's cache;
offline builds keep that exact location even after feed configuration is removed.
Hardlinked build executables or helper files retain the original isolated-source
transaction before cache effects: strict snapshot hashing is not relaxed to
admit a shared build identity. This does not disable immutable runtime-wheel
hardlinks.

Each compact project binds its own content and modes, excluding separately
declared nested vendored projects. A library-only edit therefore need not rebuild
unmodified app/library wheels. The installation owner's `.source-wheel-cache`
uses the existing kernel construction leases and atomic entry publication;
hits verify and select the stable, immutable archive without copying another
source tree or changing its URL between generations. Keys read the retained
project directly and bind normalized TOML content without remapped UV source paths;
a miss copies and rechecks the project before running its build hook.
Before a new non-isolated build, the admitted backend's
`get_requires_for_build_wheel` hook must report no additional requirements.
Otherwise the original isolated-source transaction is retained explicitly,
including older Setuptools contracts that report `wheel` dynamically.
An exact cache hit does not rerun this hook.
Corrupt or incomplete entries fail explicitly instead of being
silently rebuilt. Source or tool mutation during a build refuses publication.
Tree verification reserves the aggregate file/byte budget before reading,
then overlaps at most four held-input reads per batch. Selected file metadata,
per-file size bounds and the shared deadline still apply, and all reads finish
before return or error cleanup. Project builds and runtime activation stay serial.
This storage is byte custody, not source, feed or installation authority.
The assembly diagnostic reports built/reused project counts and tools,
acquisition, offline and total elapsed time on stderr; named phase transitions
are flushed separately without altering result framing. Those counts describe
local wheels, not completed runtime generations or the whole update duration.

`numbered_candidate(source_wheel_cache_root=...)` may select the same
installation owner's ordinary cache for a private control bootstrap and its
target candidate. Without that argument, caching remains local to the candidate
root. Source, backend, tool and build-environment bindings still decide reuse;
construction, retention and publication authority remain with each candidate.
Worktrees scopes the cold control's payload environment to the same admitted
authority as its child, restoring the caller's value after settlement. Compatible
retained controls receive no new command-line argument.

Ordinary source-wheel phases now renew their quiet allowance from actual child
stdout/stderr and completed file, copy and verification units. The owned
constructor relays child bytes immediately, including partial lines; its
Windows retention guardian keeps the final completion JSON on stdout and
relays progress separately on stderr. Each completed source-phase renewal
flushes its progress to stderr, keeping the native observer's allowance from
lagging the local deadline when a quick unit precedes a longer productive unit.
Frequent completed units emit a compact flushed progress byte rather than a
full diagnostic line each time. Detailed reports use a minimum interval of one
second or one quarter of the quiet allowance, whichever is shorter; the terminal phase reports the
complete unit count. Every completed unit still renews and emits progress,
without periodic keepalives or changing parsed stdout or native capture limits.
A silent child still times out and must
settle every owned writer before construction or retention custody is released.
Native relay errors preserve their error codes; failed strict Job confirmation
retains the exact process and Job rather than treating handle closure as proof.
Legacy Python observers run after settlement and cannot perform live stdio.
Source-cache publication reads the phase's current allowance rather than a
stale pre-build wall-clock limit. Explicit caller-supplied absolute deadlines
for closed-wheel acquisition/inspection remain absolute, and all byte, file,
identity, seasoning and publication checks remain unchanged. No supervisor
generates periodic output to conceal an idle backend.

Initial source selection and UV-input retention use the same phase reporter.
Completed directory scans, file copies, matching source comparisons and
deterministic fingerprint entries renew the constructor's quiet allowance;
the check precedes renewal, so late completion cannot erase a silent expiry.
Retention reporting finishes before construction starts, while the original
retained-input owner keeps its files until construction and native cleanup
settle. The optional fingerprint callback does not change framing or digest
bytes, and CLI stdout remains unchanged.

Deferred source identity validation and snapshot stamping likewise report
completed input checks, deterministic fingerprint entries and file copies on
stderr. PowerShell source callers select stderr-only native byte streaming
while retaining the original captured diagnostics, stdin, exit code and parsed
stdout; POSIX command substitution already leaves stderr attached to its caller.
Snapshot leases, source revalidation, copy semantics and publication cleanup
remain with their original owners. Quiet copying still expires through the
caller's existing process owner; progress cannot publish an incomplete snapshot.
Native self-stage watchdog integration remains a separate boundary.

Ordinary immutable source candidates request UV hardlinks from its extracted
wheel cache, with UV's normal copy fallback when linking is unavailable.
Mutable development refresh and the private build-tool environment retain
copies. Installed preparation replaces generated build provenance atomically
instead of overwriting a potentially shared cached file. Cache retirement may
unlink its own files without invalidating the hardlinks in completed venvs.

The final native install substitutes those inspected local archives for the
already admitted local targets, retaining runtime dependency resolution,
configuration and seasoning. Its additive `source_wheels` origin evidence binds
archive digests and member hashes. Installed local contents are confirmed once,
before any owner-defined preparation that intentionally generates runtime
provenance. Existing installed health, completion and lifecycle publication
remain in their original order. Completed-generation reuse does not construct
another tools environment. Mutable dev builds, dynamic/custom backends,
setup scripts beyond the ordinary `from setuptools import setup; setup()`
boilerplate, `script-files`/`data-files` layouts, and custom build/cache settings explicitly retain the original
isolated-source path. Graphs with differing build-requirement sets retain
per-project isolated tools rather than combining potentially conflicting pins.
Non-project UV source mappings, including Manager's admitted bundled `dbus-next`
wheel, also retain the original transaction and its requirements-file mappings.
A refusal or a failed supported build is not a silent
fallback. This applies to actual Python-engine callers, not automatically to
the other native installer implementations.

Completed source-wheel generations compare canonical distribution names when
checking their dependency graph. Older directory-origin evidence retains its
original project-name spelling.

Within that transaction, path-replacement forms and their ordered matcher are
prepared once rather than rebuilt for each metadata scalar. Overlapping local
package roots share verification only for the same original/retained file pair;
every distinct pair still compares both content hashes and contributes its
original-source hash. Neither result survives the transaction or replaces the
construction owner's source-identity and fingerprint checks.
Content comparisons overlap in batches of at most four, with at most four
pending readers. Results and failures retain input order, and every submitted
reader settles before return, refusal, cancellation or snapshot cleanup.
Copying, resolver admission and publication remain sequential; no content check
or installer deadline is removed.
The bootstrap requires Python 3.11 or newer.
The POSIX guardian observes its direct child without reaping it until the
owned process group is settled. Python 3.11/3.12 on macOS lack `os.waitid`;
there it uses the existing `ps` process-state dependency to observe zombie
state without releasing the child's PID/PGID. It does not raise the declared
Python floor or use a reaping `Popen.poll()` fallback.
Worktrees' Windows pre-lifecycle admission independently requires Python 3.10+,
the declared minimum for its payload and shared human-output helper, before
reserving ownership or staging the installer. A working but older `py -3`
selection is not sufficient: discovery probes the registered selectors listed
by `py -0`, then real PATH interpreters, excluding WindowsApps aliases. There
is no fixed upper version bound for launcher discovery. An explicit
`-BootstrapPython` must be an existing absolute, compatible interpreter; an
invalid explicit selection is refused rather than silently replaced. Discovery
never installs Python or changes PATH. Interpreter paths cross the native-output boundary as
ASCII-safe JSON strings, preserving non-ASCII paths without changing the host's
console or pipeline encoding.
The payload-only admission CLI and its interpreter probes use `-I -S -B`:
they need only the standard library and explicitly loaded payload helpers,
not site-package initialization. This does not change candidate construction
or installed-runtime interpreter startup.

When a Worktrees caller explicitly supplies its existing interpreter
(`-BootstrapPython` on Windows or `--runtime-publication-python` for Bash),
early context reads use the payload-owned canonical Python validator in
isolated, no-site UTF-8 mode. Windows reuses the existing hidden-process reader and
retains diagnostic stderr and the actual exit; empty output is not turned
into a blank output record. Its consecutive initial validate and status
queries run through one finite payload-local transport process. That process
calls the same canonical SDK CLI actions with their original arguments,
preserves each raw JSON response, and stops on the first failed query. It
does not cache a decision, introduce another authorizer, or combine reads
across staging or construction. Publication and later revalidation remain
fresh calls at their existing boundaries.
The same validate, status, publication and
governance-revalidation checks remain at their original boundaries, with
their original arguments. Without the hint, POSIX retains the Python-free
Bash reader and Windows retains the native PowerShell reader. This selects
an existing read adapter, not a different installation owner, construction
interpreter, publication lease or recovery authority; it never installs Python.

Canonical admission uses the requested package root as its working directory.
Relative package/configuration relationships are retained without accumulating
the caller's absolute checkout ancestry on each control/dev transaction. The
native regression checks nested retained graphs against Windows' build-directory
limit; long-path file support alone does not make a deep backend working directory
acceptable to process creation.

`numbered_candidate()` constructs or admits an ordinary numbered identity and
keeps its shared retention descriptor until the calling lifecycle exits the
context. Exact reuse never obtains exclusive construction ownership or invokes
venv/package writers, even when construction tools are absent. Unfinished
builders recheck under the canonical OS lease; completed content drift or
invalid evidence refuses instead of rewriting a published slot.

An optional owner-supplied `validate_candidate(slot)` runs after installed
health but before a new completion marker, and before exposing any reused
candidate. Source-profile callers use it to recheck retained source and the
installed interpreter target under the same custody. A rejected new candidate
remains incomplete; the hook does not activate or rewrite a published slot.

An explicitly selected `extras` tuple on `numbered_candidate()` installs only
declared optional groups on the primary package, inside that same retained UV
transaction. Names are normalized and ordered; unknown, duplicate and mutable
selections refuse before runtime writes. Non-base admission fingerprints bind
both the complete source fingerprint and the selected extras. An empty selection
retains the existing source-only identity and origin-receipt compatibility.
Changing selection cannot reuse or rewrite another completed profile under the
same slot name. The installed-origin receipt records non-base selections and is
checked again on reuse, even after frozen inputs have been retired.
The caller still owns the distinct slot name, profile-specific health/launch
contract and lifecycle; this seam does not select a machine's desired profile,
activate a runtime, provision sibling environments or qualify a native platform.
Mutable `dev_candidate()` does not accept non-base profiles.

For an independently declared role, `numbered_candidate(local_packages=(...),
extras=(...))` additionally selects the exact local distribution closure to
install. Names are normalized and must belong to the admitted source graph;
source construction always includes the primary distribution. The caller supplies every required
transitive local distribution, not paths or replacement project metadata.
UV remains the dependency resolver: an incomplete closure fails resolution,
rather than fetching an omitted first-party distribution from a registry.
Installer-owned contradictory constraints forbid those omitted names, including
prereleases. Selected roots alone supply runtime requirements and package
operands; unselected roots do not contribute unconditional dependencies.
The retained dependency-policy owner creates these generated constraints
through `retain_uv_install(excluded_local_packages=(...))`, snapshots and
audits them before execution, and keeps them outside the caller-relative
source-layout anchor. Deep source paths therefore do not become deeper
retained backend working directories merely because a role excludes packages.
This does not modify `pyproject.toml`, infer a machine role or duplicate a
PEP 508 resolver.

The complete local source graph is still validated, snapshotted and fingerprinted
under the canonical retained transaction, including build/ownership helpers and
unused roles. The selected extras and local names additionally bind candidate
identity and installed-origin evidence. Fresh and reused health require selected
non-editable installed origins and refuse any omitted local distribution that
is actually present. `ReadyCandidate.local_packages` reports the normalized
selection. Without inspected `wheel_inputs`, an explicit empty tuple selects only the primary distribution;
`None` preserves the existing all-local-input behavior and its identity/receipt
compatibility. Mutable `dev_candidate()` refuses explicit local selections.
The caller owns the named role, distinct immutable slot, role-specific health
and ordinary publication/removal lifecycle; this construction seam does not
make an installer, service supervisor or selected command catalog by itself.

Numbered content conflicts raise the typed `ContentRepairRequired` signal,
which remains a `RuntimeError` for existing callers. The Manager adapter handles
it inside candidate construction by selecting a distinct repair generation,
just as for a settled installed-health repair; it never rewrites the published
slot or leaks this recoverable admission outcome out of borrowed execution
custody. Exact wheel-receipt reuse still cannot construct another generation.
Other callers retain their existing handling of content conflicts.

Reused installed-health failures request distinct-generation repair when the
probe exits unsuccessfully, cannot create its child, or reaches its deadline
after every owned writer has settled. Process creation is distinguished by
`agent_procutil.SyncProcessLaunchError`; the installer propagates a separate
settled-child timeout type. Missing-file launch errors also remain
`FileNotFoundError` instances, preserving missing authentication-tool detection.
Ownership, Job admission and cleanup failures are
not repair licenses. Fresh construction still fails its health gate rather
than reporting an unhealthy candidate ready.

For a materialized source deployment, the Python lifecycle validates
`runtime-source.json`, publishes the canonical source snapshot and selects its
exact source-qualified runtime identity. It does not coalesce across source
generations or silently downgrade to a plain package slot. Package provenance
remains the declared package version; deployment evidence retains the full source
identity, including when an explicit repair adds its own generation suffix.

Worktrees retains the installed payload's command owner separately from those
source inputs. Its Python publication binds the deployment manifest through
the canonical legacy manifest-publication context, retaining the admitted
command lease or publication lock through selection, commit and rollback.
The resulting manifest includes the validated command receipt and completed
lifecycle evidence, rather than replacing them with an unbound installed-build
record. A prepared source artifact does not become the installation owner:
the existing global command, runtime root and durable state remain addressed
by the original installation identity. Namespaced publication retains its
existing receipt and lock path.

An installed Worktrees `dev-release` can restore a completed retained slot even
when the original checkout and installed publisher are unavailable. Its exact
completed-slot bootstrap validates the incumbent command receipt's normalized
source, installation root and current environment, retaining the original
publisher identity rather than attributing the bootstrap as a new source.
Lifecycle evidence must be absent or complete for that same owner. Legacy
publication custody precedes whole-operation cutover custody and is reused
through nested settlement. This restoration does not override managed-deployment
policy, admit unfinished lifecycle evidence, or grant ordinary source publishers
permission to copy an incumbent receipt.
Both legacy lock paths forward the caller's remaining wait budget; ordinary
lifecycle admission consumes that same budget before acquisition.

On Windows, release from `versions/dev` holds the selected slot's shared
retention lease while the canonical finite execution driver drains and settles
the request. Its isolated caller-owned executor uses that retained interpreter
directly; it does not start a detached worker or send the mutable slot through
the generic immutable-runtime launcher. Numbered-slot invocation and the
generic launcher's refusal of `dev` remain unchanged.

Reuse also runs an isolated installed-origin health probe under retention. Its
historical, non-editable local origin remains attributable to this runtime's
frozen-input staging root even after that build's snapshot is removed. Failed
health preserves the published bytes and selectors; it never becomes permission
to rebuild that identity. A Python health callable can exercise lazy imports
before both fresh publication and healthy reuse; Worktrees requires its full
command surface, not just a package import.

An optional installed `module:function` construction callable receives JSON
data under the same owned, isolated candidate interpreter. It runs only for
fresh construction, before the installed-origin/full-surface health gate and
immutable completion publication; exact reuse never reruns it. It receives
the `frozen_plugin` field as a pristine, verified source snapshot held by the
candidate owner through preparation and health. Ordinary source keeps it
separate from UV's
retained build projection, whose dependency metadata may be rewritten to
disable editable installation. Explicit closed-wheel Source does not rewrite
that metadata, so its invocation-owned retained copy also serves as the original
snapshot; content, graph and Source-pin checks still surround the callback.
Payload preparation must not copy a rewritten build
projection into an identity-qualified payload or return to live source inputs.
Both snapshot content and selected source identity are revalidated around the
callback; installed-origin checks continue to attest the actual UV build inputs.
Worktrees uses this seam to stamp source provenance, the frozen package version, UTC build
time and a distinct `runtime_generation`, and to remove unused unsigned
Windows `agent-*.exe` console trampolines. POSIX scripts and the signed Windows
interpreter are preserved. Package-version comparison accounts for normalized
distribution metadata while retaining the declared version spelling. Its
health callable checks the stamped identity and full command surface; missing
or conflicting metadata is a repair refusal, not permission to restamp a
published slot.

Worktrees' native install/update/provision entrypoints now invoke its vendored
Python lifecycle driver; native prerequisite and platform/project setup remain
outside that operation. Publication executes under the retained candidate's
own interpreter, not by importing its site-packages into a possibly
ABI-incompatible bootstrap interpreter. The parent keeps candidate/rollback
custody while awaiting that receiver. Receiver diagnostics stream to the caller
even while settlement is pending. A custom root that is not the resolved
Worktrees runtime root never cuts over the host's monitor.

Required native helper callbacks render a complete owner-declared copy inventory
under the existing borrowed installation authority; their prepared
acknowledgement does not claim publication success. The retained Python owner
validates that inventory and publishes it after candidate health, before
selection, using the canonical
[created-file publication custody API](../libs/versioned-runtime/README.md#created-file-publication-custody-python-api).
Helper custody follows actual runtime settlement through monitor and manifest
publication: keep candidate helpers after a real commit, or recover uncontested
outputs when the previous runtime wins. Scoped/global behavior and normalized
PowerShell no-ops remain distinct from deployment-policy opt-in.

The caller-owned monitor seam can return actual passive **and restart**
process handles without releasing its cutover guard. Supplying both guard and
handles transfers settlement responsibility to that lifecycle; older callers
retain their existing asynchronous recovery backstop. Spawn/commit return
values do not prove service readiness or process exit. The ordinary Worktrees
installer opts into resident-owned predecessor retirement: it promotes and
attests the published successor, then finishes without an old drain RPC or a
predecessor-exit wait. The outgoing resident observes supersession and drains
and retires independently; `retirement_pending` is not an exit receipt.
Serving attestation follows the authenticated active route, exact native birth,
runtime prefix/slot and generation, rechecking route and birth after health.
An outgoing discovery lock may lag while that owner drains; it cannot veto a
healthy published successor. Monitor identity and retirement accept both an
owned version directory as the interpreter prefix and its managed `.venv` child. Health keeps the version slot
name; slot retention, serving attestation and retained-helper lookup normalize
only that owned layout, without treating an unrelated external environment as
an installed slot.
The incoming monitor must advertise `status-monitor-async-retirement-v1`,
guarded preparation recovery and a valid receiver generation. A compatible
outgoing peer advertises those contracts and retires independently. Missing
outgoing metadata, a legacy generation or a control timeout does not veto
installation. Native PID/birth qualifies optional predecessor cleanup, not
incoming election. Structural, unchanged route custody remains mandatory for
publication even when outgoing native identity cannot be observed. Before
promotion, the new resident attempts one bounded
`successor-handoff` notice carrying the exact old and selected successor endpoints.
It uses the existing health seam to require the running peer's
`status-monitor-successor-handoff-v1` capability; missing or malformed support
skips only this optional notice. Health lookup and notice share five seconds,
and a lost reply is not replayed under the same successor identity.
The receiver checks both native identities and current routing; observation is
not readiness, drain permission or an installation prerequisite. Independent
ready-successor observation remains the old resident's drain trigger.
Deferring failed outgoing cleanup requires the incoming preparation health's
`status-monitor-retirement-grace-v1` capability. A newer controller restoring
a retained pre-grace successor instead keeps the existing bounded native cleanup
after verified successor publication; asynchronous retirement support alone
does not promise a resident grace loop.
Only after the successor serves, it arms a durable five-minute grace interval.
The deadline is subordinate to the original committed retirement record and
stored separately so legacy residents still read their existing custody schema.
The installer returns without performing or waiting for grace-expiry cleanup.
The existing selected resident reconciles expiry under the same cutover and
route authority, checks its own serving readiness and the exact predecessor
birth again, then attempts native termination and releases only that matching
previous endpoint reservation. Failed cleanup remains explicit while the new generation
stays authoritative; canonical runtime references and dev claims remain with
the existing retirement reconciler until positive native exit and matching
grace-route cleanup. That canonical settlement gate applies to direct installer
callers as well as the resident loop, including exit between reconciliation passes.
If the predecessor exits before the first grace record is armed, the same gate
compare-releases its exact fallback under the observed active selection before
settling custody. A missing active selection or failed route cleanup retains
custody for retry; no grace record or force permission is fabricated.
An unrouted or native-identity-unobservable incumbent defers retirement instead
of refusing the incoming installation. The installation owner preserves exact
older recovery bytes and the route/discovery observations under
`status-monitor-observations/`, with durable canonical references protecting
the retained code. Both cutover locks serialize moving an archived recovery
record out of the active breadcrumb slot; no older attempt is recovered,
cancelled, terminated or reported successful. The resident releases these
references only after positive native exit for every recorded identity.
Missing or unreadable exit evidence keeps retention pending. Malformed routing,
archive I/O failure, a concurrent route change and failed incoming identity or
readiness remain real failures. This fallback does not weaken the incoming
runtime's preparation contract.
Malformed observation envelopes report pending retirement through the existing
resident error path rather than terminating the healthy incoming monitor.
An undecodable non-null archived breadcrumb retains its bytes and code even
after readable route/discovery owners exit: those exits cannot account for
an unknown passive process. Missing archives never hide surviving canonical
observation references. Refusal callbacks compare the validated raw route
snapshot, preserving absent legacy generation fields and null optional metadata.
A previous-only route still requires incoming startup, even without readable
discovery. Its raw `active: null` is preserved through guarded publication;
replacement opts out of eager route healing without changing legacy ZDD defaults.
An unavailable pre-transition reuse probe selects replacement, not installation
failure; post-publication serving attestation remains strict. Observation
retention uses bounded reference groups in the existing atomic reference
transaction, preceded by a durable write-ahead mapping. Interrupted final
archives and reference commits therefore remain recoverable even after the
observations change. The write-ahead record precedes the deletion fence, and
the fence precedes slot inventory capture; a crash before the inventory is
persisted resumes conservatively under that same fence. Recovery captures every
pending inventory and atomically publishes their combined references before
clearing the shared fence. Terminal cleanup intent is durable before reference
release, so a failed archive deletion never re-retains slots that GC has since
removed. The installer restores
archived references before ordinary retirement reservation regardless of whether
outgoing identity is now readable. Resident reconciliation also restores
prepared dev-claim references without granting their release. A qualified
predecessor exiting after observation does not veto unchanged raw-route CAS.
Deferred dev release carries the original exact claim,
including when the outgoing slot cannot be identified. Only the owning
installer's committed outcome grants release, and native exit, current selection
and exact claim ownership remain mandatory at reconciliation.
The existing explicit cold-retirement helper retains its held cutover guard,
authenticated runtime-prefix, native pin and positive-exit checks. Ordinary
replacement does not invoke that helper before incoming startup or require its
outgoing capability classification. Windows native forced cleanup uses a
verified handle and Linux a pidfd. macOS forced termination remains unavailable;
no birth-check-then-raw-PID kill is substituted, and unconfirmed cleanup retains
process/runtime custody without displacing the healthy new generation.
Preparation health binds the responding PID and native birth to the captured
spawned child before publication. The captured birth is rechecked at the
publication boundary; another authenticated listener on the port is not that
child. Route commitment precedes any promotion
callback that can admit work. A failure after that frontier preserves the
possibly admitted successor and remains an explicit failed commit-forward result.
Before changing selectors or releasing installer retention, the owner reserves
the canonical runtime reference first, then persists fsynced birth-identified
retirement intent, including for a compatible resident that holds no runtime
lease. An interruption between these writes leaves discoverable execution
protection, not an unprotected intent or a claim-release grant. Reference
capacity is checked by the canonical publisher before intent is written. Proven precommit
rollback cancels only exact custody, without releasing a deferred dev claim.
Retirement records distinguish prepared, retiring and cancelled intent.
Preparation retains code and demand but cannot release a claim, even if the old
process exits before publication. Only durable publication enables the matching
retirement grant, before promotion can open successor admission. If the installer
exits at that boundary, the selected resident's existing loop completes the
exact birth-identified publication under the cutover lease, enables its grant
and promotes itself. The attributable witness remains until serving readiness
is confirmed; failed completion remains visible and retryable.
Only an explicitly marked asynchronous witness permits resident completion.
An exact selected PID, recorded native birth and port can complete even if the
installer departed before writing `flipped`; unmarked synchronous witnesses
retain their original recovery path. Durable confirmation preserves the
previous route rather than republishing away the fallback. A subsequent
installer rechecks pending witness refusal after acquiring cutover custody,
before reserving retirement or invoking legacy recovery.
The resident also reconciles abandoned prepublication preparation without a
new worker: nonblocking acquisition of the same cutover guard proves no
installer still owns that transition. Cancellation requires no witness and
the original recorded native route, or positive predecessor exit without a
foreign route. It revokes the nongrant, never grants dev-claim release, and
retains live code. A different or unknown owner remains pending. Read-only
inventory refresh cannot erase an earlier cleanup failure; only a successful
cleanup pass clears that pending error.
Marked interruptions are also recoverable under both the Worktrees and shared
cutover guards. The original installer consumes a verified terminal result
directly, rather than rereading a witness already cleared by completion.
An absent or never-published passive candidate permits exact precommit
cancellation; passive disposal rechecks publication under native routing
custody and requires identity-bound exit. A selected candidate's positive exit
permits restoration only while predecessor grants remain uncommitted.
Receiver-bound undrain and serving attestation precede durable cancellation.
The restored precommit witness is persisted before cancellation and preserves
its original owner, so failed cancellation, final recording or removal stays
retryable. Unknown native evidence, foreign routes or irreversible grants do
not authorize rollback.
A positively exited committed successor instead settles commit-forward,
withdrawing only its exact dead route while preserving retiring predecessors
and their accepted work. An exact granted retiree's discovery record is not
an unrouted incumbent for the next installation; uncommitted and unknown
identities retain the original refusal. No new recovery worker is introduced.
The marked committed recovery result can still prove rollback before a
retirement grant: that outcome restores the prior selectors and deployment
manifest, rather than advertising the new selection against an old route.
If conservative pre-flip history cannot establish a safe terminal outcome,
installation fails after a bounded recovery attempt and releases its guards.
The selected candidate, old canonical references, helpers and witness stay
retained; uncertainty neither triggers selector rollback nor publishes a
successful new deployment manifest. Legacy unmarked synchronous recovery
keeps identity-verified predecessor drain, shutdown and native-exit settlement.
An active serving owner does not hide a second live fallback: admission also
requires that fallback's positive exit or exact granted retirement custody.
The installer witness also records its own native birth. Strict native
original-exit observation, rather than PID liveness, recognizes an exited
object with a readable birth or Darwin zombie. Matching live identity keeps
custody; positive original exit or PID reuse permits abandoned recovery,
and observation errors remain unknown. Passive launch carries that exact
attempt to the child, which durably registers its own PID/birth before opening
an endpoint. On Windows/Linux, exact native cancellation of a registered,
never-published child does not require an HTTP listener to have started.
Optional health diagnostics cannot veto that native proof; a positively
published or identity-unknown candidate still refuses cancellation.
Missing-PID cancellation closes startup under the routing lease
before clearing custody, so a delayed child cannot silently survive the gap
between spawn and the installer's first PID write. Same-attempt parent writes
cannot erase an already registered candidate birth. Every parent/child phase
write serializes the whole read/merge/write under the shared routing lock.
Trusted lexical callers already holding that lock borrow it explicitly;
conditional callers retain their shorter lock-acquisition deadline.
On Darwin, passive disposal uses the authenticated `cancel-preparation`
operation only when the actual endpoint advertises
`status-monitor-passive-cancel-v1`. The request binds PID, birth, port,
`started_at` and publication witness; the receiver requires its own still-passive,
never-published identity before closing. A pre-captured kqueue exit reference
confirms completion. Unsupported peers refuse explicitly, with no PID-signaling
fallback. Windows/Linux retain native identity-bound termination of proven
passives. Ordinary successor publication never drains its predecessor.
Cancellation is fsynced before cleanup and revokes the claim grant while keeping
execution protection for any still-live code. Completed retirement is an
idempotent commit outcome, not a missing-record loop.
The elected successor remains needed while
those identities are live or unknown and reconciles them in its existing loop.
When recovery withdraws a dead successor into `previous`, a predecessor can
release its cold-start lease from native exit evidence only for a strictly
newer retained generation. Accepted work and execution references stay held.
Only positive native exit releases references, even when the old birth token
remains readable. Outgoing retirement latches actual successor readiness and
attempts settlement of accepted work, even if the successor later dies. The
selected successor's separate five-minute grace may force native exit before
settlement completes; consumers retain interrupted/unknown outcomes rather than
claiming a clean drain. A dead or unready successor cannot exercise this force
authority. Before the readiness latch, cached reads remain admitted through the published
predecessor while every new write is independently fenced by current route
ownership. Losing writer authority during agenda roster refresh is a handoff,
not a producer failure: cached rows, sequence and any earlier producer error
remain intact. Idle exit is serialized with installation through the existing
cutover lease, rather than racing publication. Route-fenced discovery
renewal prevents a predecessor from rewriting successor metadata; ready
publication is advertised only after the discovery stamp succeeds. A known
failed-but-committed activation settles as an error without indefinitely holding
installation locks for a permanently unready candidate. Dev release similarly retains
the original claim and defers its exact-snapshot release to that resident;
changed claims refuse cleanup, a pending dev-claim release refuses a rebuild, and
duplicate release cannot bypass the original pending claim.
Idle retirement rechecks election, accepted work, demand and pending retirement
inside the acquired cutover custody before closing admission.
If a just-accepted request remains after closure, the resident releases that
idle-exit guard immediately and drains under its own latched retirement, allowing
the next installation to proceed independently. A positively verified successor
birth-token mismatch also releases the cold-start lease; unknown identity does not.
Guarded synchronous
rollback reuses its already-held routing authority for discovery renewal; this
is a private call-chain fact, never an instruction accepted from a wire payload.
Release also refuses other pending dev-code retirement; cancelled attempts do
not prevent a newly authorized release retry. Reconstruction independently
refuses an attributable resident actually executing mutable `dev`, regardless of a
different selector. Immutable hashed generations may coexist under their retained
identities; reselecting the actual retiring generation prevents deferred claim release.
Hashed dev retirement retains the original claim snapshot too. Restoring a hashed
rollback target changes only its expected `selected_generation` field; all other
claim fields must still match before native-exit cleanup can release the claim.
A retry may durably cancel exact prepared dev release under the held cutover,
inventory and publication guards only while the original dev claim and route
still match and no cutover witness exists. Committed grants and foreign claims
remain refusals. Reference cleanup occurs after publication custody is released,
retaining live execution protection without recursively acquiring that lease.
A rebuild or release retry first reconciles positively exited committed or
cancelled residents under cutover custody, then rereads the claim before
applying its inventory gates. Live, unknown, changed and prepared custody
remains protected; cleanup never borrows an outer publication lease.
There is no installer-owned subscription, new cleanup worker, forced unrouted
restart or delayed daemon reaper in this path.
Failed candidate children remain under installer custody, and uncertain durable
publication requires a terminal owner-led recovery
witness, never a missing/corrupt breadcrumb interpreted as success. Selector
publication, monitor transition, and selector settlement share one exception-safe
owning boundary: failures before either selector write, between writes, or after
both writes retain custody through rollback or observed commit-forward, then
rethrow the original failure. A transient rollback-write failure does not release
the generations. Selector recovery accepts the exact prior bytes or the candidate's
native newline spelling, never an unrelated concurrent selection.

The serving monitor's attributable slot is retained even when it differs from
the previous selector. For an uncertain publication, the same owning receiver
can retry recovery under native ZDD transition authority instead of waiting for
another installer blocked by its own guards. Recovery validates its breadcrumb,
actual spawned handle, process start identities, and strict routing state.
It confirms durable publication and successor readiness before
commit-forward, without contacting or waiting for the predecessor, or restores
and verifies the predecessor before retiring a
ready unpublished passive. Unknown evidence, formerly-published unhealthy
candidates, and storage failures retain custody rather than manufacturing a
terminal outcome. Promoted monitor demand uses its existing worktree-status
subscription, renewed under the lifecycle's transition stack until successor
readiness is established. Resident process-retention leases protect live
generations after installation returns; installation does not retain a worker
or background thread to wait for predecessor exit. Windows
exit evidence tests the native process signal, not whether a retained exited
process object can still be opened. These
pieces do not yet constitute complete adoption: dev/release, distinct-generation
repair, generation propagation and process-death/live monitor recovery still require their
own implementation and evidence.

Construction uses the explicitly supplied base interpreter's `venv --copies`
and one retained `uv pip install --link-mode copy` invocation over every frozen
local package, with non-editable private source mappings. It preserves the
caller's configured indexes; it neither fetches unpublished local libraries
from an index nor silently
downgrades to another interpreter. An isolated installed-origin health probe
precedes immutable completion publication. Retention is acquired before
construction ownership is released, so GC cannot discard a ready candidate
waiting for cutover.

Worktrees opts into a process-retention bootstrap before completing a fresh
candidate. The frozen input's stdlib runtime helper and `runtime_launcher.py`
are copied into the unpublished slot's `.runtime-bootstrap/`; reuse never
patches a completed slot. During a Worktree Manager self-update the installed
(older) Manager engine performs that copy, so Manager's candidate construction
callable adds any helper that the older engine did not know from the same
frozen input before it seals its inventory, and Manager's health check
requires the complete helper set. Monitor launch arguments preserve that slot before
Windows direct-base-interpreter conversion. The slot-local launcher runs with
`-I -S -B`, admits attributable completion and acquires the canonical shared
retention lease before `site.main()`, `.pth` files, or application imports.
It verifies the resulting interpreter prefix and retains the lease through the
module's entire lifetime, including after the launching owner dies. A partial
bootstrap refuses launch; an older numbered runtime without any bootstrap
uses the explicit, warned legacy path until a new version is installed.
Pre-3.14 venv prefix initialization is exercised separately from 3.14's early
initialization. Default GC needs no process scan to protect these children.

`retention_custody()` exposes the retained slot and its borrowed kernel
descriptor to owned children; `retention_lease()` remains the compatible
path-only context over that same protocol. `ReadyCandidate.descriptor` is
valid only within the candidate context and must not be closed by its caller.
This keeps read-only health children under actual custody without taking a
construction lease on reuse. Fingerprint framing lives in the existing
colocated source component; the deep-Windows UV command adapter lives in its
existing configuration companion. Canonical synchronization carries those
resources to each independent adopter, without a sibling-runtime or checkout
lookup. Component initialization is serialized and its lock is reinitialized
after fork. The checked-in module-size baseline remains shrink-only rather
than widening ceilings to accommodate these changes.

`installer_engine_process.py` owns bounded child execution. Windows construction
uses the frozen canonical `agent-procutil` strict, non-breakaway Job implementation
by default.
For candidate-backed Windows children, a finite guardian acquires the existing
canonical candidate retention lease before starting the Job. It observes its
caller's liveness pipe and retains that lease until the Job is settled even
after caller death; release of the caller's construction byte lock alone does
not admit destructive cleanup. The supplied runtime root, version and helper
path must form a complete custody context. Child launch and settled-timeout
outcomes retain their existing explicit error classes.
The parent allows the guardian's existing startup grace only until its first
output. Subsequent progress renews the configured child inactivity window,
not the startup-plus-teardown allowance; a blocked output pipe cannot postpone
hang detection by repeatedly borrowing that grace.
When incremental output is requested, `timeout` bounds inactivity, not total
productive execution. An explicitly supplied monotonic `deadline` remains an
absolute cap through launch and settlement; without incremental output the
finite execution timeout still applies. Preparation and native launch retain
their finite startup checks in either mode.
If the parent's quiet window expires first, it closes its liveness pipe and
continues draining the guardian's settled completion before propagating the
timeout, preserving the child's original stdout and stderr channels.
The guardian executes the same bounded, frozen source closure delivered over
stdin, including for whole-operation co-retention; it never reopens a mutable
helper path to obtain control code. Streaming output renews only the quiet
window. An explicit absolute deadline remains a hard bound regardless of
progress, and non-streaming children retain their original wall-clock bound.
The production whole-operation watchdog remains 480 seconds.
The explicit `allow_breakaway` option is reserved for a whole-operation lifecycle
owner that launches durable services, not ordinary constructors. An optional
Windows `retention_scope` lets that same finite guardian co-retain each nested
constructor target before its writers start. Private, create-once request/ack
packets bind the operation nonce, exact root and runtime version; acknowledgement
follows actual canonical lease acquisition. The guardian keeps all registered
leases until its owned Job is verified empty, including when nested guardians
are terminated with that Job. This is retention bookkeeping, never a cutover
guard or a publication-authority ticket.
The scope guardian explicitly leaves the caller's Job so caller-Job teardown
cannot revoke those fences first; unavailable native escape refuses rather than
silently inheriting the unsafe lifetime. Contained tests preserve their existing
escape suppression and qualify the process-death variant separately from the
uncontained caller-Job-close proof. Scope registration time counts against the
child's existing timeout; no operation or production watchdog is enlarged.
POSIX uses an owner-death pipe guardian retaining the construction descriptor,
an unreaped process-group leader and verified process-group teardown. The
canonical POSIX lease releases on final descriptor close, not an explicit
unlock that could revoke a live guardian's inherited custody.
An unavailable teardown attestation is not permission to unwind construction:
the owner logs the failure and keeps its actual kernel custody and frozen
inputs until the Job or process group is verified settled. It then surfaces
the original failure, so a recovered teardown cannot publish the failed
candidate. The guardian does not reap its group leader before confirming
that no live descendant writers remain.

The existing Worktrees monitor cutover API now accepts the owning Python
lifecycle's already-held guard. It validates the exact runtime-root lock and
does not acquire it again or release it on success or failure. The legacy
restart path accepts the candidate interpreter separately from the bootstrap
interpreter. These are integration seams, not evidence that an entrypoint
already holds the repair guard or waits through actual monitor settlement.

Both Worktrees ordinary native entrypoints now call this foundation.
Installation-cell authority,
governance/transaction lock ordering, actual monitor cutover and rollback,
claimed dev/release, distinct-generation repair, generation propagation and
self-contained release materialization remain integration gates. Native
Windows fixture tests exercise real offline uv construction, two-process
coalescing, source-independent installed imports, exact reuse, GC retention,
failed health, timeout and abrupt caller death. Equivalent POSIX execution and
the authorized installed signed-Python deployment lane remains unverified; these
fixtures do not complete the first-adopter or portfolio acceptance gates.

`New-SignedVenv` retains seeded stdlib construction by default. UV-owned
callers can pass `-WithoutPip`: the signed `--copies` path then also uses
`--without-pip`, avoiding an unused `ensurepip` installation. Bridge, Logger,
Vault, Pull Requests, the SSH UV branch and the foundation prerequisite producer
use that option. It does not remove pip from existing slots or change genuine
Python/pip fallback construction. Signature, slot-health and publication checks
remain unchanged.

Logger installs its existing setuptools/PyYAML prerequisites together, then
submits its seven explicit helper roots and plugin root in one retained
transaction. This replaces ten governed UV calls with two without removing
dependencies or weakening build isolation, seasoning or reinstall policy.
The local batch freezes canonical editable development mappings in private
retained metadata and preserves a named reinstall for every root. Either failure
stops before runtime activation; retained healthy construction reuse stays
unchanged.

`agent-codespaces` uses the canonical-reference form for both installers.
Its Connection Owner service, complete explicit local closure, and Windows
signed-Python recovery/venv health probes remain plugin-owned; uv acquisition,
transient retries, and deploy-manifest writing use the shared engine.
Both installers submit the eight helper roots and plugin root in one retained
UV transaction, preserving every named `--reinstall-package` selection or all
nine editable roots. Normal installs freeze editable development mappings in
private retained metadata so they cannot conflict with non-editable direct roots.
UV resolves their dependency order once; a closure failure
still refuses construction. Windows requires UV and omits pip seeding from
its signed-copy venv as well.
PowerShell `stamp` materializes both engine files and all declared local
libraries into the snapshot, rewriting canonical references to snapshot-local
paths before publishing it. POSIX `stamp` retains its owning-payload pointer;
release materialization makes that payload self-contained before staging.

`agent-dispatch` uses the same canonical-reference form. Its PowerShell
snapshots materialize both engine files and all six declared local libraries,
including snapshot-local, non-editable dependency references. Local-checkout
`stamp` uses a content-addressed identity over the complete materialized tree:
unchanged stamps reuse one snapshot, while plugin, engine or library edits
publish a new immutable identity. Direct local builds retain their checkout
paths. The POSIX stamp remains an owning-payload pointer. Dispatch
records the latest same-version local snapshot candidate under the snapshot
lock and rechecks it under the publication lock, so a delayed stamp cannot
overwrite newer content or launchers. The locks remain sequential to avoid
inverting runtime installation's lock order. Dispatch
owns signed-Python validation/recovery, pre/post-build artifact scrubbing,
dependency order, optional MCP-extra fallback, launchers and its complete
coordinator/supervisor lifecycle; only shared acquisition, retry and manifest
mechanics move into the engine.

`agent-index` uses canonical references on `dev` and shared acquisition,
native capture, transient retries and manifest writing. Its versioned CLI,
host-only server sibling and separately provisioned durable embedding venv
all use those shared build mechanics. Signed-Python discovery, signature/venv
health validation, dependency order, Torch/CUDA feeds, engine configuration and
every activation/service lifecycle remain local. Signed results are accepted
only after checking the interpreter's venv prefix and `pyvenv.cfg`; an
unusable result is removed before fallback, even when creation returned zero.
An existing interpreter alone never proves the engine venv reusable.
POSIX likewise executes an isolated interpreter probe and requires a distinct
venv prefix matching the physical venv root before CLI, server or engine reuse
and after creation. A corrupt, base-interpreter, wrong-prefix or failed-probe
runtime is repaired or explicitly rejected. uv interpreter selection remains
unpinned; Windows CLI/server retain signed-first and Python/pip fallback policy,
while the independent embedding engine keeps its uv-first policy.
PowerShell package paths consult only the executable accepted by `Ensure-Uv`;
a rejected but still-discoverable PATH uv is never selected again for packages.
If no validated uv remains, CLI/server/engine package paths use Python/pip.
Native primary CLI environments are base-only for both roles. Host candidates
must provision their slot-owned `[store,server]` sibling, including local base
libraries, and pass dependency/package-origin health before completion and
activation. Hosted commands dispatch to that runtime; missing host dependencies
never silently fall back to the light CLI. A complete service cell or standalone
explicit-source host continues using its already-owned complete runtime.
Index uv acquisition and executable validation use one installation-wide guard
shared by CLI and durable-engine callers. Windows uses the existing mutex
adapter's `Uv` scope; POSIX uses fd7 with the same OS advisory locking and
explicit unlock as its other guards. Acquisition admits for at most 180 seconds
and releases before package/build/publication work. It never waits while owning
build fd8 or publication fd9; a cheap cached-engine check releases its build
guard before any acquisition. The shared canonical engine stays unchanged.
An exception at the optional server repair boundary warns and retains the
primary runtime's fallback, restoring the caller's error preference in `finally`.

PowerShell Index stamps materialize both engine files and every declared local
library (`zdd`, `agent-procutil`, `dropin-registry`), with snapshot-local
non-editable references. The existing ordinal whole-payload hash supplies
content-addressed immutable snapshot identity, including plugin, engine and
library bytes and case-distinct paths. Unchanged stamps reuse identical
snapshots; existing corrupt snapshots fail without replacement. Snapshot
production and marker/launcher publication use sequential locks, with a
same-version candidate recheck before atomic marker publication. A delayed
stamp cannot overwrite a newer candidate's markers or launchers. The same
installation-keyed publication mutex covers runtime preparation's marker
removals, activation, payload/launcher publication, manifests and direct
launcher repair. Runtime freshness is rechecked under that mutex, and activation
plus related payload/launcher writes remain one publication transaction.
Windows attempts a global named mutex so separate logon sessions share the guard.
Only an UnauthorizedAccessException during Global creation permits Local
fallback, with an explicit warning that cross-session serialization is unavailable;
unrelated creation errors propagate. Equivalent trailing-separator paths resolve
to one lock identity, including reentrant Local acquisitions.
Snapshot production releases its separate lock before publication; no
publication holder acquires the snapshot lock. Namespaced cell adapters retain
their independent receipt-lock contract. The POSIX
stamp retains its owning-payload pointer, whose released payload is already
self-contained. Neither stamp provisions the embedding stack.

Direct runtime installation additionally holds a target-venv build lock before
any slot cleanup/repair through package installation, health, activation and
related publication. Its slot path supplies version scope, so different versions
can build independently. The optional server sibling inherits that guard; the
durable engine uses its own target-venv guard. Build admission uses the existing
180-second window, and all returns/failures release in `finally`. Lock order is
build then publication; stamp takes snapshot, releases it, then takes publication,
never a build lock while holding publication. POSIX follows the same target-keyed
build scope using bounded flock admission or bootstrap Python's stdlib
`fcntl.flock` on the same inherited descriptor. Both paths explicitly unlock
before closing the descriptor, so a descendant retaining that open-file
description cannot retain admission after the callback returns. The stable lock
inode is not unlinked or replaced, and legacy PID markers are ignored rather
than reclaimed. These guards do not alter daemon/engine lifecycle.

For Windows Index, a caller that explicitly selects a closed-wheel generation can set `AGENT_INDEX_ALLOW_DOWNGRADE=wheel:<generation>` for that installation process. The installer advertises `install-capability: index-selected-wheel-v1` in `install.ps1`. Only an exact match with the admitted wheel generation overrides version ordering; it does not request repair. The legacy value `1` still selects force and repair.

POSIX publication uses a separate installation-wide advisory descriptor (fd9),
while target/version build admission owns fd8. Invalid-marker preparation and
final freshness checks, activation, payload/launcher writes, stamping and
manifests all enter that publication guard. Nested publication calls reuse the
owning scope without reopening fd9; no publication scope acquires build admission,
and package work stays outside publication.

An original snapshot origin remains provenance, not a required surviving
authoring directory. The supported PowerShell runtime gate and installer
authorization prologue use the validated owning payload for the mandatory
legacy probe when the origin no longer supplies its invocation declaration.
The probe still validates the complete declaration and installation governance;
malformed declarations and denied namespace/legacy authorization remain blocking.

Only a plugin explicitly opted into `tools/sync-installer-engine.py`'s
`ADOPTERS` tuple is expected to carry (and keep in sync) the vendored engine
files; this is a phased rollout, not a blanket requirement for every runtime
plugin yet. `agent-worktrees` carries a standing, permanent exception (it is
the control-plane plugin, by far the largest and most bespoke installer, and
already opts out of the related `versioned_runtime.py` fan-out for the same
specialization reason) — it is not expected to adopt this engine, now or
later.

## Runtime self-reconcile and command glossary (session-start hooks)

Agent Worktrees scopes automatic hook/extension behavior to sessions in an
adopted `projects.yaml` harness anchor or owned Git-linked worktree of its
selected installation. Its passive membership gate precedes policy, lifecycle
and bootstrap fallbacks; global installation or repository classification is
not adoption. Positive association reuse and current-decision semantics are
documented in its [Hooks contract](../plugins/agent-worktrees/README.md#hooks).
This does not restrict explicit management commands or grant update authority.

A Python runtime plugin currently installs a legacy `~/.local/bin/<name>`
management wrapper, but a
`copilot plugin update` refreshes only the cached payload — it does **not**
redeploy the binstub/venv. Without a nudge, the runtime silently lags the payload
until someone re-runs the installer by hand.

Until a plugin has a validated namespaced-active installation, absent/default
installation-mode policy remains legacy and its cheap `stamp` path publishes a
global compatibility wrapper for **every command** declared by
`payload-invocation.json`, not only the primary plugin command. Those wrappers
are backups: agent-facing guidance still uses the attributable payload command
catalog, and multi-command compatibility wrappers should delegate to the owning
payload shims rather than independently selecting a runtime. A namespaced-active
installer suppresses legacy wrapper publication only after the shared
installation-mode resolver proves that actual mode. Transition cleanup
removes only ownership-proven legacy wrappers, preserving unrelated user
commands; a desired flag or environment hint alone is insufficient.

**Runtime reconciliation is owned by explicit setup/update and Worktree Manager —
not `sessionStart` hooks.** Runtime plugins do **not** wire `bootstrap-check`
entries in `hooks.json` `sessionStart`. Explicit `<repo> update`,
`worktree-manager update`, and first-use payload shims own runtime installation
and upgrades while `plugins/*/scripts/install.{ps1,sh}` and `init.{ps1,sh}`
remain intact in repository folders as installer sources.

Explicit `<repo> update` and `worktree-manager update` calls are manual by
default and do not require clearing an automatic-update hold. All automatic
producers pass `--auto`, including Manager pre-launch/resume maintenance and
unattended fleet/self-update sweeps. The existing execution owner retires an
inhibited automatic request with the visible exit-3 no-work outcome before its
installer starts. Manual admission does not inject `--force`, recreate a healthy
runtime, settle an interrupted transaction, or supersede a live installer.
Existing force/repair options and installation-cell scope remain independent.
The [driver contract](../libs/update-driver/README.md) defines persisted
manual/automatic identity and compatible readers.

An independent schedule opt-in does not exempt automatic updates from the hold.
Generated unattended commands and task definitions include `--auto`. During
rollout, quiesce old unmarked producers through their existing owners before
upgrading the receiver, then reconcile their configured schedules with the
automatic marker before re-enabling them. Source publication does not edit
installed schedules or settle an already-running updater.
Legacy launch-maintenance verbs retain their automatic admission semantics
while their updated producers also spell out `--auto`.

Retained standalone compatibility `scripts/bootstrap-check.{ps1,sh}` files
continue to check their vendored `bootstrap-killswitch-guard.{ps1,sh}` against
`~/.copilot-extensions/killSwitches/bootstrap-killswitch.json` for default
(non-namespaced) installations, but are no longer invoked from `hooks.json`
`sessionStart`. Missing-runtime CLI invocations surface an explicit
setup/update diagnostic when self-provisioning is disabled.

## Enforcement

`tools/check-install-contract.py` verifies, per plugin, against its canonical
runtime entrypoint (`install.*` if present, else `init.*`):
- `uv pip install` is used (no package file-copy) — **skipped for
  payload-runtime plugins** (no `pyproject.toml`; see
  [Non-Python plugins](#non-python-plugins-extensions-and-payload-runtimes)),
- no binstub sets `PYTHONPATH=…/lib`,
- no canonical `.ps1` entrypoint launches the `…\Scripts\<name>.exe`
  console-script trampoline ([SAC-safe launchers](#sac-safe-launchers-windows)),
- a `schema_version` 3 manifest with a `source` block is written,
- the source-kind resolver is identical across plugins (per language),
- each Python runtime's `scripts/versioned_runtime.py` is byte-identical to the
  canonical `libs/versioned-runtime/versioned_runtime.py` (edit the canonical and
  run `tools/run-python tools/sync-versioned-runtime.py`; `--check` verifies in CI/pre-push),
- an adopting plugin's `scripts/installer-engine.{ps1,sh}` is byte-identical to
  the canonical `libs/installer-engine/installer-engine.{ps1,sh}`, and no
  unregistered plugin carries a drifted copy (`python
  tools/sync-installer-engine.py --check`, wired into CI's `guards + lint`
  job; see [Shared installer-engine helpers](#shared-installer-engine-helpers-libsinstaller-engine)),
- no Python runtime wires a legacy `bootstrap-check` hook in `hooks.json`
  `sessionStart` (explicit setup/update and Worktree Manager own runtime
  installation; `hooks.json`, when declared, must remain readable JSON),
- every plugin PowerShell script routes persistent User/Machine environment
  access through the shared contained-test adapter; direct access is rejected.
- every plugin's declared `runtimeScope` is one the reconciler accepts, and a
  plugin that ships a runtime installer declares `universal` or `machine-gated`
  (see [Automatic reconciliation at launch](#automatic-reconciliation-at-launch-runtimescope)).

Wire it as a `pre-push` hook (see `tools/hooks/pre-push`, which also runs
`tools/check-no-internal-identifiers.py` — a repo-wide guard that fails the push
if any privately-configured internal identifier leaks into the tree; it no-ops
unless a denylist is configured, see the agent-codespaces README "Local
identifier guard").
## Consolidated first-party core artifact

`bundle/core.json` selects the `core` composition in candidate promotions.
Candidates without that marker retain the existing plugin/standalone artifact
set. The core is an additional schema-5 manifest and ZIP in the existing
`python-artifacts.json` index, identified by `composition:core` and the
marketplace's existing `metadata.version`; it is not a dummy Python package.
The existing immutable publisher and pinned promotion attestation apply.

The canonical project inventory and runtime-root selector live in
`tools/python_project_inventory.py`. Core includes plugin and standalone
runtime roots, their selected extras and all reachable canonical first-party
distributions. Index's service and engine environments remain separate.
Conditional dependencies are retained as declarations, not evaluated on the
build host. One locked toolchain builds each canonical distribution once
through the same wheel-construction path used by individual artifacts.
Standalone setup admission, injected resources and wheel/source checks still
apply to their members.

The manifest binds roots, extras, conditions, dependency edges, canonical
project paths, source/resource hashes and the existing marketplace version.
Promotion independently re-derives that closure before publication and refuses
missing, duplicate, substituted or changed projects. An artifact-mode runtime
profile bound to this manifest must include **every** first-party wheel,
including shared libraries; legacy individual manifests retain their existing
optional-library binding.

The existing CLI can build this artifact explicitly:

```bash
tools/run-python tools/build_python_artifacts.py core --core --out-dir <outside-source-directory>
```

Its existing toolchain-source, seasoning and shared-toolchain options are
unchanged. Core selection executes inside the resolved build-toolchain
environment; the calling interpreter needs no ambient `packaging` installation.
Core construction requires a Python 3.11+ locked build interpreter, whose
standard library supplies the TOML parser; an older selected interpreter is
refused before core selection or child execution. This is the new core
construction tool's floor, not a change to emitted wheel `Requires-Python`,
installer target qualification or the shared toolchain's package set.
Legacy plugin/standalone help and invocation keep their existing requirements.
This artifact contains no third-party wheels and performs no runtime
dependency resolution. It does not publish the separate complete delivery
envelope, approve a runtime profile, enable an installer/updater, remove an
origin qualification or migrate a service.

## Compiler-free daemon-instance artifact construction

The shared `agent-procutil` Linux lifetime owner is standard-library Python,
using existing kernel/libc interfaces without native compilation. Source and
release construction produce a pure Python wheel; governed verification rejects
legacy native members and platform-specific procutil wheels. Ordinary wheel
RECORD, metadata and exact candidate-source checks remain mandatory. There is
no registered compiler build hook or generated-ELF admission exception.
Interpreter selection, filesystem custody and unsupported-facility refusal
are owned by [the process library](../libs/agent-procutil/README.md).

For `installer_instance_reconcile.reconcile_installer_instances(helper_root,
registry_root=...)`, `helper_root` contains the shared `daemon_instances.sh`
and its source-only Python archive (or `daemon_instances.ps1` on Windows). The Python
adapter loads `installer-instance-reconcile.sh` / `.ps1` beside its **own
module**, not from that binding directory. Ship the Python adapter and
its platform wrapper together; a procutil wheel package directory is a valid
native binding root without an installer wrapper copied into it.

Namespaced provisioning uses the same adapter, after its existing context and
governance admission, including healthy reuse. A pending selection record is
not cleanup authority: Index's recovery path must successfully validate and
commit the existing selection transaction before its provision coordinator
reconciles daemon instances. Unknown, refused, or failed recovery does not
invoke cleanup. Status, import, and other read-only paths remain non-mutating.

Source payload assembly publishes the deterministic canonical Python source
archive and shared shell adapters through:

```bash
tools/run-python tools/sync-versioned-runtime.py --only-installer-instances
```

The same command with `--check` audits source bytes and archive custody.
The archive contains `.py` sources only, with no bytecode, native executable or
compiler module; it is checked against the canonical source by the existing
generator. Build/test scratch (`.test-runs`)
is excluded from library payload copies and input fingerprints.
Copy exclusion happens before traversal. Unfiltered build contexts still reject
links inside scratch; excluding a path from fingerprints or a filtered-copy
scan never authorizes an unfiltered copy to follow it.

The on-demand artifact qualification is
`tools/test_native_daemon_artifacts.py::test_real_pure_wheel_and_source_archive_need_only_selected_python`,
with `PROCUTIL_NATIVE_ARTIFACT_ACCEPTANCE=1` in a Linux build environment.
It builds and verifies a pure wheel through the canonical owner, installs it
offline with private publication permissions, exercises package/source entry
points using an explicitly selected interpreter and no Python/compiler command
on PATH, and runs lifecycle/artifact selectors through that installed
interpreter with isolated per-test inventory. It is not part of ordinary
unit-only PR collection. The compiler-absent clean-room scenario separately
qualifies source-only lifetime and installer cleanup. Windows pre-Python
bootstrap remains independently qualified; this Linux subtraction does not
claim its compiler-free migration complete.
