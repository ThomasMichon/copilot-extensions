# Agent Worktrees

Read-only [selected PR populations](docs/pr-population.md) use the existing
native observation credential boundary; inventory and snapshot defaults remain unchanged.

Copilot CLI plugin for worktree-isolated sessions. Every Copilot CLI
session gets its own git worktree -- no branch conflicts, no stale state,
no stepping on parallel sessions.

agent-worktrees is **standalone-first**: enable this plugin, bootstrap the
runtime, and register any git repo you want to manage. You do **not** need a
separate "control harness", agent-bridge, CodeSpaces, containers, or any other
sibling plugin to use local worktree isolation. Those sibling plugins compose
gracefully when installed (extra picker pivots, cross-machine delegation,
CodeSpace/container resolvers), but their absence only disables those features.

The payload command admits its selected completed application interpreter through
prepared-only UV selection before cache-policy queries, readiness probes, ordinary
entry and any boot-trace prune launch. Missing UV/admission support refuses before
application execution without downloading or installing prerequisites. Explicit
setup prepares them; existing context, fallback, first-use and terminal routing
owners remain unchanged.

The handwritten payload gate retains fixed-cause native refusal evidence and
forwards ordinary commands through its optional same-selected-interpreter
command archive. Windows uses the archive's existing bounded report/trace writer;
POSIX automatic reporting remains disabled. Readiness keeps its isolated probe,
cache flags and terminal ownership remain unchanged, and missing evidence support
warns without changing the original command or result. Records exclude command
arguments, stdin and application streams; see
[command evidence](../../libs/process-telemetry/README.md).

Automatic hook handling establishes managed-repository membership before
resident lifecycle priority or shared policy-lock admission. Unmanaged callers
return the existing no-op result without waiting for that lock. Managed callers
retain normal policy evaluation and its bounded unavailable response on contention.

For exclusive cross-machine resources, the [lease reference](skills/worktree/references/leases.md)
documents ordinary acquisition and optional `--released-only` acquisition,
which refuses expired-but-unreleased holders. Existing callers remain unchanged.

Open and Resume preserve the worktree's existing repository and paired plugin
setup; they do not submit software updates or implicitly fast-forward a branch.
Use `sync --paired --worktree-id <id> --json` (or Picker **Sync**) to safely advance both
registered worktree members of a harness/knowledge pair, then prepare local
plugin settings and instructions. Active sessions, local changes, local commits,
unavailable configured remotes, failed fetches and failed fast-forwards block paired plugin preparation without
discarding either checkout's work. Partial Git progress is reported explicitly;
it never authorizes incompatible plugin composition. An anchor pair is not a
writable pair for this operation. New-worktree initial preparation and explicit
machine-wide `update` remain separate.
The optional `resolve --worktree-id <id> --first-launch` handoff retains initial
provisioning for an already-created local worktree without creating it again.
Ordinary Resume remains non-provisioning; older receivers reject the new flag
rather than silently treating that first entry as ordinary Resume.
The optional `--paired` flag preserves the original single-repository CLI
contract; an older engine rejects it before mutating a checkout rather than
silently reporting a selected-repository sync as complete paired preparation.

For optional on-demand retirement of an authenticated displaced control-v1
monitor, use `status-monitor-cleanup capabilities|inspect|apply --json`.
Inspection never creates a token, starts a resident or provisions a runtime.
Apply requires an explicit selected finding (`--request FILE`, or `--request -`
for a bounded stdin batch of at most 16). Current serving generations, ambiguous
publication/recovery, other retention owners and unsettled accepted work remain
protected. Native process pins plus positive exit, not an RPC ACK, settle each
retirement. Windows/Linux expose the native effect; other platforms preserve.
This operation is independent of normal updates. The
[historical cleanup contract](../../docs/patterns/historical-installation-cleanup.md)
explains the finite archive and Manager composition.

For optional committed current-head agenda reads, publication and held updates,
see [the agenda projection contract](docs/worktree-agendas.md). It uses the
existing resident owner without importing planning or UI packages.

For passive selected worktree snapshots, partial observed-change history and
held updates, see [worktree observations](docs/worktree-observations.md).
The optional receiver does not start a host or become a canonical mutation ledger.

For explicit new data-home allocation and passive retained-store discovery,
see [owner-managed worktree data](docs/worktree-data.md). It reuses project-data
ownership without moving active agendas or granting session/resource authority.

The [prepared guarded-anchor map](docs/guarded-anchor-map.md) keeps
cross-repository write evaluation file-only. Managed mutations and preparation
publish caller-specific facts; `refresh-guards --repo <checkout> --json`
refreshes out-of-band changes without a watcher or running-service dependency.
Missing or unusable maps fail open.

Source repositories can veto managed authoring agents without losing source
worktree and contribution operations. See
[repository hosting policy](docs/repository-agent-policy.md) for `expose_agent`,
read-only admission checks, and the allocation/launch distinction.

For optional encrypted PR attribution with an already configured agent-vault
KeePass database, use `identity-vault setup/status/verify` or the
[setting-up-pr-identity skill](skills/setting-up-pr-identity/SKILL.md).
The [local setup flow](docs/identity-vault.md) reuses one shared owner key and
persists only installation-scoped source selection; routine reads remain
cache-only and require no vault unlock.

For centralized PR status/waits and related-repository ADO review, discussion
and policy requirements, see [repository-configured PR observation](docs/pr-observation.md).
Persistent approvals, latest-push approval and human-only completion gates are
reported separately; no consumer-specific watcher is required for those reads.
The same surface provides [built-in publication checks](docs/pr-publication-checks.md)
and [bounded ADO remediation](docs/pr-remediation.md), without casting human
approvals or creating pipeline runs.

For a complete repository-open census and original claim paths across selected
configured cells, use the [one-shot PR sweep](docs/pr-sweep.md). Configuration
inspection is separate from execution, and unavailable cells never become
empty successful inventories. This adds no watcher or deployment.

The [origin-owned worktree allocation provider](docs/worktree-allocation.md)
retains creator responsibility before receiving creation and separates optional
claim acknowledgement from local child admission. It starts no agent.

Resolved machine topology treats native Windows and WSL as independent logical
machines, conventionally `host` and `host-wsl`. The shared machine owner
projects legacy combined entries without editing topology or historical
records. Local configuration resolution uses the actual platform for those
projected entries, so `get machine`, new ownership references, and bridge
registration name the correct logical machine. Explicit execution-space
configuration retains its existing canonical-key/platform mutation gates;
physical association never authorizes access to a sibling's ledger.
Identity probes refuse an invalid explicit registered source rather than
advertising the physical host or another platform's key.

`reconcile-plugins --repo <checkout> --peek` and `--apply` select their own
repository and do not require the caller's current directory to resolve an
adopted project. Both `--repo <checkout>` and `--repo=<checkout>` are accepted.
This keeps detached provisioning from a neutral/HOME directory on the same
front-door route as the already repo-aware handler. Without an explicit repo,
ordinary project resolution remains required; the change does not start
reconciliation or installation merely by resolving the route.

Explicit `--with-payload-refresh` reconciliation preserves the prior
user-global activation choice (absent, disabled or enabled) around native
payload install and update commands. Refreshed inventory, cached payloads and
unrelated settings remain intact. It shares the updater's preservation owner,
including Windows witnessed Job settlement and POSIX unreaped-group
confirmation, followed by root/output settlement. POSIX descendants must remain
in the inherited group; deliberate group/session escape is not covered.
Unverified cleanup retains the original transaction and fences both the second
pass and later participating install/update acquisitions. Only a persisted
positive witness permits interrupted restoration; root exit, drained pipes or
parent death alone do not. Refreshed inventory and unrelated settings survive
recovery. Ordinary reconciliation remains runtime-only and pull-free.

Dependent runtime steps also reject retained payload custody, including a later
runtime-only pass. This fence check is read-only and adds no ordinary-launch
lock or payload pull; existing acquisition custody owns restoration and recovery.

For explicit source acquisition and repository-owned check/apply/final-check,
use [`repos setup`](docs/repository-setup.md). It is plan-only by default,
requires consent before repository code runs, and preserves editing/agent
preferences rather than silently adopting the selected source.

Portable installation-mode probes and selected-context validation run the
selected Python with `-I -S` and explicit UTF-8 output. Their payload-owned
helper uses only the standard library, so repeated probes need neither
site-package initialization nor editable-package path expansion. The helper
still resolves every requested payload, policy, receipt, environment and runtime root independently; this is
not an authority cache or an interpreter choice for runtime construction.
Python versions before 3.14 report their base prefix under `-S`; the probe
does not use that prefix to select installation identity or roots.
An explicit core context for another plugin still receives a fresh validation
before reconciliation ignores it. Windows retains native-helper admission and
the native-only compatibility route, but does not start PowerShell when the
same admitted payload supplies its portable resolver. Both resolver protocols
are decoded as UTF-8; a portable refusal never triggers a native retry or
selection of another authority.

During `update`, engine and registered plugin refresh resume `payload_refresh` after
marketplace authorization, including separately prepared fallback contexts.
Marketplace refresh, inventory browsing, plugin acquisition and their summary
therefore do not extend the auth report's phase or human scope. These timing
boundaries do not change authentication, acquisition or failure semantics.

Read-only update authentication subprocesses allow up to 30 seconds by default,
including Git's nested credential-helper replay. A working helper that takes
longer than five seconds is not itself an authentication failure. Explicit
shorter subprocess deadlines remain supported; `CE_UPDATE_AUTH_HELPER_TIMEOUT_MS`
can shorten the helper allowance, capped at 30 seconds. The outer probe still
owns its entire process tree and terminates it on timeout; this is not a retry,
interactive sign-in, or authentication bypass.

Authentication cleanup consumes the selected repository's existing
agent-machines `git-config` policy; it supplies no helper, account or host
defaults. Ordinary updates only offer a preview when authentication needs
fallback or repair. No policy means `not_configured`, not an invented fix.

```text
agent-worktrees update --auth-report --auth-cleanup --json
agent-worktrees update --auth-report --apply-auth-cleanup <preview-plan-sha> --json
agent-worktrees update --auth-report --revert-auth-cleanup <backup-receipt> --json
agent-worktrees update --auth-report --revert-auth-cleanup <backup-receipt> --apply-auth-cleanup <rollback-plan-sha> --json
```

Apply is a separate explicit operation, never forwarded into an update or a
Manager environment export. The exact current preview digest is mandatory.
Machines owns the strict resource-only transaction, backup and rollback;
Worktrees rechecks source authentication and requests that same owner's rollback
if directly working authentication or a previously available fallback is lost.
Losing direct authentication is still a regression even if a fallback remains.
Failed/unconfirmed mutation or
rollback remains a failure with recovery evidence, not an unchanged result.
Neither path switches accounts, signs in, stores tokens, or provisions a missing
policy runtime. `CE_UPDATE_AUTH=off` or `report-only` blocks cleanup application.
Cleanup selects an explicit `--auth-cwd` first, then the update's selected
repository, then process CWD. Automatic offers and plain authentication reports
show before/after hashes, never Git values that can contain inline helper
credentials. Only the explicit `--auth-cleanup` preview displays the owner's
value diff; that output can contain secrets and is not retained in telemetry.
Large telemetry preview bodies use a bounded hash-checked reference beside the
run's events, preserving the consent digest without enlarging event-line limits.

## How It Works

The public `update` command submits to the shared durable execution driver
before choosing Manager or standalone execution. Default `--wait` observes the
recorded result; `--detach --json` returns an acceptance receipt, and
`--request-status <id> --json` is a read-only query that works without a project.
`--recovery-status` inspects restart-proven settlement availability, and
`--recover-after-restart` settles only old-boot interruptions without replaying
them; neither requires a project.
`--recover-for-repair` explicitly authorizes queue release without historical
cleanup evidence, retaining the failure and reporting authorization separately
from native settlement. It runs no installation; see the
[shared recovery contract](../../libs/update-driver/README.md#explicit-operator-authorized-queue-release)
for its bounded scope and remaining takeover/foundation limitations.
`--no-manager` selects the standalone updater but still queues it.
`--supervised-debug` uses the same exclusive authority under foreground
supervision, never a second installation writer.

The installed global front door probes a configured project controller before
Manager bootstrap. Native installation publishes the existing probe worker and
its finite-process helpers under `~/.agent-worktrees/bin/`, alongside the
runtime resolvers. This keeps controller routing independent of the legacy
`payload-dir` snapshot marker. Payload-local commands retain their own helpers;
older or unconfigured runtimes retain the existing Manager fallback.

Marketplace-backed Source application setup also publishes the canonical PowerShell and
POSIX runtime resolvers from its installed wheel into the installation's `bin/`.
Existing Manager launchers can therefore select the completed application slot
without an earlier native installation. Setup requires both packaged resolvers
before updating either file and preserves project registries and unrelated
commands.

Worktrees installed under `<suite>/apps/agent-worktrees/versions/<version>`
uses its own slot instead of looking up a marketplace payload. The user must
select `new` in `~/.copilot-extensions/install-footprint`; a missing or legacy
selection does not let the app write to the legacy installation instead.
Staging prepares the environment without publishing commands. During setup,
Worktrees reads `<suite>/registry`, uses `<suite>/repos/<project>` for project
state, and publishes registered project commands in the app's `bin/`.
Monitor routing and locks belong to the app root; the rebuildable roster
database is `state/worktrees-current.sqlite3` under that root. These paths
do not migrate legacy records or transfer an active service.

`update --inventory --json` advertises
`project_controller_delegation` version 1 only when the running engine and
its driver belong to the selected installed slot and support a full project
controller's custody-bound engine fallback.
Its isolated runtime phase excludes Manager recovery and local integration.
Its `project_integration` capability reports whether delegated local integration
preserves the project controller's Manager ownership while still reconciling
project commands and applicable terminal profiles. It rechecks the captured
registration and root before profile dispatch and at completion; it does not
serialize registration writers. It does not certify Manager readiness; the
controller remains responsible for that state.
`targeted_payload_install` is true only when the selected engine also carries
the durable activation-preservation owner. A delegated `--phase payloads
--plugin <name>` can then acquire that one selected payload, including a
missing installation, without permanently changing the user's activation.
The caller still owns source admission, child settlement and verification.
This is not evidence that other installed or running update writers are
capable or quiescent, and it does not select an authority.

An operator may pass repeatable `--runtime-backend NAME=CAPABILITY` selections
to a configured project controller. The driver records and forwards each
selection unchanged; Worktrees does not infer a backend or persist profile
settings. Invalid or duplicate names, standalone/phase requests, and a missing
project controller are refused. `runtime_backend_intent` in the delegation
capability reports support by the selected engine, not by the project
controller. A supporting controller places a sibling
`<script>.capabilities.json` beside the selected script:

```json
{"schema":"copilot-extensions.project-update-controller-capabilities","version":1,"capabilities":["project-runtime-backend-intent/v1"]}
```

Worktrees checks that declaration before queuing and again before launch.
Missing or unsupported declarations refuse this option without launching the
controller; ordinary updates remain unchanged. The option bypasses implicit
Manager bootstrap and runtime provisioning, so an unavailable engine is
reported rather than installed. Older engines reject the option.

Runtime installers may execute from a delivered or prepared payload directory.
The collected plan preserves the resolved invoking repository separately in
`COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT` for native and prepared-source
installers, replacing any inherited staging context. Repository-scoped
activation therefore does not depend on the installer's working directory.

The default installation watchdog is **900 seconds** on both native shell
front doors; the updater reserves another 30 seconds for cleanup. An explicit
`AGENT_WORKTREES_INSTALL_DEADLINE_SEC` overrides
`COPILOT_PLUGIN_INSTALL_DEADLINE_SEC`, and neither is overwritten by the default.
Disabling the inner watchdog does not disable the updater's finite safety bound.
A post-installer custody failure includes the native child exit code, but does
not establish settled cleanup or authorize replay of an interrupted request.

### Diagnose one update phase

`update --phase` selects a fixed piece of the existing updater without running
Manager self-update or the other phases. It still uses the same durable queue,
selected installation context, native installer plans, deadlines and custody.
The published shell front doors bypass ordinary repair bootstrap for these
selections. A missing engine is reported as unavailable rather than implicitly
provisioned; use ordinary `update` when repairing the engine itself is intended.
Use repeatable `--plugin NAME` with `payloads`, `preflight` or `runtimes` to
select only those registered plugins:

```text
agent-worktrees update --phase payloads --plugin agent-bridge
agent-worktrees update --phase preflight --plugin agent-bridge
agent-worktrees update --phase runtimes --plugin agent-bridge
agent-worktrees update --phase integration
```

`payloads` acquires only selected payloads; `preflight` validates the selected
runtime plan without executing it; `runtimes` executes that collected plan
against already-installed payloads without downloading other plugins.
`anchors`, `prune` and `integration` independently run their existing local
owners. Anchor/prune phases do not enumerate registered plugins, and local
phases do not eagerly discover unrelated network authentication.
Filtered payload requests prepare authentication only when acquiring their
selected contexts, including when refresh fails; they never fall back to an
unrelated project's marketplace context. Unknown selections refuse before auth
discovery. Engine runtime phases require an installer with targeted-update
support and suppress adopted Manager recovery as well as local integration.

An eligible Bridge runtime reaches its existing installer even when its
deployment receipt is current. That owner reuses completed content and
separately probes/reconciles the serving runtime; slot completion is not
serving-current evidence. A failed Bridge update never falls back to `install`
and hides a refused serving transition. Other runtime quick-skips are unchanged.

A successful selected phase is **partial**, not full-update convergence.
Detached/status JSON includes `phase`, `plugins` and `full_update: false`;
telemetry does not report the whole suite as verified-current. Run ordinary
`update` after diagnosis to qualify the complete Manager/payload/runtime/
integration path. Existing skip and force options retain their normal meaning;
conflicting or ineligible selections refuse rather than silently widening scope.
Phase selection cannot combine with `--target`, `--inventory` or complete
prepared `--runtime-sources` packets; those keep their own update contracts.

Credential-routing helpers use the selected interpreter's base on Windows
with explicit owned code roots, isolated/site-free startup and no bytecode
writes. Simple host authorities do not load account/registry discovery or the
general URL parser; child-process machinery is loaded only for helper replay.
Git requests end at their protocol blank line, without waiting for EOF.
An expired subprocess or unfinished pipe capture never reports status zero.
The [Manager's update reference](../../worktree-manager/README.md#durable-update-execution)
owns the shared request/lifetime contract and its current migration boundary.

Healthy native launches submit one `launch-update automatic --detach` request
to that same owner, then proceed without waiting for acquisition or installers.
The worker acquires updates and runs bootstrap, optional reconciliation and
staged self-installation under the original request's custody. `--no-update`
and `--with-reconcile` independently select that work; equivalent pending
requests coalesce without discarding another project's request. Acceptance is
not maintenance completion; follow the durable request/log for the outcome.
Borrowed execution registers cleanup responsibility with that owner before
mutation. Unconfirmed native cleanup is fatal and retains an interruption fence,
not an ordinary acquisition failure that allows another queued installer.
Worktrees publication refusal leaves independently eligible bootstrap and
reconciliation work available. Known phase failures do not cancel independent
later phases; the aggregate durable outcome remains unsuccessful.

Explicit blocking launch maintenance retains fixed `launch-update bootstrap`,
`launch-update reconcile` and `launch-update staged --status <acquisition-result>`
phases to that owner.
Bootstrap re-plans under custody; staged apply binds the acquisition and payload
fingerprint and reconstructs its installer rather than executing supplied JSON
arguments. Staged `--detach` returns acceptance, not installation success.
`WORKTREE_BLOCKING_INSTALL` preserves blocking recovery through that same
execution owner. Neither mode adds a maintenance queue or installer lock.

On Windows, ordinary and passive status-monitor starts bypass the venv Python
redirector and use the real base **console** interpreter, preserving the venv
prefix and imports through the shared `agent-procutil` environment helper.
The returned process PID therefore identifies the runtime used by health and
route-generation ownership. Existing hidden-console, lifetime, cwd, and
credential-scrubbing controls remain unchanged. A venv whose required base
interpreter is unavailable is refused explicitly rather than launched with
ambiguous PID ownership. This does not change endpoint-driven promotion,
installer failure semantics, singleton ownership, or cleanup of existing pairs.

Completed numbered runtime slots are immutable. An unchanged completed slot
is reused; a same-version payload mismatch is refused before venv or package
mutation, including forced updates. Publish a new version for ordinary changes.
Failed activation quarantines readiness as `.install-complete.failed.json`
without erasing completion evidence. The resolver no longer sees a ready
marker, and subsequent installer admission still refuses rebuilding that slot.
Repair of a broken completed slot requires a distinct, health-checked generation,
not an in-place dependency reinstall into a running CLI/monitor's files.
Both installer entrypoints require successful completion publication before
activation. Missing bootstrap Python, an unavailable input fingerprint, or a
publication refusal stops before selector, last-known-good, monitor, and GC
changes. A successful health probe alone does not authorize activation.

The retained legacy activation wrappers also fail the installer when the
status-monitor transition fails, is refused or remains busy. They retain the
completed slot and installed selectors for recovery; those selectors do not
certify serving convergence. Disabled or absent monitors remain valid no-ops.
This reporting correction does not change the cutover algorithm, add readiness
or predecessor-retirement proof, or replace the current Python lifecycle owner.

Agent Worktrees has three shipped pieces:

- **Plugin payload** (skills, hooks, live-pulse extension) -- loaded by Copilot
  CLI when the plugin is enabled
- **Runtime** (versioned Python CLI) -- manages worktrees, launches sessions,
  handles finalization, and self-provisions on first CLI use when possible
- **Project binstubs** -- one launcher per registered project, plus the global
  `agent-worktrees` CLI

The payload also carries the canonical runtime-admission toolkit for callers
using an independently admitted tooling environment. Its presence does not
approve a profile, authorize installation or activate a runtime.

The existing session command catalog also reports a source-qualified
installation binding. Its legacy owner is published in the existing deploy
manifest; its namespaced owner is the validated active installation receipt.
Old or unattributed installations retain their command but report unresolved
ownership, not invented readiness. See the
[shared binding contract](../../libs/payload-invocation/README.md#source-qualified-command-binding)
for selection/refusal semantics and consumer compatibility.

### Interrupted unattributed lifecycle recovery

A failed legacy install can retain a pending unattributed reservation. If the
same payload subsequently gains marketplace provenance, ordinary update refuses
to silently replace that owner. The selected payload's
`scripts/recover_command_lifecycle.py` provides explicit, metadata-only recovery:

```text
<python> <selected-payload>/scripts/recover_command_lifecycle.py inspect --payload-root <selected-payload> --runtime-root <existing-runtime> --project-root <launch-project>
<python> <selected-payload>/scripts/recover_command_lifecycle.py repair --payload-root <selected-payload> --runtime-root <existing-runtime> --project-root <launch-project> --expected-evidence <inspection.expectedEvidence>
```

Use an existing Python 3 interpreter and absolute paths. Read the inspection's
payload, runtime, environment and source before authorizing repair. Inspection
is read-only and refuses existing publication locks. Repair revalidates the
exact manifest bytes, source and scope under the existing publication lock;
it never borrows a live lease or recovers stale/foreign lock custody.
Missing or foreign provenance, another payload/root/environment, already-bound
ownership, completed or malformed reservations, inherited context from another
marketplace, namespaced policy and managed publication refusals remain protected.

Repair replaces only the exact pending unattributed owner with the verified
source-qualified owner. Other manifest fields and runtime/configuration files
are preserved. The reservation remains **pending**: no command binding,
installation success or runtime readiness is published. Retry the ordinary
authorized update afterward and verify the actual consumer contract. A failed
retry remains incomplete, not automatically recovered.

Use only the recovery helper shipped in the selected payload, not a source
checkout, another payload or an edited installed helper. If it is unavailable,
the repair requires a released payload containing it; do not remove reservation
or lock files or change installation policy to bypass that release boundary.

The installation-owned runtime deployment policy also gates native bootstrap
stamping, legacy lib-copy reconciliation and payload-local first-use
provisioning. These paths use the canonical deployment probe before publication;
first use repeats admission under its existing provision lock. A refusal leaves
the hook's other components and healthy runtime dispatch usable and reports
explicit installation-management recovery. Absent policy retains standalone
behavior through the existing canonical legacy-admission fallback, including an
unattributed payload when that fallback permits it. Preliminary resolution
suppresses durable traces on a miss; healthy dispatch retains its resolver
trace phases. This protects these native entrypoints, not every installer or launcher
publication path. The [canonical deployment policy contract](../../libs/installation-context/README.md)
owns the policy schema and decision semantics.

On Windows, an unprovisioned command honors an existing `payload-dir` selection
and rechecks it under the provision lock. Without a saved selection, a
payload-local command uses its adjacent `scripts\install.ps1` before installed-plugin
discovery, so relocating an intact payload does not require a saved pointer.
Global shims without an adjacent plugin manifest retain installed-plugin discovery.

Cell installers also check before self-staging and runtime-input writes. The
Python lifecycle repeats admission at entry, under the existing genesis/install
locks, on candidate handover and in helper callbacks, including when invoked
directly from a retained runtime. Legacy management requires an authenticated
live lifecycle lease with management/publication purpose. Explicit managed-cell
installation is not yet supported; a context or staging environment flag does
not authorize it. Ordinary standalone cells retain their existing installer
path. Other plugins and launcher-executed plans still need caller integration.

Project launchers are attributable global entry points with ownership receipts
under `~/.agent-worktrees/binstub-receipts/`. Legacy launchers delegate to the
installed user-side `agent-worktrees` command in their resolved local-bin
directory, not a checkout or plugin payload. Cell-scoped launchers retain their
selected payload-local command. Routine
install, update, repair, and reconciliation preserve foreign owners and edited
bytes. Known historical generated launchers migrate automatically when receipt,
installation lineage and exact generated-content checks establish ownership,
including checkout-to-marketplace adoption of the same legacy runtime.
Attributable obsolete or knowledge-only launchers retire through the same
recoverable boundary; unknown unreceipted files and ambiguous relocations still
require deliberate attribution. Windows command names are compared
case-insensitively and edited siblings protect the entire command pair. See
[historical command migration](docs/historical-project-command-migration.md)
for admission and interruption recovery. An operator can explicitly transfer a
registered project command with:

```bash
agent-worktrees reconcile-binstubs --transfer <project>
```

For isolated Python registry and project-launcher operations, `AGENT_HOME`
relocates the legacy registries, `.local/bin` launchers, and
`.agent-worktrees/binstub-receipts` ledger together without changing `HOME` or
`USERPROFILE` for Git/SSH credentials. A validated installation context still
selects its own registry root; cells sharing one harness home still arbitrate
the same launchers and ownership ledger. This does not isolate the native
installers or Windows Terminal profile refresh performed by `register`; use
`register-project-entry` for registry and project-launcher publication only.

Configuration/home discovery, front-door OS routing and Git path comparison
use interpreter platform identity rather than `platform.system()`/`uname`.
These OS-only checks do not require Windows WMI; home overrides, installation
context selection and WSL detection keep their existing precedence.
Front-door Git discovery also uses the shared headless process helper for
windowless callers.

Bare interactive launch distinguishes an absent Manager from a registered
provider whose health check fails. First-run installation guidance remains a
successful onboarding result. A failed registered provider reports its bounded,
credential-redacted startup stderr and returns nonzero when no fallback runs;
it does not imply a stale launcher or promise an unavailable bundled Picker.
An unknown explicit provider selection or an ambiguous registry is also a
failure, not first-run absence. Showing help without launching a fallback
does not turn a failed provider into a successful launch.
Headless projects and invocations without an attached terminal retain their
worktree-list/help behavior.

Unified update performs local command/profile reconciliation once after
runtime reconciliation and anchor synchronization. It binds command repair to
the freshly selected payload rather than an inherited historical snapshot.
An unresolved required command or failed profile repair makes the update
incomplete, not an advisory success. Preserved unrelated foreign inventory
does not authorize overwriting it or make it a target of this installation.
On Windows, profile refresh uses the Manager's narrow `refresh-profiles`
JSON contract rather than entering the plugin installer. It repairs local
integration even when the runtime version is already current. A failed or invalid
response reports the Manager exit code and bounded, credential-redacted startup
stderr instead of hiding the cause behind a JSON parser error.

The plugin installs via the Copilot CLI marketplace. The runtime installs
via init/install scripts (or first-use provisioning from the global binstub)
and provides the `agent-worktrees` CLI and per-project binstubs.

The Windows first-use relay preserves empty stderr lines as whitespace, not
exception type names, while retaining nonempty diagnostics and failure status.

Structured installs capture the payload and canonical development libraries
in one staging tree, preserving their relative dependency paths. Packaged
releases retain their local library copies. Dependency builds use the captured
stage rather than rereading the original checkout; canonical symbolic links and
reparse points are refused rather than retained as external dependencies.

The runtime does not install Textual or the UI rendering stack. Picker and Mux
Companion presentation belongs to the separately installed Worktree Manager,
reached over a process boundary. The small `packaging` dependency is explicit
so reconciliation preserves version ordering and downgrade protection without
relying on UI dependencies.

Manager version-probe failures retain bounded, credential-redacted startup
details on stderr, including resolver, spawn and exhausted-timeout errors.
Terminal controls and URL credentials are removed before bounding; useful
stdout is retained when stderr is empty. Nonprinting separators retain word
boundaries, and incomplete credential-looking URL authorities are masked
conservatively. URL userinfo is masked before separator normalization; bounded
source labels retain the provider and registration prefix. First-run onboarding,
the absent/failed/ready health model, explicit provider selection, real bundled
fallback and child exit status are unchanged. This reporting does not itself
repair a dependency or interpreter-policy failure.

## Background Update Staging

The launch path stages marketplace payload updates separately from runtime
installation. One stage holds an OS lease for its entire download, fingerprint
and completion-publication transaction. Its `updater.lock.guard` file remains
in place after release so concurrent callers always arbitrate the same file;
the kernel releases ownership when the staging process exits or crashes.

The separate `updater.lock` record contains diagnostic PID, process birth and
attempt identity. Age never authorizes taking a live lease. A live legacy
PID-only owner is preserved during migration; malformed ownership metadata and
I/O failures refuse staging explicitly. A contending stage returns
`skipped: locked` without replacing the owner's shared completion result.
Acquisition failures likewise leave shared status untouched; stderr, the
caller's JSON result and its nonzero exit report the failure.
Lock and status records publish atomically, and the picker stops reporting
`checking` once no live owner remains. This is a staging-only lease, not the
installer's slot-admission lock or a machine-wide update-writer protocol.
The standalone session-start hook also recognizes live stages regardless of
age and verifies a recorded process birth identity before deferring its own
reconciliation; it does not load or invoke the stale installed runtime.

## Authoritative Repository Roots

Consumers requiring authoritative repository roots use
`agent-worktrees repos find <name> --registered-only --json`. This read-only
contract returns `registration: ready`, the registered name/class/remote and
current platform's existing local root. Unlike ordinary `repos find`, it never
uses a source-root discovery fallback. Invalid or duplicate registry mappings,
missing registrations and unavailable checkouts are explicit errors. Acquisition
and adoption remain separate owner operations; this read never clones a repo.

For a whole registered inventory, use
[`agent-worktrees repos map --json`](docs/repository-map.md). The existing
resident flattens registry metadata and local-root availability before the
request. One bounded read returns the map without per-repository subprocesses;
unready, stale and unavailable maps are explicit rather than healthy empty
inventories. Point-of-use execution and mutation admission remain separate.

Worktree Manager's [Repositories Configuration section](docs/repositories-configuration.md)
uses the native read/preview/apply CLI to inspect registration, routes, state
binding and tracked pairs. It edits the machine-local future-launch Copilot
login preference and offers separately confirmed remote-checkout acquisition,
local knowledge registration and binding actions. It does not log in, execute
downloaded setup code or launch agents.

The standalone [repository authentication inspection](docs/repository-authentication.md)
separately observes an explicitly configured GitHub account and repository API
access. It does not acquire credentials or certify Git, Copilot, MCP or complete
onboarding readiness.

The standalone [registration/provider preflight](docs/repository-registration-preflight.md)
adds canonical/discovered selection and bounded server default-branch policy
observations. Unknown or inaccessible policy never implies direct publication;
this optional read does not add a gate to local binding.

## Independent Execution Spaces

Native Windows and WSL can register independent execution-space keys without
sharing project registrations, settings or ownership ledgers. Physical-host
grouping never makes distinct registered spaces local to one another. See
[Execution-space identity](docs/config-reference.md#execution-space-identity)
for explicit selection, compatibility and lifecycle fences.
For deliberate historical label normalization, see
[native machine-record repair](docs/machine-record-repair.md). The canonical
report-first doctor scope preserves same-machine alias relationships and requires
independent registration/namespace proof for removed checkouts. Ordinary doctor
fixes never rebind ownership.

## Fresh publication evidence

Each publication captures fresh fetch and complete push URLs under its existing
lock and derives authority from those exact transport destinations. Known remote
transport settings are read in one NUL-framed query, preserving repeated values,
multiline values and valueless settings. This is invocation-local evidence, not
a cache: later publications re-read configuration, and URL pinning, hooks,
ownership, leases and bounded child cleanup remain enforced.

Verified source replays reuse fresh pinned range rows within one decision and
read the corresponding raw commit trees in one ordered probe. Tree evidence
does not replace parent reconstruction, raw author/message comparison, explicit
conflict-continuation proof or the existing upstream-empty-commit checks.

Recovery snapshots resolve their commit refs in one fresh NUL-input probe and
retain local, published and lineage refs in one create-only Git transaction.
A collision or invalid ref leaves the entire transaction unapplied. Subsequent
settlement re-reads the retained refs; retention never grants replay or remote
publication authority. Git versions without NUL-input `cat-file` support use
the compatible newline-input batch only after a usage rejection and only for
CR/LF-free refs, with the same strict commit-row validation. Other Git errors
remain failures. Ref retention uses the implicit stdin transaction supported
by the documented Git 2.15 prerequisite.

## Captured child ownership

Bounded Git publication and static-guidance Git preflights use a headless
captured child on Windows, assigned to a kill-on-close Job before execution.
Job admission failure is explicit; there is no detached fallback. Timeout or
caller exit reaps descendants while preserving captured diagnostics.
Explicit descendant escape is prevented by this bounded Job; durable-service
launchers retain the shared helper's permissive default outside this seam.
POSIX retains its process-group timeout cleanup. This is not a durable-daemon
launch or an interactive terminal.

## Native resume admission

Bridge's exact-head ACP resume uses `resolve --no-resume
--native-resume-session <id>` for the selected existing worktree. The returned
command retains the worktree owner's process-exclusion guard through backend
execution and rechecks native identity, process liveness and pending intent at
the actual invocation boundary. A `finalizing` worktree refuses even before its
cleanup lock is acquired. A live or unknown incumbent refuses; a dry-run
plan is not launch authority. Mux embodiment takes that same per-worktree guard
before creating a new execution leg. Older owners reject the new flag rather
than silently returning an unfenced launch. The caller-facing mode contract is
owned by the [Bridge resume reference](../agent-bridge/skills/agent-bridge/references/cli-commands.md#session-management).

Native mux embodiment additionally holds a per-worktree kernel lifecycle lease
through its final check and mux invocation. Cleanup, managed removal and
finalization take the same lease before their fresh retirement checks and hold
it through removal, including forced removal. This is a provider-first expansion:
launch still retains the repository finalization lock for older retirement
owners, including already-running daemons. Removing that compatibility barrier
requires separately qualified peer support; source publication alone does not
activate different-worktree launch parallelism. The new lease is distinct from
seed/native admission and the Windows mux check/create lease.

Deferred Windows launches serialize the final canonical PowerShell setup argv
through the same one-shot manifest used by mux startup. This preserves literal
drive-qualified arguments and option-leading prompts across `pwsh -File`;
it does not change the selected admission, seed or conversation owner.

### Explicit restart Resume

`embody --worktree-id <exact-id> --restart-request <json> --json` is a separate,
explicit Linux/WSL restart intent, not the ordinary Resume or Bridge acquisition
mode. The bounded typed request binds the original UUID, frozen owner/head/source
revisions, old native PID/birth and old/current environment epochs. The old
process identity must hash to the recorded activation; same-boot, foreign,
changed, ended, live or unknown targets refuse. The only admitted existing
resource is one exact, active, producer-free, nonopaque self-session claim for
the original UUID and this machine/project/worktree, as normal native Start
creates. Launch and explicit acknowledgement share that predicate; neither
releases, reacquires or rewrites the claim. Other, mixed, task or historical
released claims, inbound ownership, dispatch provenance and profile assignment
remain blocked: a read-only task-policy snapshot is not action-time permission.
Custom launch templates and legacy setup launchers are unqualified.

This mode reuses the lifecycle and per-worktree launch-admission fences, with a
strict record-writer lock spanning final validation and mux invocation. The
owner persists a private, bounded `restart-recovery/launch.json` receipt under
that worktree's external tracking state, syncing the file and directories before
launch. It supplies the exact original `--resume=<uuid>` and full `--interactive`
STATUS FIRST restart seed through the existing native launch builder, never a
fresh conversation or post-launch `send-keys`. Other launch intent/argument
overrides, mux-installation opt-ins and staged typed/legacy prompts refuse.

`launch-uncertain` survives a timeout or owner crash and is never automatically
retried; `mux-created` records only a successful mux invocation. Repeating the
same request reads that outcome without another launch, even after native
startup advances the owner revision. A different request cannot overwrite an
unreconciled receipt. There is currently no receipt-clear/retry operation:
uncertainty requires owner reconciliation, not deleting state or guessing that
nothing launched. Neither outcome proves a ready original native process or
seed acknowledgement.

The seed directs the resumed agent to use its attributable session-catalog
command with `embody --worktree-id <exact-id> --restart-ack <request-uuid>
--status-reconciled --json` **after** STATUS FIRST reconciliation. This is an
explicit agent assertion, never a registration hook or Manager-generated ACK.
The owner requires the original UUID's live open hold and exact mux/process
birth, a fresh invoking-process ancestry containing that native source, the
current target boot and unchanged worktree/head identity. The frozen original
activation must remain unambiguous in history; only its ordinary
`inferred:next-start` closure is accepted, not a reasoned intentional exit.
Current holds, pending seeds/handoffs, task/dispatch/profile or opaque claims
refuse. The exact producer-free active self-session claim created by normal
native registration is allowed; it grants no permission for other claims.

A durable version-2 `seed-acknowledged` receipt retains the exact newly observed
source, mux incarnation and owner/activation revisions. It can reconcile
`launch-uncertain` without retrying the launch, and an identical ACK is
idempotent only while the same execution and current policy are still proven.
After acknowledgement, a separately frozen later-boot request may append a new
receipt only for that exact acknowledged execution: the same original UUID,
worktree incarnation/head, source PID/birth/identity and activation, with an
unchanged-or-later owner revision and the preceding target epoch as its source.
Current launch admission is still required. Every prior receipt is retained
unchanged; a reused request UUID with different contents or a repeated boot
refuses. An unacknowledged latest launch always blocks a different request.
History is bounded to 16 receipts and 32 KiB in aggregate, without eviction.
Admission reserves space for the largest valid future ACK and requires room
for owner/activation counters to advance before any native invocation.
Exhaustion refuses, rather than deleting outcomes or launching without ACK room.
There is no clear, destructive supersede or retry operation. `restored` and
`automatic_eligible` remain false: this assertion does not qualify real native
seed delivery, all recovery admission, or platform startup.

Add `--restart-receipt` to read the exact request's receipt without launch
configuration, admission, provisioning or writes, including for a retained
older target boot in the same platform/environment. Historical acknowledgement
is not current liveness or permission to launch again. `not-reserved` means no owner
reservation is present, not permission to launch. `--dry-run` performs a
provisional current-owner check without reservation. Automatic recovery,
startup enrollment and actual native seed-delivery qualification remain
disabled/unresolved; Windows, macOS and container restart intents refuse.

## Static instruction preparation

Startup copies every declared instruction unchanged in process, after applicable
worktree allocation and complete paired-plugin composition. The outer launchers
defer resolve-time copies and run
`knowledge compose-plugins --prepare-projections` after maintenance, before
starting Copilot. No packaged projection engine or authoring plugin is required.
Resolve deferral uses a call-scoped environment hint, not a new mandatory
argument, so an older runtime can still reach the launcher's update barrier.
Direct CLI resolve calls retain preparation by default.
The Manager's initial resolve also defers when it will hand off to those
launchers. Direct consumers and explicit or persisted AHP sessions still
prepare immediately. Final preparation targets the selected launch checkout,
including knowledge-side launches, unless an explicit harness path was supplied.
Generated instructions live under the ignored
`.github/instructions/agent-worktrees-generated/` namespace; tracked and staged
paths are protected before any batch copy or cleanup.
Inputs must be regular files; a FIFO or other nonregular input fails before it
can block the in-process publisher. On POSIX, foreground Git preflights retain
the Manager's owned group. An operation timeout exits that preparation so the
outer owner reaps remaining descendants before the launcher can continue.
Bounded backup workers keep independent process-group ownership.

Failed paired allocation or composition retains a small pending marker in this
worktree's existing Git-administrative guidance metadata. Both the final preflight and hook
backup refuse partial publication until successful paired composition clears
that marker. Explicit no-pair creation does not set it. Existing worktree
identities and checked-in guidance remain usable; pair repair is separate from
static copying.

Successful preparation is generation-bound and reused across create/resume,
Bridge and SessionStart while settings, payload identity/inputs, generated
outputs and Git protection evidence remain current. Unchanged reads do not
rebuild or copy the set. An unavailable payload yields an explicit partial
result while safe independent sources are copied; unresolved old outputs and
reviewed fallback remain, and no complete-readiness receipt is issued.
Partial ownership history also prevents a valid provider from overwriting an
unresolved provider's existing slot. Proven healthy slots remain updateable;
unknown legacy slots wait for a complete preparation rather than being guessed.
SessionStart queues a bounded backup only when current preparation is absent.
Its late completion is surfaced once through the next post-tool hook:
refreshed files require restart/new context for discovery, not an assertion
that the running model admitted them. Idle sessions are not awakened and no
automatic restart or runtime update is introduced. See
`docs/patterns/worktree-scoped-dynamic-guidance.md` in the source repository.

## PowerShell post-tool hook

The legacy-context PowerShell `postToolUse` hook contacts an already-running
resident monitor inside its existing shell, without launching Python or the
CLI on success. It uses the monitor's authenticated loopback JSON-line
transport, not HTTP. An unavailable resident falls back to the deployed
Python advisory evaluator without resending the request. Explicit installation
cells retain the existing validated Python client; Bash, pre-tool safety,
session-start reconciliation and its single-flight owner are unchanged.

This removes a child process, not the shell the hook host itself creates.

The Python advisory fallback shares its status helper and matching tracking
lookup between disposition and binding reminders within one callback. Distinct
`cwd`/`workingDirectory` inputs retain separate lookups; later callbacks
observe tracking again. Empty results can hide resolver failures and are
retried, not retained. Reminder counters, cooldowns and late-guidance notices
remain independent; this introduces no persistent memo or service startup.

## Same-Machine AHP Sessions

Same-machine Agent Host Protocol (AHP) session ownership now lives in the
standalone **Worktree Manager**, not in agent-worktrees. Agent-worktrees keeps
only the provider-neutral `execution-leg` record and the finalize/cleanup
barriers that refuse a live or unknown externally owned session.

The Worktree Manager Picker is the only path that can establish a **new** AHP
session. A bare/direct `agent-worktrees` launch can still resume an **existing**
persisted AHP execution leg and hard-bind Copilot to that session, but if no
active AHP leg already exists it falls back to an ordinary direct/mux launch
and warns that new AHP sessions must be created through Worktree Manager.
See the [Configuration Reference](docs/config-reference.md#same-machine-ahp-sessions)
and [CLI Reference](docs/cli-reference.md#session-lifecycle).

## Balanced Profile Assignment

Native conversation Resume, including recovery and restart Resume, leaves
model selection to Copilot's saved conversation. Worktrees does not convert
machine-wide `model` or `effortLevel` defaults into CLI overrides on that path.
This preserves Fusion's routing/tier separately from named-model reasoning
effort. Explicit launch arguments still win. New conversations retain default
injection, and context, permissions and other launch preferences are unchanged.

Agent-worktrees can optionally assign eligible new interactive session
generations from a user-owned pool of existing `copilot_profiles` using a
balanced shuffled bag. The feature is off by default. Once the policy is valid,
explicit `--profile` selection remains authoritative; recovery, ACP/bridge,
system/delegated, and base-repo launches remain outside assignment. Invalid
armed user configuration fails before any worktree mutation even on those
excluded launch paths. An excluded launch, unassigned older session, replay
whose saved profile is unavailable, or optional assignment-state failure keeps
the concrete ordinary default/manual profile the launch path already selected.

Assignments are persisted before launch, reused by launch retries, bound to the
actual Copilot session id at registration, and replayed on ordinary resume.
Handoff cutover successors draw a new generation only while the policy is
armed. See the
[Configuration Reference](docs/config-reference.md#balanced-profile-assignment--profile_assignment)
for the trust boundary, generic example, supported lanes, one-shot private
token handling, and graceful fallback behavior.

## Status Bar at a Glance

Every worktree session runs inside a multiplexer (psmux on Windows, tmux on
Linux/WSL) with a status bar that reads the worktree's identity and git
disposition **live, per pane** -- the `#()` jobs run in each pane's own
directory, so a split or second window reports its own worktree, not the
session's.

**Left segment** (`status-context`) -- who and where you are:

```
 anomalous-potato  [ win ]  test-chamber:8e45
```

- **Machine** -- the registered execution-space name (black). Historical
  hostnames are resolved using the worktree's recorded platform, so native
  and guest labels remain distinct without renaming worktrees or changing
  their ownership.
- **Environment** -- platform as a color-coded badge keyed on OS type
  (win = blue, wsl = purple, linux = orange), so a Windows pane and a WSL
  pane are distinguishable at a glance
- **Repo : id4** -- repo name plus the worktree id's last 4 hex (bold), so
  you always know which of several parallel worktrees a pane belongs to

**Right segment** (`status-segment`) -- what state the work is in:

| Block | Meaning |
|-------|---------|
| `DIRTY` (red) | Uncommitted changes in the working tree |
| `WIP` (amber) | Clean; committed work not yet on the default branch |
| `FINAL` (green) | Clean; work landed / fast-forwardable upstream |
| `CONVO N💬` (teal) | No commits, but the session held *N* conversation turns -- real work that an `UNUSED` label would hide |
| `UNUSED` (grey) | No commits **and** no conversation since the fork point |
| `ORPHAN` (magenta) | No merge base with upstream |

The state is classified content-aware (squash-merged work reads `FINAL`, not
`WIP`) and is annotated with a `↑ahead`/`↓behind` sync tag. The `CONVO` state
draws on the same turn-count detection that keeps `cleanup` from reaping a
worktree whose session held conversation but no commits -- so an
idle-*looking* tree that actually holds work is never mistaken for unused.

See the [CLI Reference](docs/cli-reference.md#status-bar-segment-tmux--psmux)
for the full state table and flags.

On Linux/WSL the bar is applied **per tmux session** by the launcher --
neither agent-worktrees nor Worktree Manager deploys, overwrites, or deletes
your global `~/.tmux.conf`. Server-global tuning that can't be session-scoped
(keystroke passthrough, `escape-time`) is an **opt-in** `apply-mux-keybinds.sh`
you run yourself; it persists a clearly-marked managed block in `~/.tmux.conf`
(so it survives restarts) and applies to any running server. (Windows/psmux
works the same way: per-session `session-options.ps1` + opt-in
`apply-mux-keybinds.ps1`; neither system owns `~/.psmux.conf`.) See the CLI
Reference's *Per-session, not global* note for details.

## PR Attribution & Codenames

Every worktree is assigned a random, public-safe **codename** at creation,
and `create-pr` embeds it in a hidden PR marker by default
(codename-attribution-by-default) -- a public repo can't publish raw
machine/worktree/session identifiers, but a codename gives the PR's author,
or any maintainer who didn't write it, a way to trace a stalled or
unfamiliar PR back to its source worktree: `resolve --codename <name>` or
`embody --codename <name>`, resolved locally first and then via an automated
cross-machine SSH scan that fails closed on a remote match (reports the
machine, never launches remotely). See the
[Architecture doc's PR Attribution & Codenames section](docs/architecture.md#pr-attribution--codenames)
for the mechanism and threat-model tradeoff, and the `worktree` skill's
`references/pr-attribution.md` for the consumer-facing how-to.

## Getting Started

See [Getting Started](docs/getting-started.md) for the minimal standalone path:
install, runtime bootstrap, project registration, and first launch. Then use
the [CLI Reference](docs/cli-reference.md) for headless/scripted commands and
the skills below for in-session guidance.

## Docs

| Document | Description |
|----------|-------------|
| [Getting Started](docs/getting-started.md) | Install, adopt a repo, launch sessions |
| [The Worktree Picker](docs/picker.md) | The interactive launcher — screen anatomy, navigation, resume/create/clean/sync, launch-time freshness |
| [Multiplexed Sessions](docs/mux.md) | Why sessions run in tmux/psmux — persistence, detach/rejoin, and muxed-vs-programmatic launch |
| [Worktree Lifecycle & Change Management](docs/worktree-lifecycle.md) | The full landing flow — states, direct-push and PR mode, held/follow-up and serial-vs-parallel PRs |
| [Cross-Repo Setup](docs/cross-repo-project-setup.md) | Which of repo class, agent exposure, and project registration to set for a given cross-repo need — decision table + traps (e.g. `expose_agent` without `--repo-dir` is a no-op; registering a `reference` repo silently reclassifies it to `worktree`) |
| [Architecture](docs/architecture.md) | Plugin/runtime layers, installed layout, session lifecycle, PR attribution & codenames |
| [CLI Reference](docs/cli-reference.md) | Commands, installer actions, config format |

## Validation

Bound external knowledge repositories are synthesized into related reads without
committing their names to topology. Their canonical role/local locus is
read-only discovery; the emitted pair policy never authorizes anchor writes,
standalone knowledge-agent allocation or cleanup. Existing relationship
metadata keeps its original policy provenance. See
[related repos](skills/agent-worktrees-related/SKILL.md) for collision,
canonical-registration and older-provider behavior. Pair retrofit and actual
write/finalization lifecycle remain separate native-owner operations.

Fresh-machine install/bootstrap behavior is covered by the repo's clean-room
rig. The
[`agent-worktrees-solo`](../../tools/clean-room/scenarios/agent-worktrees-solo)
scenario installs **only** agent-worktrees, verifies first-use runtime
provisioning and the versioned runtime slot, then round-trips register → create
→ finalize. Run or extend that scenario for installer, bootstrap, or
standalone-behavior changes.

## Skills

| Skill | Description |
|-------|-------------|
| [worktree](skills/worktree/SKILL.md) | Worktree lifecycle -- creation, finalization, cleanup, safety rules |
| [finalizing-worktrees](skills/finalizing-worktrees/SKILL.md) | Focused closeout entrypoint; completion/disposition versus physical removal |
| [cleaning-worktrees](skills/cleaning-worktrees/SKILL.md) | Explicit cleanup-pass entrypoint; retained children, history and owner-qualified removal |
| [git-collaboration](skills/git-collaboration/SKILL.md) | Pull-forward and shared feature-branch git primitives |
| [service-lifecycle](skills/service-lifecycle/SKILL.md) | Service installer patterns -- deploy, update, status |
| [copilot-extensions-setup](skills/copilot-extensions-setup/SKILL.md) | Bootstrap agent-worktrees and optional sibling plugins |
| [agent-worktrees-wsl-provision](skills/agent-worktrees-wsl-provision/SKILL.md) | Provision the current project in WSL |
| [agent-worktrees-repos](skills/agent-worktrees-repos/SKILL.md) | Repos registry -- known repos and source roots |
| [agent-worktrees-related](skills/agent-worktrees-related/SKILL.md) | Directional related-repo index and locus/delegation plan |
| [resolving-state-home](skills/resolving-state-home/SKILL.md) | Native stateless-harness state routing and paired knowledge-worktree resolution |
| [repairing-worktrees](skills/repairing-worktrees/SKILL.md) | Diagnose/repair worktree+session health via `doctor` |
| [create-setup-script](skills/create-setup-script/SKILL.md) | Generate repo-specific session setup scripts |
| [working-cross-repo](skills/working-cross-repo/SKILL.md) | Good-citizen workflow for work in another registered repo |
| [tracing-claimant-graphs](skills/tracing-claimant-graphs/SKILL.md) | Trace resource claims back to their owning worktree |
| [setting-up-pr-identity](skills/setting-up-pr-identity/SKILL.md) | Set up and verify a shared vault-backed PR identity key |

## Hooks

Global plugin availability is not project adoption. Automatic hooks and the
live-pulse/resident extension first establish that the event's session and
working directory belong to an anchor or Git-linked worktree of a harness in
the selected installation's `projects.yaml`. A `repos.yaml` entry or management
class alone never activates them. Unknown/unmanaged sessions remain inert,
including native and compatibility paths; explicit management CLI operations
and on-demand skills remain available.

The passive `scripts/managed_session.py` owner reads the project/repository
registries, adopted-project ownership configuration and bounded Git metadata,
without invoking Git, a service or an installer. Positively established session/workspace associations are
cached under the selected registry's `cache/managed-sessions/`. When the exact
native session folder is available, a positive association is also published
under its `agent-worktrees/managed-session.json`; warm admission checks that
scoped record before traversing Git metadata. Folder presence alone is not
admission: controller-only, unrelated-workspace and invalidated records remain
inert or use the existing passive fallback. Registry and
Git-ownership inputs invalidate reuse; the extension also checks these inputs
before pulse, nudge or resident-policy effects. Membership is a reusable fact,
not a cached tool permission: admitted events still evaluate current policy.
The inputs include failed Git probes, the adopted anchor's shared metadata and
explicit-cell namespace/payload ownership, so reuse notices repairs and
revocation. The stdlib-only registry reader ignores optional metadata, including
inline and block-style tag lists. It follows mapping indentation and preserves
quoted ownership paths, including trailing comments and literal hash characters.
The existing Windows entry also reuses a complete
[original-owner prepared cell observation](docs/worktree-observations.md#prepared-installation-cell-membership),
checking current context/payload, all original input witnesses and bounded
validated receipt/manifest content without launching the admission interpreter.
Cold, incomplete and incompatible observations retain the original resolver;
this is not a complete shell-only cell-hook transition.
Platform selection shares the runtime's
kernel/container-aware classifier rather than inherited WSL environment labels.
Persistent reuse is also scoped to that execution platform. Explicit per-project
machine anchor configuration precedes the registry fallback; namespaced project
state uses the runtime's canonical identity and receipt validation. Conditional
fragment locations that cannot be established before activation remain unknown
and inert rather than being guessed. Configuration and fragment-directory
changes invalidate reuse.
Registry fallback selects only that platform's path, and unquoted YAML null
anchors clear to the fallback just like JSON null. Deprecated `projects.yaml`
anchor values never supply ownership when the canonical registry path is absent.
The standalone readers are generated with `python tools/sync-execution-platform.py`;
`--check` audits their canonical source delivery.
Read-only native runtime discovery works without PATH Python. Candidate
interpreters run admission with isolated, no-site imports; the owning payload's
canonical validator accepts explicit-cell ownership before policy or lifecycle
effects. SDK cold discovery shares those native owners, while warm callbacks
reuse current dependencies without another child.
Native dictionary JSON decoding keeps empty or case-distinct keys in unrelated
event data from suppressing membership extraction.
Missing admission helpers cannot activate a legacy bootstrap fallback.
SessionStart also establishes admission before selecting an older runtime client
when the selected payload client is unavailable.
Fresh payload/runtime installation and a new session are needed to adopt this
behavior; an already-loaded older extension is not retroactively changed.

| Hook | Trigger | What it does |
|------|---------|--------------|
| `preToolUse` | Managed-session write/shell tool calls | Runs statelessness, cross-repo, and anchor-write guards from the selected payload/runtime |
| `postToolUse` | Managed-session write/shell tool results | Delivers disposition/binding advisories and invalidates affected resident observations |
| `sessionStart` | Managed-session start | Emits worktree/account/machine context, reload guidance, runtime bootstrap hints, repo-plugin provisioning, project hooks, session registration, anchor hygiene, and provision checks |
| `sessionEnd` | Managed-session end | Uses original source evidence to close the matching activation, not a replacement; legacy unqualified records retain their prior behavior. Ending an interval does not conclude the resumable session |

### Tool hook scope

Both tool hooks declare a `matcher` naming exactly the guards' write and shell
tools (`create`, `edit`, `apply_patch`, ..., `bash`, `powershell`, ...). The
host full-matches it against each tool name before starting the hook, so
read-only and coordination tools (`view`, `grep`, `glob`, `sql`, `read_bash`,
`read_agent`, `task`, ...) start no shell, Python or monitor round-trip. A
plugin test keeps the matcher equal to the guards' tool sets, so no policy
decision or mutation invalidation is lost. Advisory signals change fidelity:

- The disposition nudge's call counter counts write/shell calls only, so
  `AGENT_WORKTREES_NUDGE_CALLS` is a write/shell call budget.
- The time threshold, the late-guidance notice and the binding reminder are
  delivered at the next write/shell call instead of the next tool call.
- Read-only stretches no longer renew the resident monitor's idle grace; an
  idle-exited monitor restarts on the next demand.
- Contextual-installation diagnostics appear on write/shell calls only.

The opt-in resident pre-tool and post-tool implementations register through
the SDK, which does not apply the command-hook matcher. Both resident
callbacks return immediately for tools outside the same matched set (pre-tool
only while the attested guard sources are current).

The standalone hook client disables bytecode writes before loading its first
payload helper, including when session admission returns no-op. Importing the
client into an existing runtime preserves that runtime's cache policy. Runtime
child cache selection, hook decisions, budgets and source qualification are
unchanged; cold hook reads do not modify or reseal the installed payload.

The existing guard family accepts legacy single-call events and native
`toolCalls[]` batches under one composed deadline. Direct-write classification
recognizes structured edit paths and freeform `apply_patch` add, update, delete
and move directives; edited content and quoted path data do not become targets.
The current command owner evaluates batches before selecting a legacy monitor
transport, so an older healthy monitor cannot silently accept an unknown batch.
Legacy single-call transport remains unchanged.
These are cooperative first-write reminders, not exhaustive interception of
arbitrary process writes or a security boundary.

Cross-repository evaluation reads the caller-scoped
[prepared guard map](docs/guarded-anchor-map.md), without topology discovery or
a CLI lookup on the tool path. Its supplemental repository postures support
read-only, isolated-worktree and required-elevation reminders alongside the
existing delegation rule. An unavailable supplemental posture is reported as
partial, not used to erase independently confirmed delegated roots. Current
policy switches and scoped, expiring break-glass grants remain live on every
decision; a grant for one target never exempts another target in the same call.
Mixed modes compose by priority: a warning or ask for one target cannot hide a
denial for another. Every guard reads grants from the same selected registry.

Session registration defaults to the hook's 1.5-second request budget with
zero daemon boot-wait. Explicit `bind-session` selects the existing normal
tracking-write request budget of 8 seconds instead; deregistration is unchanged.
This selects the caller's acknowledgement budget, not new execution authority
or a retry policy. A sent request may still commit after the client times out:
post-send uncertainty remains ambiguous and must not trigger a direct retry.
Receiving-side authorization, version-3 registration and lifecycle-source
qualification remain required.

Native Linux/WSL lifecycle hooks capture bounded original ancestor PID/birth and
boot/environment metadata before contacting the resident monitor. Registration
qualifies an opaque activation source only when that original process actually
holds the exact conversation's `inuse.<pid>.hold` inode. It does not infer source
identity from the current head, a PID-shaped pathname, or the resident daemon's
environment. Unsupported or inaccessible source evidence remains unconfirmed.

Reasoned End observations match that source in the existing canonical activation
history. A delayed historical End cannot end a replacement interval, release its
self-session claim, stop its fsmonitor, or capture its title. Missing or ambiguous
source cannot retire a qualified interval. Repeated logical activations in one
physical CLI with the same native UUID are deliberately unconfirmed; the ambiguity
survives history pruning. Each session separately retains at most 256 discarded
physical-source identities. A discarded superseded source cannot register again,
and discarded sources never regain End or lifecycle-qualification authority.
Exceeding that safety budget sets a persistent saturation fence: further
registration and source-bound closure are refused rather than forgetting history.
Stale saves cannot remove these fences. Duplicate old Start delivery cannot reactivate an ended
claim. A hook cannot reactivate its ended physical source without a usable event
timestamp; uncertain replay is refused before claim acquisition. Duplicate End
observations do not capture a workspace title. Both lifecycle writes require the version-3 owner verb, including legacy
requests, so an older resident cannot silently discard the new fields.
Current source-bound End returns its exact activation source and ordinal. Title
persistence revalidates that receipt against the latest ended activation under
the record lock, so a same-UUID replacement cannot receive a stale End's title.
Source-aware hook transport still delegates source-less End to the version-3
writer: legacy cleanup remains supported, while any source-bound history is
protected under the same record lock. No source proof or qualified exit reason
is invented for legacy records. A source-changing bind also advances lifecycle
revision when its handoff token was already linked, preserving replacement
history against stale saves.
PID-only catalog reconciliation can fill process metadata but cannot replace or
reopen a source-bound activation. Its matching End still closes the current
interval and releases that interval's claim and filesystem monitor.

Warm source-aware hooks require `session-start-source-v1` or
`session-end-source-v1` in the selected resident's rendezvous **before** sending
any mutating packet, as well as acknowledgement in its response. An older Linux
resident
uses the current source-aware CLI fallback; its explicit flag is rejected by
older runtimes, and source-aware Start never downgrades to old startup scripts.
Original Start bindings come only from the transported hook environment, not the
resident's inherited environment. No End path runs the terminal attachment
probe. Windows native End remains visibly unqualified; a missing new warm-hook
capability does not introduce a new console helper or fallback spawn.
End transports only the original scoped project/worktree/session binding
variables alongside native source metadata, not an environment dump. A warm
bare Resume therefore targets its bound record even when cwd is outside it and
the same UUID appears in several records.

The shell, PowerShell and Python installers deploy both lifecycle transport and
the canonical stdlib source-capture helper beside the installed hook client.
That client uses its sibling helper outside the payload layout, without
requiring the runtime package on its import path.

`session-role --hosting-evidence --worktree-id <exact-id> --json` is read-only.
An optional explicit `--session-id <native-uuid>` asks for that conversation's
bounded activation lifecycle in the same owner read, even when it is no longer
the hosted head. This mode never substitutes the ambient session ID. Hosting and
lifecycle observations do not authorize automatic restart recovery.

`session-role --restart-check <expected-json> --json` compares one exact frozen
identity with current worktree/head/activation and cold-session evidence.
For a single active task claim, it requests opt-in current policy from the
registered claim provider, using only `dispatch-local-task:` or
`dispatch-central-task:` references. The returned task must match the exact
machine/worktree, project lane and original native UUID, with a positive current
generation and no terminal/suspended/held/steered/waiting state. Matching task
snapshots appear in optional `task_policies`; they are not launch capabilities.
Legacy/default task refs, opaque or unmatched dispatch provenance, other/mixed/
released/producer claims, inbound ownership and bound/profile-assigned worktrees
remain unqualified. Missing/old providers refuse without default-writer guesses,
self-provisioning or legacy retries. The check never changes task/head state,
reserves a launch or grants automatic restoration.
Unknown persisted claim states still count as active for existing conservative
finality checks, but carry `metadata_opaque: true` through full/public projections
and later saves. Malformed claim collections/items retain conservative opaque
placeholders rather than becoming an empty ledger. Neither can qualify for
restart inspection.

The additive [own-worker Dispatch closeout provider](docs/dispatch-worker-closeout.md)
can finalize the actual native caller's own allocator-created worktree through
normal finalization gates. It retains the checkout and live runner, refuses
paired/shared/follow-up custody, and does not release or requeue a Dispatch
task. Ordinary worker migration and coordinator-authoritative closeout remain
separate integration work.

`session-role --restart-survivor <request-json> --json` is a separate, explicit
read-only observation of the original conversation's current hosting. It uses
the full frozen restart request, not an ambient session ID. A positive snapshot
requires the same current head, worktree incarnation and path; retained,
unambiguous original activation history without an intentional End; a newer
activation and owner revision; and a live native process that owns the exact
hold and mux incarnation in the current target epoch. Changed owner/epoch,
missing holds, stale source identity, pending seeds, task/mixed/inbound claims
and recorded profile assignments refuse. The canonical original self-session
claim may remain unchanged. Attachment count is not eligibility.

The version-1 `native-restart-survivor` response is current evidence only,
separate from retained launch receipts. `survivor_confirmed` never implies
adoption, STATUS FIRST reconciliation or seed pickup: `reuse_authorized`,
`launch_authorized`, `seed_acknowledged`, `restored` and `automatic_eligible`
remain false. It neither writes state nor attaches, types a seed, launches,
reserves or retries. A negative or unavailable observation is likewise not
permission to launch.

The bundled live-pulse extension writes `substatus.json` beside Copilot session
state so the picker can show live intent/rest state. It is passive; durable
worktree disposition still comes only from `agent-worktrees status`.

## Platforms

| Platform | Installer | Terminal integration |
|----------|-----------|---------------------|
| Windows | `install.ps1` | Windows Terminal fragments, psmux |
| Linux/WSL | `install.sh` | tmux, Tabby profiles |
| macOS | `install.sh` (POSIX path; reported as `linux` internally) | tmux where available |

## Explicit runtime repair and development

Ordinary `install`, `provision`, and `update` construct a numbered runtime once,
reuse exact healthy content, or refuse drift. `-Force` / `--force` reconciles
configuration; it never authorizes rewriting a completed numbered slot.

On Windows, explicit native construction joins the suite execution driver's
live custody before taking legacy or namespaced publication locks. A cold
explicit invocation submits its fixed installer operation to that same finite
driver; it does not install from a daemon-launch fallback. The source driver
uses the declared dependency closure and Python 3.11+; no sibling runtime is
required. Live authentication and publication tickets remain inherited, never
journaled. The internal Python construction/settlement APIs require that owner.
Foreground installer diagnostics replay on stderr without translating native
line endings twice. Participant inspection retains its separate JSON stdout.

A retained, completed numbered candidate adopts its finite, user-scoped
on-demand launch broker before helper publication, Manager recovery or monitor
activation. Unsupported registration fails explicitly without elevation.
Application rollback does not roll back that independently retained broker
action. Mutable `dev` slots never become broker actions. Contained tests do not
register Tasks, and the ordinary daemon-launch default remains unchanged pending
the separate consumer and lifetime qualification gates.

Both native installers also expose `repair`, `dev`, and `dev-release`:

```powershell
.\scripts\install.ps1 repair -InstallDir <runtime-root>
.\scripts\install.ps1 dev -InstallDir <runtime-root> -Owner <worktree-root>
.\scripts\install.ps1 dev-release -InstallDir <runtime-root> -Owner <worktree-root>
```

```bash
bash scripts/install.sh repair --install-dir <runtime-root>
bash scripts/install.sh dev --install-dir <runtime-root> --owner <worktree-root>
bash scripts/install.sh dev-release --install-dir <runtime-root> --owner <worktree-root>
```

Repair leaves the old slot untouched and constructs a distinct health-gated
generation of the package version. A single Python owner acquires the existing
cutover guard before choosing that generation and keeps it through construction,
promotion, and actual monitor retirement or recovery. A private, frozen control
environment supplies installed lifecycle code even when the old runtime cannot
start; it is not a selected deployment or a second lock protocol.

On Windows installations, a completed, independently healthy runtime
with the installed mode-owner ABI can instead supply that control interpreter.
Its canonical retention lease is acquired before health/ABI verification and
remains held through the owning process family. Package-version equality is not
the compatibility check. Repair never uses the generation being repaired as its
control; release considers the claim's original restore target. No installed
control or an unavailable/incompatible ABI uses the private bootstrap, while malformed
completion evidence, storage errors and failed health remain explicit refusals.
Legacy Windows and namespaced Windows entrypoints use the same retained-control
admission. POSIX entrypoints retain the private control bootstrap.

The bounded Windows guardian co-retains each target before nested constructor
writers start and releases those leases only after its whole owned Job settles.
This prevents an enclosing Job's teardown from revoking a nested guardian's
only candidate fence early. The scope uses private, per-operation registration
packets backed by the actual canonical leases, not borrowed cutover authority.
Packet readers share Windows rename/delete access without bypassing file
permissions. A request withdrawn before the guardian reads it is cancellation;
other storage failures still refuse registration.
Only explicitly requested durable daemons may break away; constructor Jobs
remain strict by default and contained tests still suppress daemon escape.
The production context-child watchdog remains 480 seconds.

An ordinary update discovers completed generations of the requested package,
preferring the selected or last-known-good generation with matching frozen
content. It retains and health-checks that build without rebuilding or
restamping it. Repair suffixes distinguish runtime identities, not package
releases: an older repaired slot never outranks a later package release during
first-run discovery.

Dev is explicit and claim-gated. Its inputs must belong to the claiming
worktree; an omitted owner is resolved from the source checkout's Git root.
In a namespaced installation, that worktree is distinct from the stable
authorized payload named by `COPILOT_PLUGIN_STAGED_FROM` and its installation
receipt. Owner containment and build provenance describe the actual inputs;
the authorized payload still supplies installation governance. The installed
control build carries the frozen source evidence into candidate construction,
without rereading or attributing the build to that authorization payload.
Its source-hash pin avoids duplicate initial scans of that snapshot. Retained
source bytes are still validated before construction, and either reuse path
rechecks actual source content rather than trusting the pin alone.
Native helper publication uses that pin for its plan baseline while retaining
the callback's full content checks and the parent's before/after publication
checks; no callback or source-binding validation is skipped.
`BUILD_INFO['source']` retains the input-worktree path; the saved deployment
footprint's `path` names the authorized payload. They need not be the same.
Each changed source graph builds an immutable
`versions/dev-<source-sha256>` environment from a frozen, non-editable snapshot
of the whole local dependency graph. An exact healthy target is reused without
writing its environment. Compatible retained Windows control avoids a second
control construction; cold, incompatible and other-platform paths still use the
temporary bootstrap.
Edits become visible only through another immutable generation on the next
`dev` invocation, and installed preparation never writes generated provenance
into the worktree. Another owner's claim refuses with exit code 2;
configuration force is not a takeover.

Release probes and restores the original immutable target before relinquishing
the claim. Failed construction or restoration leaves the claim available for
diagnosis and an explicit retry; do not delete a held lock or hot-patch a numbered
runtime. Structured installation contexts use the same commands with their
validated root and receipt, never a fallback legacy root.

The deployed CLI also exposes `agent-worktrees dev-status --json` and
`agent-worktrees dev-release --owner <worktree-root> --json`. The explicit
owner may name a worktree that no longer exists; with no `--owner`, release
uses the caller's Git root. These commands use lifecycle code and validators
frozen into the installed slot, not the owner's checkout or today's installer
scripts. Namespaced release still requires its authorized installed payload and
receipt. There is no force-takeover option. Release checks the original target's
own frozen-origin receipt when present, without comparing its dependencies to
the newer dev build; a failed probe keeps both the claim and the selected dev
runtime intact. Older targets without that receipt retain legacy health behavior.

Deployment manifests are published by the retained Python owner under the same
cutover/governance authority. `source.version` is the package version;
`runtime_slot` and `runtime_generation` identify the actual installed build.
Source path, commit, branch, dirty state, and payload fingerprint come from that
build's frozen provenance, including after `dev-release`, not from the checkout
that happens to run the release command. Legacy builds without a saved footprint
report unknown fingerprint evidence rather than attributing today's payload to
an older deployment. Monitor lock/health evidence and self-supersession checks
also compare build generations, so reusing the `dev` path cannot hide an old
process behind an equal interpreter prefix.

Read-only runtime diagnostics use the live monitor's PID/start-time-verified
lock and startup-cached package/build identity, including the selected
installation-cell root. An equal package version with a different build UUID
is reported as serving-build drift, not as an up-to-date repaired/dev process
and not as a reason to reinstall that package. Restart from the selected runtime;
missing legacy generation evidence remains unknown.

Installation-cell governance waits use the caller's bounded installer wait
budget, not the directory-lock helper's short initialization grace period.
The installer keeps authority checks and lock ownership in the sibling
`runtime_install_governance.py` module, retained with the installed bootstrap.
On Windows, temporary frozen package inputs use the OS temporary directory:
`CreateProcess` cannot start a build backend with an overlong working directory,
even when long file paths are enabled. The installed slot stays in its authorized
root. Its immutable `.runtime-input-origins.json` records each local package's
exact frozen origin, allowing installed-health reuse after the temporary input
workspace has been removed. Missing legacy receipts retain the older
installation-local frozen-origin check; malformed or conflicting evidence
requires explicit repair. Long interpreter paths are launched with an explicit
application path, not inferred from the command-line token.

### Emergency pre-tool relief

The default installation supports `agent-machines pretool-killswitch on
"<reason>"`, `status --json` and `off`. This explicitly pauses suite-owned
preToolUse workflow guards, not native Copilot permissions or other hook events.
For scope, hot-session delivery, installation-cell isolation and rollback, see
[`libs/bootstrap-killswitch/README.md`](../../libs/bootstrap-killswitch/README.md#emergency-pre-tool-workflow-guard-switch).
The control is inactive until explicitly enabled; a deployed release alone does
not activate it.


### Pre-tool implementation selection

`AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION=command` is the default. Exact
`resident` selects the experimental SDK pre-tool implementation; command entries
yield only after a successful resident callback publishes a session-scoped,
live-process handover proof. Without that proof they evaluate normally, including
when the extension never loads or its process exits. The host and all extension/command children must
inherit the same launch-time value. Setting only
`AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON` does not register a second hook.
Resident mode uses the owning installation's current or last-known-good slot
interpreter unless that variable names one explicitly; unavailable policy
construction returns bounded recovery context without a fabricated permission
decision and leaves the command path active. Confirmed protected violations
retain their deny/ask outcomes. No live settings are changed. The proof is not
an atomic per-event transfer or a check of the SDK transport; keep command mode until
matched complete-path measurements demonstrate a gain and the host's lifecycle
is qualified. See the [resident pre-tool contract](docs/architecture.md#opt-in-resident-pre-tool-pilot)
for selection, conservative failure behavior and lifetime limitations.

On Windows, resident mode sends each matched event that needs no caller-only
context to the running status monitor, with the same request and guard
evaluation as the Windows command hook, instead of starting the Python policy.
Any unavailable, refused, partial (boundary) or truncated evaluation falls back
to the Python policy for that event, so no guard decision is relaxed. The
monitor evaluates only when the guard sources it loaded match the caller's, so a
monitor still running after a plugin update falls back too. POSIX keeps the
Python policy.

ACP and other hosts without a qualified extension registration/lifecycle keep
`command` mode. Do not export `resident` as a machine-wide default: the ENV value
selects a qualified session launch, not a feature-detection or failover mechanism.
ACP command-hook compatibility and measured whole-path gains remain transition
gates, not inferred benefits of moving code into an extension.

### Post-tool implementation selection

`AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION=command` is the default. Exact
`resident` (with no `COPILOT_EXTENSIONS_CONTEXT`) makes the extension send each
matched post-tool event straight to the running status monitor over its existing
hook transport. Both command wrappers, the cached PowerShell entry and
`hook_client.py postToolUse` yield only with the same live-process handover proof,
checked against the input's session. The host still starts
the matched command entry's shell, because a hook file cannot skip an entry
conditionally, but a proven entry exits before loading its policy script or Python. This
removes the post-tool script, interpreter and IPC client work from each matched
write/shell call. Accounting, target invalidation,
disposition and agenda nudges, and the binding reminder are computed by the same
monitor code as the command path. Any other value is reported and keeps the
command hook. A prepared installation context also keeps the command hook,
because the extension cannot verify that context's resident.

When the resident is unreachable, refuses the request or exceeds the 500 ms
budget, Windows reports the condition once per reason and does not replay the
call, matching the command hook's no-replay rule after a possibly delivered send.
POSIX runs the same local advisory fallback as the command hook, within one
two-second deadline shared with the request. A slower fallback is terminated
(escalating to SIGKILL) and reaped before the call returns, the overrun is
reported, and the call returns no advisory. Like resident
pre-tool, this needs the extension to load in the session. ACP and other hosts
without extension hooks keep `command`, and the value is set for a qualified
session launch rather than exported machine-wide. See the
[resident post-tool contract](docs/architecture.md#opt-in-resident-post-tool-path).

## Read-only state-root request API

`agent_worktrees.state_root_request.resolve()` returns the existing `StateRoot`
result using normal cwd/project discovery, layered configuration and state-root
semantics. It is intended for a bounded read in an already selected owning
runtime; it neither provisions a runtime nor changes installation admission.
Project discovery starts fresh for each call and restores its caller's
in-process project selection afterward, including on failure.

Inside that one synchronous request, coupled-registry and project-state reads
reuse one canonically validated installation binding. The owner freshly
revalidates the binding before returning the result. Routing changes or changed
source, namespace, receipt or generation evidence reject the request. The value
is discarded on success or failure; ordinary registry readers outside this API
retain their existing fresh-validation behavior. There is no persistent or
process-wide authority cache.
Authority failures raise `StateRootRequestRefused`; configuration-read failures
retain their normal error behavior. The snapshot adapter maps an authority
refusal separately from an unavailable older API.

The SSH snapshot consumer uses this API instead of independently composing the
same reads and repeatedly validating an identical binding. Its existing
dispatch validation, descendant ownership and five-second aggregate optional
read deadline are unchanged. An older optional runtime without this API is
unavailable, never silently replaced by another runtime or installation cell.

Focused controls live in `tests/test_state_root_request.py`; the actual
namespaced native consumer is exercised by agent-ssh's
`tests/test_snapshot_runtime.py`.
