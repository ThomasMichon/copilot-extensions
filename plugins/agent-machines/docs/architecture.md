# agent-machines architecture

This document records how `agent-machines` works today. Broader prescriptions
live in the repo-root patterns:

- [`install-vs-adopt-boundary`](../../../docs/patterns/install-vs-adopt-boundary.md)
- [`config-schema-migration`](../../../docs/patterns/config-schema-migration.md)
- [`runtime-self-provisioning`](../../../docs/patterns/runtime-self-provisioning.md)

## Runtime provisioning

`hooks.json` registers a `sessionStart` command that runs
`scripts/bootstrap-check.ps1` or `scripts/bootstrap-check.sh` from the installed
plugin payload. The hook reconciles the **runtime**, not machine state:

- no deploy manifest: run `scripts/init.* stamp` to place a self-provisioning
  `agent-machines` binstub on PATH;
- manifest present and version current: exit quickly;
- manifest present but payload version changed: launch `scripts/init.*` in the
  background.

The installers build a versioned venv under `~/.agent-machines/versions/<version>`
and publish the active runtime with `current-version` plus version-pinned
binstubs. Windows uses no junction; POSIX also maintains a `.venv` symlink for
runtime-facing paths. The binstub self-provisions on first use when a stamp has
deferred the venv build.

## Discovery and standalone behavior

The required-context dispatcher records native entry refusals through the
packaged fixed-cause evidence owner. Ordinary module forwarding (including
configuration-only invocation) optionally uses the payload-local command-evidence
archive on the same admitted interpreter. Missing evidence assets preserve the
original dispatch. Health collection and readiness retain their separate isolated
entries and options; configuration and health never gain first-use provisioning.
Windows automatic entry traces and error reports use the existing writer; POSIX
automatic reporting remains disabled. Local diagnostic metadata is not evidence
of machine-state application or backend acceptance.

Discovery is implemented in `src\agent_machines\discover.py`:

1. Adopted project roots come from `~/.agent-worktrees/projects.yaml`.
2. Their paths are resolved from `~/.agent-worktrees/repos.yaml`.
3. For projects whose committed config declares `stateless` or
   `requires_external_state_root`, the project-local `knowledge_repo` binding
   (falling back to machine-global config) adds that canonically registered
   repository as a required supplemental source. Independently adopted duplicates are collapsed
   case-insensitively under the registry's canonical name; an unresolved active
   binding is an error rather than an empty package set.
   Canonical registration may resolve through an explicit platform path or the
   registry's declared source root; filesystem discovery without a registry
   entry is not accepted.
4. Each repo contributes `*.yaml` / `*.yml` files from the canonical
   `.copilot-extensions/agent-machines/all/` plus
   `.copilot-extensions/agent-machines/machines/<machine>/`; package gates
   then apply as an additional filter.
5. `user_scoped_packages()` additionally, always, scans the home-relative
   `user_package_root()` (`~/.agent-machines/config/`, same `all/`/
   `machines/<machine>/` shape) and folds any matching packages into the
   result as a synthetic `DiscoveredRepo` named `USER_SCOPE_NAME` (`"user"`).
   This source requires no registry, adoption, or repository at all -- it is
   the standalone fallback for a machine with no bound knowledge/control repo,
   and is scanned unconditionally (not only when the registries are absent),
   so a repo-adopted machine can still layer a purely local, unversioned
   override on top.

If the registries are missing or unreadable, discovery still additionally
scans the user-scoped source (step 5), so it need not return an empty set even
with `agent-worktrees` entirely absent; the CLI still runs either way.
`repo_enables_agent_machines()` annotates whether the repo has an
enabled `agent-machines` plugin, but `discover()` does not require enablement
unless called with `require_enable=True`; the user-scoped source is always
reported `enabled=True` since it has no per-repo plugin-activation concept of
its own.

Machine-directory and gate matching are case-insensitive. Files in `all/` and
the matching machine directory are independent complete packages and must carry
unique package names; the engine does not cross-file merge them. Partial
overrides stay in the existing package-local `per-machine` block.

The machine directory key is the canonical key from a matching adopted
repository `machines.yaml` entry. The raw `platform.node()` host name (Windows
`%COMPUTERNAME%`) resolves through the entry key, `hostname`, `alias`, and
`display_name`; that accepted identity set applies to package, module, resource,
overlay, and directory gates. Ambiguous matches fail before package loading.
When no topology matches, the raw host remains the standalone identity.

The canonical repo root is `.copilot-extensions/agent-machines/`. Legacy
`.agent-machines/` is read only when that newer root is absent. This makes
migration atomic per repo and prevents duplicate settings, resources, or module
executions. Discovery never reads the retired `.github/machine-state/`
directory; `doctor` reports it as an error and `migrate` moves it. A
marketplace-specific overlay may
live under
`.copilot-extensions/agent-machines/marketplaces/<marketplace-id>/`.

`src\agent_machines\layout.py` owns layout diagnosis and migration.
`agent-machines doctor` inspects canonical, legacy and retired locations without
activating modules; `agent-machines migrate --repo ...` is dry-run by default
and moves legacy or retired YAML byte-for-byte into the canonical root. Its preflight rejects mixed
layouts, unknown entries, invalid manifests, and destination collisions before
writing. Apply rolls back completed moves if a later filesystem operation
fails. It never guesses machine scoping from package gates.

## Automatic-update ownership primitive

`agent_machines.automatic_update_ownership` provides an optional policy reader
and an unacquired shared `zdd.cutover_lock.CutoverLock`. Linux fleet scheduler
registration now refuses a policy that blocks legacy scheduling; existing
update execution and shared-transaction wiring remain separate work.
Reading a policy never enrolls, retires or updates anything.
There is no dependency on an installed or running Manager.

The policy is `automatic-updates.json` under `WORKTREE_MANAGER_ROOT`, or
`.worktree-manager` under an explicitly supplied home, `USERPROFILE`, or the
current home, in that order. Both root forms expand `~`. Its exact version-1 fields are `schema`
(`copilot-extensions.automatic-updates`), integer `version` (`1`), `owner`
(`manager`, `external`, `disabled`), nonempty `provenance`, boolean
`user_disabled`, integer `interval_seconds` (300–86400), nullable `project` and
nullable `external_controller`. Manager ownership requires a nonempty project;
external ownership requires a nonempty controller, which must otherwise be null.
An explicit user disable cannot name an enabled owner. Unknown, missing,
duplicate, malformed or unreadable fields/files are refused, not treated as an
absent policy. A dangling policy link or ancestor is also refused; absence
beneath a valid linked root preserves standalone interpretation. A disabled policy's
refusal applies only to automatic requests, not explicit updates.
The `hands_off_suite` observation describes legacy dispatch ownership, not
permission for an individual manual request; `refusal(automatic=...)` owns that decision.

Consumers can acquire the transaction guard beneath that same policy root at
`automatic-updates/update-transaction/zdd-cutover.lock`. Constructing it performs
no filesystem writes; acquisition uses ZDD's existing exclusive OS lock.
This primitive alone neither establishes an active owner nor qualifies a
scheduler handoff or an installed update.

## Historical fleet definition recognition

`agent_machines.legacy_fleet_definitions` renders the historical direct-Manager
fleet action, with and without the `legacy-agent-machines` automatic-trigger
marker, and the deployed `update --auto` form. These historical forms remain
recognized independently of the current scheduled-action renderer, so changing
that renderer does not lose ownership recognition for an outgoing definition.
It retains both Linux service-body forms (with and without the explicit
PATH environment) and Windows command-line quoting. The addressed home is
explicit; no command is resolved on PATH or executed. Windows executable paths
and `cmd.exe` names compare case-insensitively; subcommands, options and trigger
marker values retain their exact case.

The classifier recognizes an action, not full scheduler ownership or inactivity.
On Linux it requires exactly one `ExecStart=` line; a matching action in a
foreign service body is still only action recognition. The Linux lifecycle below
uses the complete-body recognizer alongside manager, activity and file guards.
Windows lifecycle integration remains separate. This classifier itself
registers, updates and removes nothing.

## Linux unit-file proofs

`agent_machines.scheduler_retirement.LinuxUnitProof` captures regular unit-file
contents and filesystem identities, including explicit absence. Capture and
verification do not create files. Explicit `write()` and `remove()` calls first
verify the complete captured set; writes check the opened descriptor before
truncation, and creation is exclusive. Opens are nonblocking where supported,
and opened files must still be regular with the expected identity before reads.
Writes encode text before opening; successful creation immediately records a
mutation, and descriptors close even if stream setup fails.
Successful mutations update the proof.
A later verification refusal reports `RetirementPartialMutation` once file
mutation has begun, rather than claiming no earlier effects.

These are stale-input checks for a caller-serialized lifecycle operation, not
an atomic filesystem transaction or a scheduler ownership/inactivity proof.
Callers still own exclusive lifecycle serialization, admission, recovery and
ordinary I/O failures. The Linux lifecycle below uses these proofs; new files
are created with mode `0600`. Importing the module does not query systemd,
remove units or change update ownership. Windows retirement guards remain
separate integration work.

`query_unit_activity()` is an unwired, explicit read-only helper for service and
timer activity. Its caller supplies the runner; it issues one bounded
`systemctl --user show` query and rejects incomplete, duplicate, malformed or
unknown state evidence. A present-but-empty native `Job=` means no queued job;
missing `Job` and empty process identifiers still refuse. Service observations
include `MainPID`, `ControlPID` and `ControlGroup`; jobs, processes, retained
cgroups and active lifecycle states are never classified as inactive.
Both service and timer queries require an observed `NeedDaemonReload=yes/no`;
unknown/missing hints refuse, and the flag is retained independently of absence
and process activity. The reload hint can reflect timestamps or manager-wide
unit-file changes; it is not proof of the effective loaded definition.
`systemctl show` can load a named unit while
querying it, so this helper cannot establish non-loading absence or authorize
Linux retirement.
This helper does not inspect cgroup population, so even an empty retained
cgroup conservatively prevents inactivity proof. A nonzero not-found result
is accepted only with complete, consistent absence evidence.
Fragment and drop-in paths are preserved for later definition checks, not
treated as proof of ownership. No scheduler entrypoint calls this helper yet,
and querying activity does not authorize retirement or change update ownership.

`systemd_manager_reader.read_manager_units()` separately performs exact,
non-loading `GetUnit` calls through the Linux-only `dbus-fast` dependency.
Only a matching `NoSuchUnit` error from the addressed unique manager owner
produces `UnloadedUnit(name)`; denial, unavailable manager/transport and malformed
replies refuse. `LoadedUnit` retains the queried name and returned object path,
not effective definition or inactivity evidence. The observation records the
explicit bus path, bus ID, manager owner/PID/account and typed `UnitPath` array,
preserving spaces and search order. Changed owner or search path refuses.
One shared deadline includes connection, authentication, Hello, queries and
disconnect settlement; no helper process, enumeration, unit-property read,
`LoadUnit` or shell command is used. The caller still owns endpoint/search-root
policy, lifecycle serialization and fresh mutation-time checks. Linux scheduler
queries now use this reader; lifecycle operations use its same-connection
internal boundary. Isolated-systemd qualification remains separate work.

`systemd_referenced_reader.read_referenced_manager_definitions()` is a separate,
explicitly effectful API: `RefUnit` may load an initially absent or disappeared
unit. It never substitutes for the non-loading reader or unloaded preflight.
One dedicated connection references all addressed units before reading their
complete `Unit` and `Service`/`Timer` property dictionaries. Exact `Id` and
`LoadState=loaded` are required; returned D-Bus signatures and nested values
are retained in immutable snapshots. Initial loaded/unloaded observations,
manager identity and search scope remain attributable, and a changed manager
owner or search path discards the result.

Success requires explicit reverse-order `UnrefUnit` replies and disconnect
settlement. Failure, timeout or cancellation disconnects the dedicated
connection, whose references are tracked by systemd against that connection.
The existing shared deadline covers the entire sequence, including cleanup;
there is no unbounded asynchronous unref in a cancellation handler.
References prevent garbage collection, not concurrent reload or mutation.
The released result is not a lease, complete owned-definition recognition,
inactivity proof or retirement admission. The standalone API has no entrypoint
caller. Its internal reader also supports retaining already addressed references
on the lifecycle's dedicated connection, without acquiring duplicate references
across rebuilds. The lifecycle supplies effect authority, serialization,
definition recognition, activity checks and mutation-time protection.
Neither API vetoes incoming installation readiness.
Private-bus controls exercise the real transport, not native systemd semantics
or installed-manager acceptance.

`systemd_reload_reader.reload_and_read_manager_definitions()` is a separate,
explicit global configuration effect followed by the same referenced-property
observation. It reloads the entire selected manager, including generators, not
just the named units; it is not a restart/re-exec or a read-only preflight.
One dedicated connection subscribes to the pinned unique manager's `Reloading`
signal by installing its bus match and validating `Manager.Subscribe` before
submitting `Reload`; a match alone does not enable systemd API-bus broadcasts.
Disconnect releases the manager-tracked subscription. A denied, malformed,
stalled or cancelled subscription never submits `Reload`.
A successful method reply alone is
insufficient: systemd 255 can acknowledge a reload whose rebuild failed.
At least one complete `true`/`false` cycle must be observed, with no malformed,
nested or unfinished cycle. Signals carry no transaction ID, so another
completed cycle within the caller-guarded interval can satisfy that condition.
Manager identity/search scope must remain unchanged before any post-reload
reference. One shared deadline includes observation, loading/references and
disconnect settlement; no operation retries. Errors and cancellation retain
whether a reload may already have been submitted, including cleanup failures.

The standalone API remains separate from the lifecycle's same-connection
internal calls. Its caller must own the global effect and guard canonical
files/search paths for the entire interval, alongside lifecycle serialization,
activity/lock admission and fresh mutation-time protection. The result is a
released point-in-time observation, not a lease or complete stored-definition
binding: runtime-aware getters can remain overridden after reload. Native
qualification remains open. The lifecycle below supplies the file binding and
fresh effect guards; incoming-readiness callers remain unchanged.

`linux_scheduler_binding.reload_and_bind_linux_definitions()` composes that
effect with canonical file/search-scope checks for a batch of complete service/
timer pairs. It captures exact supported renderer bodies, then verifies them
again immediately before the single global reload and after the referenced
read. Partial pairs refuse before reload; they remain supported only by the
separate unloaded preflight. Shadow fragments, type/name/dash-prefix drop-ins
and dependency directories are unsupported in every manager search root.
Links and replaced stable ancestors refuse. The complete
`generator`/`generator.early`/`generator.late` sibling layout under a `systemd`
parent, as exposed by the addressed `UnitPath`, may be removed, recreated or
created across a completed reload. Stable parents and canonical-file ancestry
stay pinned, and symlink/relevant-name checks never relax. The returned scope
pins the new directory identities again; replacement before submission or
after the returned observation is stale input. Unrelated generator output does
not invalidate a selected name. Rebuilt units must be unaliased, non-transient,
loaded from the captured fragments and have no source override or drop-ins.

The caller still owns global-effect authority and lifecycle/file serialization
for the entire operation. File identity checks detect stale inputs, not an
adversarial writer's transient ABA. Returned evidence binds newly read stored
configuration, not old cached ownership or all runtime-aware property getters.
`linux_scheduler_effective.require_effective_linux_pair()` now composes the
complete common Unit, Service controls/execution/cgroup and Timer comparisons.
The exact Service property set must equal the union of those projections:
unknown or missing configuration cannot disappear between comparators.
Expected command parts come from the existing current/historical helpers and
must re-render the admitted command exactly; environment and working-directory
values come from the complete admitted body, not the compared unit.
Activity admission, native qualification and fresh mutation-time protection
remain separate.
The released result's `verify_files()` only rechecks files/search entries; it
does not retain manager references or acquire a lease. Errors and cancellation
retain whether reload may have been submitted, with no replay. This API has no
entrypoint caller of its own; its internal binding guard and complete comparator
are now used by the Linux lifecycle. The released API directly edits no
canonical scheduler file and never gates incoming readiness. Its explicit
manager reload still regenerates output files.
The guard boundary receives the reader's existing absolute operation deadline,
with its cleanup reserve already excluded. Expiry after either synchronous
pre-submission guard sends no reload and retains `reload_submitted=False`;
expiry during the final guard discards the result with submission uncertainty
preserved. These checks do not preempt a synchronous filesystem read itself.

`systemd_manager_defaults.read_manager_defaults()` reads the pinned manager's
properties on that same dedicated connection, around the rebuild interval.
The supported version is 255 with explicit seccomp feature reporting.
Resource limits, accounting, timeouts, output modes, OOM, timing and start-limit
defaults come from that manager, never the unit being compared.
`systemd_process_defaults.read_process_defaults()` pins the addressed manager's
proc directory and checks its account, PID/start time and executable identity
around inherited coredump, nice, I/O-priority and CPU-scheduling reads. Executable
ELF architecture must match the manager's report. Supported executable and
reader ABIs are 64-bit little-endian x86-64 and arm64; unsupported or unavailable
evidence refuses. The I/O-priority syscall uses the reader's ABI and the
addressed manager PID, not the reader process's own defaults. The user-unit
umask comes from the pinned manager's proc status: systemd 255's `unit_init()`
overrides the execution-context initializer with that process value, including
PAM or `user@.service` customization. Missing, malformed or changed masks refuse
without changing any process umask. A changed default/profile/process snapshot
discards the rebuilt result without replaying reload. These reads are not native
qualification or a mutation lease; production loaded retirement remains refused.
The raw manager `TimerSlackNSec` remains part of that snapshot. For the Service
expectation, the reader matches v255's differing getters: the manager converts
the signed C `prctl()` result to unsigned 64-bit, while the Service clamps a
negative result to zero. Values outside those signed-int encodings refuse
before reload; different raw values remain changes even if both clamp to zero.

`systemd_unit_definition.unit_properties_match_rendered()` is a pure
comparison of all 99 common `Unit` properties exposed by systemd 255's `GetAll`.
It compares canonical identity/description, fragment address, configuration and
the supported non-instance user-unit graph: basic.target/app.slice service
dependencies, paired timer ordering/triggering and shutdown dependencies.
Start-limit interval/burst defaults must come from the addressed manager.
WorkingDirectory's implicit `RequiresMountsFor` is compared; additional mount
or foreign dependencies conservatively refuse rather than guessing their origin.
A timer may be enabled through timers.target or disabled. Missing, duplicate,
unknown or malformed evidence and unsupported canonical forms refuse.
State, capabilities, jobs, references, invocation IDs, timestamps and reload
hints are typed observations, not activity admission or definition freshness.
The comparator does not cover the type-specific `Service`/`Timer` interfaces,
prove file/manager binding, authorize effects or veto incoming installation.
Current and supported historical renderings have synthetic controls; native
manager behavior and integrated retirement remain unqualified.

`systemd_service_controls.service_control_properties_match()` compares the
73 properties in the Service-owned controls and shared kill-policy tables of
systemd 255, not the entire composed `Service` interface. Its input is that property
projection, canonical command parts from existing self/fleet helpers and
effective restart/stop/abort/OOM defaults from the addressed manager.
It checks every command phase and both ordinary/extended command encodings,
including command flags; it does not approximate systemd's unit-file command
parser. Unresolved environment/specifier expansion is unsupported.
The canonical oneshot start timeout is infinite, not the manager's ordinary
start timeout. PIDs, execution results and timestamps are typed observations,
not inactivity. `WatchdogUSec` reports the last-start/runtime override,
initially infinity, not the stored watchdog setting; `NotifyAccess` also has a
runtime override. Matching these exposed values cannot prove their stored
directives. Missing, duplicate, extra, malformed or foreign controls refuse.
The helper is pure. Execution-environment and cgroup contexts,
common Unit properties, stored-definition/file/manager binding, retirement
admission and native qualification remain open; a partial match grants no ownership or effect
permission and cannot veto incoming installation.

`systemd_cgroup_definition.cgroup_properties_match()` compares the 88 properties
in systemd 255's cgroup configuration and unit-accounting tables, both composed
into `Service`. It supports the canonical user Service's `app.slice`, unset
resource limits and absent delegation, filters and device/network policies.
Six accounting booleans, resolved `TasksMax` and memory-pressure defaults are
explicit inputs from the addressed manager. Usage counters, effective CPU/node
masks and cgroup path/id are typed observations, not inactivity or resource
admission. Missing, duplicate, extra, malformed or changed configuration refuses.
Getter matches do not prove stored fields: for example, `DelegateControllers`
is empty whenever delegation is off. This pure comparison does not
complete Service recognition, establish stored-definition/file/manager binding,
authorize retirement or qualify native behavior. An unmatched outgoing
registration must not veto an incoming installation.

`systemd_execution_context.execution_context_properties_match()` compares all
173 GetAll-visible execution-context properties from systemd 255, excluding its
five hidden obsolete aliases. The caller supplies the canonical decoded
working directory and environment (including historical no-PATH variants),
the addressed user manager's 16 soft/hard resource defaults, and inherited
profile umask, OOM, coredump, scheduling, timer-slack and stdio defaults. Explicit build
word size and seccomp support select their build-dependent initial values.
Other exposed execution controls must match canonical unset/default values;
missing, duplicate, extra, malformed or changed properties refuse. It does not
parse unit-file syntax or infer defaults from the compared unit. Getter masking
and unexposed stored fields, such as file-backed stdio paths, mean a matching
projection is not stored-definition/file/manager binding. The helper is pure:
native qualification, complete recognition, inactivity and retirement
admission remain separate. A match grants no ownership or effect permission;
an unmatched outgoing registration must not veto incoming installation.

`systemd_timer_definition.timer_properties_match_rendered()` is a pure
comparison of the complete supported `Timer` interface against a supplied
canonical timer rendering. It compares the target service, hourly or daily
recurrence, persistence and timing options; the implicit accuracy must come
from the addressed manager's `DefaultTimerAccuracyUSec`. Actual renderer output
retains the different self-update and fleet-update daily times.
Next-elapse/last-trigger timestamps and the last result are typed observations,
not recurrence. Missing, duplicate, unknown or malformed properties and
unsupported renderer forms refuse instead of silently omitting options.
The supported property schema corresponds to systemd 255; an additional
property on another release requires explicit support, not an ignored field.
This covers only the type-specific `Timer` interface. Common `Unit` properties,
the `Service` interface, file/manager binding, inactivity, mutation freshness
and native qualification remain separate requirements. A matching timer is
neither complete owned-definition recognition nor retirement admission, and
an unmatched timer must not veto an incoming installation.

`linux_scheduler_preflight.inspect_unloaded_linux_definition()` combines that
reader with the existing exact file recognizer and recorded-lock observations
for one self/fleet tier. Its caller explicitly selects the account and bus
endpoint. Both addressed units must be unloaded; any loaded service or timer
refuses without reading its properties or taking a manager reference. Neither
an on-disk match nor `NeedDaemonReload` proves a cached definition. `RefUnit`
can itself load a unit, so it is not an observational workaround.

The legacy directory must occur in the manager's actual ordered search path,
and any same-name entry in another search directory refuses, including a
dangling link or an otherwise lower-priority definition. Those checks use
`lstat`, not foreign file reads. Captured unit files, selected directory and
recorded lock are checked again before returning. The result retains manager
identity and both file snapshots; `verify_files()` checks only files and other
search-path names, not current manager/lock state. This is a point-in-time
preflight, not a retirement lease or serialization primitive. No entrypoint
calls it; mutation-time manager/lock admission, effective loaded-definition
support and isolated native qualification remain separate. A refusal preserves
the old registration and must not veto an incoming installation.

`inspect_linux_definition()` is a separate unwired read-only helper. It captures
both unit paths through `LinuxUnitProof`, decodes the captured UTF-8 bytes and
requires exact complete service and timer bodies. Supported forms include
current renderers, historical direct-Manager fleet services, and self-update
services without their optional environment lines. A self-update machine
selector can be inferred only from the single `ExecStart=` line's unquoted or
double-quoted/escaped final token, including Unicode; an explicit selector must match.
Absent or partially present definitions are reported without creating paths.
Relative or distinct XDG unit roots refuse rather than guessing which
registration is authoritative. Both file snapshots and directory selection are
rechecked before returning. Recognition is not loaded-fragment, drop-in,
activity, lock, serialization or mutation-time admission; no scheduler
entrypoint calls it, and it performs no systemd command or retirement effect.
The internal recognizer can consume an existing captured `LinuxUnitProof`
without taking a second snapshot; it recognizes those exact captured bytes,
not another directory generation that temporarily occupies the same path.
That proof must capture exactly the addressed service and timer, including
their explicit absence. Unsupported tiers refuse explicitly. Refusals preserve a prior mutation as
`RetirementPartialMutation` rather than claiming that earlier file effects
were absent.

## Linux legacy scheduler lifecycle

The existing self-update and fleet-update Linux query, registration, reconcile,
status and unregister paths now use the account's explicit `/run/user/<uid>/bus`,
not an ambient bus address or a `systemctl` availability probe. The public CLI
and existing snapshot fields are retained; fleet snapshots now also expose
the self-update snapshot's `unavailable` flag. Both expose `definition_verified`
separately: a reachable manager with a present but unread definition is not an
inspection failure. Non-loading queries inspect canonical
files, supported activation links and `GetUnit` presence only: loaded definitions or unavailable inspection
remain unknown, never false absence or a claim that the cached definition
matches. They do not read unit properties, take references or reload.

Registration and retirement hold the existing updater's tier flock and one
dedicated manager connection through admission, effects and final verification.
Complete canonical bodies, search-root identities, supported activation links,
manager identity/defaults and idle service/process/job state are checked at
effect boundaries. Unsupported, foreign, shadowed, aliased or busy definitions
are preserved. A loaded pair is rebound through an explicit **manager-wide
reload**, including generators, before its effective properties can authorize
changes. This is not a read-only probe, a manager restart, or proof of its old
cached ownership.
An idle pair's typed reload hint may be true before that admitted rebuild, but
must clear afterward. This permits explicit recovery after interrupted writes
without treating the hint as ownership or inactivity evidence.

After a completed owned rebuild, unrelated dependency directories beneath the
already admitted generator roots may be recreated. Their identities are
refreshed only in that window; canonical activation links, stable dependency
parents and relevant alias checks remain pinned.

Only the selected timer is stopped or started, using job mode `fail` and an
observed successful job completion; the service is never stopped. File and
supported `timers.target.wants` link mutations are narrow, descriptor/identity
checked and followed by a rebuild. Registration retains references across
rebuilds until verified timer activation; retirement observes final non-loading
absence or inactive not-found objects without loading deleted names. Disconnect
settles connection-owned references/subscriptions. Errors and cancellation retain
possible prior effects, and operations never replay an unknown mutation.
Registration creates the activation link before its final rebuild, so that
the manager loads the enabled relationship as well as the unit bodies.
Absent/refused account-bus connections skip both registration and retirement
without deleting files or recording success; other transport failures remain errors.

These are explicit legacy scheduler operations, not automatic-owner enrollment,
an installed runtime update, or an incoming-installation readiness gate.
Private manager fixtures and transport controls do not establish native systemd
qualification.

## Windows legacy scheduler lifecycle

The self-update and fleet-update query paths combine literal root-task COM
presence with complete cmdlet definition evidence and an independently observed
current Windows principal. Query errors become failed reconcile results, never
false absence. Existing action renderers and fleet command ownership remain
unchanged; matching retains the supported quoted terminal `--auto` spelling.
The JSON producers select BOM-free UTF-8 output in their child shell, matching
the reader without depending on the console code page for Unicode identities
or paths.
Lifecycle definition and present-guard cmdlet reads use the same explicit root
folder as COM presence and mutations; a same-name task elsewhere cannot make
the newly created root registration ambiguous.

Registration, enablement and retirement preserve foreign, busy and unknown
definitions. Each mutation rechecks presence, complete captured definition,
principal and recorded lock under the updater's existing tier mutex. A present
ordinary lock file stays open without write/delete sharing through the effect.
Contention at the native mutex boundary emits a no-effect busy receipt and
becomes the same deferred result as preflight contention. A mutation-start
receipt takes precedence over a contradictory busy receipt.
Absent registration is admitted explicitly; removal does nothing for a verified
absent task. No operation stops a running task. A self-update machine-selector
change validates the existing action before constructing the replacement.
Hourly repetition is supplied to the native trigger constructor.

The native invocation emits a mutation-start receipt before its first effect.
Reconcile retains possible partial changes on failure, including successful
registration followed by failed enablement or readback; it does not record
false absence or automatically replay an unknown mutation. Mutex and file
handles settle in `finally`. A mutation timeout remains an unknown, possibly
partial effect whether the runner raises `TimeoutExpired` or returns its
timeout status. Captured receipts accept text or bytes; missing or incomplete
output cannot prove the mutation never occurred. Query-only timeouts remain
inspection failures without a scheduler effect.
The self/fleet resource adapters retain the lifecycle's `changed` flag on
error and deferred results, including the serialized restore outcome. Partial
changes do not become successful convergence, and native busy deferral does
not invent a change.
Composed PowerShell controls use inert Windows
providers and do not establish native COM mapping, lock cost or host acceptance.
These explicit legacy operations do not enroll a new automatic-update owner
or gate incoming installation readiness.

The explicit native observation selection is
`tests/native/test_legacy_scheduler_observation.py`, alongside the existing
`test_windows_scheduler_presence.py` and `test_scheduler_lock_observation.py`
controls. It requires Windows and
`AGENT_MACHINES_NATIVE_SCHEDULER_OBSERVATION=1` under the venue's supervised
test runner, retaining properties with `--junit-dir <private-evidence-directory>`.
Both Windows PowerShell and Core must be available. The ten native cases query
fresh nonexistent root-task names and measure twenty real recorded-lock
observations per updater. They also exercise the actual updater's mutex against
the generated PowerShell wrapper using a private kernel-object name, and verify
that the generated guard holds private-file sharing through its body and
releases it before returning. The file case retains a genuinely exited owned
PowerShell child rather than inventing a dead PID.
They register no task, run no updater, acquire no production mutex and modify
no installed configuration. Fixture processes and handles retain ordinary
bounded cleanup; no worker or allocation is created.
The controlled denial cases remain inert method-boundary tests, not evidence
that a live service denied this caller. Native measurements and acceptance
must be recorded separately; this selection is not the Manager handover or
installation-survival rig.

`windows_task_snapshot()` adapts the read-only Windows query into a caller-supplied
snapshot shape that includes task path, principal identity/run level,
action/trigger counts and repetition duration in whole seconds.
Every returned definition payload, including partial definitions, carries its
literal queried task name. Any absence payload supplied to the adapter must
also retain that name. The adapter requires the nonempty name to match
the caller's expected identity; a separate argument cannot relabel evidence.
Before emitting a definition, the literal lookup requires the returned object's
actual string task name to match the request with ordinal case-insensitive
comparison. Missing, malformed and different returned names refuse; matching
case variations retain the request's literal spelling in the payload.
An explicit unavailable or malformed availability marker refuses adaptation
before either present or absent evidence can reach retirement admission.
Presence must be a boolean; missing or malformed definition fields remain
unknown rather than being coerced into matching evidence.
Numeric definition fields must be actual integers, both through the adapter
and for direct snapshots; equal-valued booleans and floats do not match.
`windows_definition_owned()` compares complete current or historical definitions,
not just the action. Unsupported tiers do not match, even for an absent snapshot;
retirement admission separately refuses unsupported tiers explicitly.
Within arguments it folds executable-path case only;
subcommands, options, trigger markers and explicit machine selectors keep their
case. Working-directory path spelling allows case/slash differences but not
surrounding whitespace. An omitted
self-update selector can be inferred from the current action's final argument,
including the production renderer's Windows quoting and Unicode.
Windows argument parsing uses space/tab separators, retaining non-breaking spaces
inside unquoted paths. The caller must independently supply the expected
principal name or SID in the same representation as the observed identity;
missing or different identity refuses recognition, without account resolution
or implicit adoption of the observed principal. Watchdog definitions require the
rendered 3650-day repetition duration; daily definitions require no repetition.
Start boundaries must retain the renderer's timezone-unspecified local clock
(03:00 self sweep, 04:00 fleet sweep, 00:05 hourly phase), independently of
their valid registration date. Missing/malformed, offset-bearing or shifted
boundaries do not match. The renderer-owned execution settings must allow
starting/continuing on batteries, have no execution time limit, and start when
available. Those settings remain distinct from task enablement and activity;
unobserved or malformed settings are not coerced into matching defaults.
Triggers must have the renderer's unbounded end boundary and zero random
delay. An observed empty native delay means its default of zero, while a
missing/malformed delay observation remains unknown. Expired, randomly delayed
or unobserved end-boundary definitions do not match.
Property existence is checked explicitly, without relying on caller StrictMode.
Missing repetition/interval/duration observations also stay unknown; an observed
null repetition object is the native no-repetition default, not a missing field.
Only absence for the addressed task name and root task path is reported as
having no conflicting definition. A different or unknown name/folder scope
cannot prove that tier absent. The current cmdlet query refuses an empty or
not-found lookup instead of emitting absence: it cannot establish that an
unreadable task is not present. The lifecycle obtains absence separately through
the root-task COM reader. A present task in another folder remains foreign.
A matching present task may still be running, queued or unavailable for mutation: activity,
lock, serialization and mutation-time checks remain separate. These helpers
execute no scheduler query themselves and change no registration or ownership.

`windows_root_task_presence_script()` compiles a local
Task Scheduler COM query for one literal root-task leaf. On execution it connects
using the current identity, verifies the root folder, and calls `GetTask` without
enumerating tasks or subfolders. Only a COM `ERROR_FILE_NOT_FOUND` HRESULT
(`0x80070002`) from that addressed method reports absence; activation, connection,
folder, permission, path-not-found, managed and unknown failures refuse.
A present result must retain the exact full root task path, compared ordinally
without case sensitivity. The JSON retains the requested name and root scope,
but supplies no definition, activity or mutation authority.
The [Task Scheduler protocol's retrieval contract](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-tsch/528539ab-2678-4184-9573-cd624916ef9a)
distinguishes missing tasks from denied reads. Inert PowerShell method-boundary
tests exercise the compiled script; native Windows COM error mapping and
observation cost require native qualification; inert providers do not supply it.
The cmdlet definition reader still refuses empty/not-found results. The combined
lifecycle observation adds no polling cadence or registration effect.

`windows_present_task_guard_script()` compiles a present-only
observation guard. Compilation reuses the complete definition matcher with an
independently trusted principal, and requires a known inactive state and actual
boolean enablement. Absent, partial, busy, unavailable and foreign captured
definitions refuse. Execution uses the same literal cmdlet definition reader,
additionally requiring an observed boolean native `Enabled` property. It compares
the entire fresh definition, identity, state and enablement against typed
captured values. Both ordered maps use the same field schema and PowerShell JSON
serializer, with ordinal comparison and no JSON parsing or date coercion.
Even otherwise permitted spelling or registration-date changes refuse this
stale-input guard. The definition reader returns partial evidence to its caller
rather than exiting the containing invocation; existing JSON query contracts
are preserved.

The guard issues no disable, unregister or other mutation command.
It neither admits absence nor proves an atomic compare-and-mutate operation.
The lifecycle supplies serialization, fresh recorded-lock/activity admission
and mutation-time execution. Current-generation/central-role ownership remains
separate, as does native Windows behavior/cost qualification.
Guard compilation does not query the scheduler or observe locks.
Inert PowerShell provider tests are not native Task Scheduler acceptance.

`live_tier_lock_owner()` separately observes the canonical self/fleet tier's
recorded PID. It snapshots guarded regular-file bytes, rejects malformed UTF-8,
non-JSON constants, duplicate fields and non-integer/out-of-range PIDs, and
verifies the snapshot again after probing. An absent record creates nothing;
an unchanged record with a proven missing process returns no live PID.
POSIX uses signal zero, accepting only process-not-found as dead. Windows uses
`OpenProcess` with only `SYNCHRONIZE` access, pointer-width handle types, captured
last-error, a zero-time `WaitForSingleObject` and unconditional `CloseHandle`.
Error 87 proves the PID absent. A signaled process handle proves termination
even while another handle retains its object, independently of its exit code;
only a wait timeout reports it live. Failed or unknown wait results refuse.
Permission and other unknown errors refuse instead of becoming inactivity
evidence. No Windows signal-zero call is used.
The observer acquires or reclaims no lock, removes no stale record and changes
no scheduler or update owner. A recorded live PID is not proof of lock
ownership, and PID reuse may conservatively report busy. Callers still need
their lifecycle serialization and mutation-time admission.
Inert process bindings and fixture files do not qualify native
installed-host behavior.

`require_windows_retirement()` combines the recorded-lock observer with supplied
Windows definition/activity evidence. It selects the canonical task provider
from the update kind, so a caller cannot mix one updater's lock with the other's
task. A live recorded owner refuses as busy,
even for an absent task; unknown lock state refuses. Only explicit addressed-root-task
absence without declared unavailability can bypass definition checks. Present tasks must
match the complete definition and independently supplied expected principal,
retain a known `Ready`/`Disabled`
state and have observed boolean enablement. Running/queued tasks refuse as busy;
unknown/incomplete observations refuse instead of becoming inactivity evidence.
This helper performs no scheduler query or mutation itself.
Its lifecycle caller owns fresh observation, lifecycle
serialization and mutation-time admission. The recorded lock is re-observed
before returning, including for addressed absence; those bounded reads do not
replace lifecycle serialization.

Linux retirement admission is not provided by these observation primitives;
the separate Linux lifecycle above owns its account-manager admission.

## Inert Manager selection recognition

`agent_machines.manager_selection` observes a standard user-local
`.worktree-manager` installation without importing or executing it. No existing
update, scheduler or restore entrypoint calls this reader yet. It creates no
state and is not a Manager runtime dependency.

Legacy source and flat retained layouts require a regular selector, complete payload with matching declared
versions from a top-level literal payload assignment (parsed, never executed)
and TOML `[project].version`, and a known
installer-owned binstub protocol. Selector line endings follow the recognized
platform launcher; other surrounding whitespace is refused. Retained generations
add their attributable completion marker, bootstrap closure and executable
interpreter; their invocation names that slot directly instead of redispatching
through the mutable selector. The closure includes the runtime identity helper
used by retention admission. Source/profile/repair generation suffixes remain distinct
from the declared package version. Unknown stubs/layouts, custom roots,
linked/reparse inputs and incomplete selections refuse recognition. A POSIX
retained interpreter may itself be a link; its parent and payload may not.
The literal launcher root must be absolute and agree with the policy root:
an override containing unexpanded `~` is refused. Without an override, a legacy
launcher uses `HOME` on POSIX and `USERPROFILE` on Windows; a conflicting
policy/supplied home is not evidence that the launcher selects that installation.

Current application slots instead use their root `pyproject.toml`,
`application.json` and nested `.venv` interpreter/configuration, without requiring
the old payload source tree. The declaration must identify Manager, its root
binding and the selected construction; its payload hash must match completion.
The owner's optional repair suffix may extend that construction's original
runtime version, while completion must still name the exact selected generation.
The reader recognizes the root-bound global selector's known POSIX/Windows
renderings without importing a selected renderer or running the selector.
Only the literal installation-root binding is normalized for recognition.
Without an override, that verified embedded root applies independently of
ambient `HOME`/`USERPROFILE`; an override must still name the observed root.
Application declarations retain the install owner's four-MiB byte bound.
Missing or malformed application metadata never falls back to another layout.
This remains limited to the standard user-local root; it does not select or
enroll a new footprint, publish launchers or change installation policy.

`require_same_selection()` re-reads the observation and refuses changed or
unavailable input using its content/metadata fingerprint. This is stale-input
detection, not a held generation lease, runtime health check, capability grant
or installation/update authorization. Later consumers still need their own
custody, capability and effect admission. Inert-file tests qualify recognition
only, not native execution or installed maintenance.

## Manager capability observation

`agent_machines.manager_capability.negotiate_manager_capability()` is an
standalone compatibility observer used by the explicit fleet execution path below.
Its caller supplies a bounded runner; the observer
only requests `--version`, global `--help` and, after positive guarded-protocol
recognition, `automatic-updates ownership --json`. It never requests an update,
imports Manager, acquires a transaction lock or changes policy.

Known legacy global help and the three-/four-row durable-update help are
recognized independently of package-version ordering. Version output must
agree with the selected installation. All relevant command headings are counted
before shape validation, including bare or differently indented duplicates.
The automatic-update help row is a discovery hint, not proof of receiver
semantics. Guarded support additionally requires a fixed retained invocation
and a `copilot-extensions.automatic-update-observation`, version-1 reply declaring
`ownership-v1`, `automatic-trigger-receiver-v1` and the `legacy-agent-machines`
trigger, naming that standard root and its complete default disabled policy.
Unknown additive observation fields, capability names and trigger names are
tolerated; malformed required fields or an unsupported version are not.
The older unversioned root/policy shape does not establish receiver support.
The [Manager observation contract](../../../worktree-manager/docs/automatic-update-provider.md#public-read-only-observation)
owns the provider's JSON and exit semantics.
The result's optional `queued_automatic_ownership` flag is true only when this
same selected receiver declares `queued-automatic-ownership/v1`. Absence,
including a supported legacy or guarded provider rollback, leaves it false
without changing the negotiated update protocol. This is not support evidence
for an independently selected engine, an older running queue worker or another
enrollment writer, and does not change dispatch or remove an existing guard.
Any explicit local policy
supersedes standalone observation. Failed, malformed, oversized or ambiguous
replies are refusals, never evidence to retry an older command form.
Selection and local policy are rechecked around each probe. Each runner call
receives a sixty-second timeout; the observer rejects captured stdout beyond
65,536 characters, while execution and capture containment remain runner-owned.

The immutable result binds the recognized protocol to its selection observation;
it holds no generation lease and grants no update authority. Later integration
still needs the existing effect owner's admission, concurrency and no-replay
rules. Focused inert-file/fake-protocol tests qualify this observer, not native
Manager execution, installed maintenance or the eventual update transaction.
Known old providers without the discovery heading retain the legacy baseline;
a provider rollback without needed receiver metadata refuses before effects,
with no fallback from a failed probe. This consumer observation expansion adds
no execution caller or process: its existing ownership probe carries both
policy and capability evidence.

## Compatible Manager update executor

`agent_machines.manager_compatibility.run_compatible_manager_update()` composes
the selected-Manager observer above with one automatic update invocation. It is
the execution API used by opted-in `fleet-update run`, explicitly or through a
new/reconciled Linux timer, not a new suite updater. Existing direct Linux
actions and Windows tasks still invoke Manager's `update --auto` directly and
do not reach this boundary. Windows migration remains separate work.
Restore and setup do not call it, and it does not enroll a
controller or register startup.

A proven legacy receiver runs its existing `update --auto` under the shared
suite-update transaction, after selection/capability renegotiation inside that
transaction. A guarded receiver receives the legacy-fleet automatic-origin
marker through its fixed retained invocation, without holding that outer lock;
the receiving Manager owns policy admission and its canonical update boundary.
Explicit local policy supersedes standalone fallback. Changed selection,
ownership or lock contention defers rather than dispatching another form.
Normal manual updates are outside this automatic compatibility API.

The supplied runner owns execution and capture containment. Probes retain the
observer's existing timeout; the update receives a 3,600-second limit. A returned
exit code is preserved, including contention deferral and the canonical
no-work inhibition marker. Transport failure or timeout after dispatch retains
the attempted command/mode and reports an unconfirmed outcome. This includes
the bounded runners' returned timeout code 124, which is preserved rather than
mistaken for a confirmed ordinary update exit. No failure
causes a second update, alternate runtime or unflagged retry.

The explicit compatibility packets cover fake old/new receivers, real
cross-process transaction exclusion, and canonical retained-bootstrap leases
around a synthetic CLI across selector rollback/removal. Existing selection
and parser controls remain in their original packets. These are not installed
Manager, native Windows, scheduler retirement or enrollment qualification.
The [prepared Manager observation flow](../tests/README.md#prepared-manager-read-only-compatibility)
separately exercises actual read-only Manager code, not an actual update.

`fleet-update run` is the caller. A reconciled Linux timer invokes it daily;
explicit invocations retain their caller-selected frequency.
One guarded invocation makes three read-only runner
calls and one update; a legacy invocation makes two probes before and two
after transaction acquisition, followed by one update. Exact work-count tests
reject additional probes or update replay. The synchronous stages belong to
that caller, not a hook, UI callback or new resident background loop.
Observation reads the fixed selected-generation inputs, not a repository tree
or roster, and does no network or installation work. The observer's existing
before/after checks detect a changed generation or policy during a probe;
the executor adds final admission, not a second provenance framework.

The Linux action adds the Machines CLI's declaration resolution before the
tier's existing budget and selected-Manager observation. It is not a hard
end-to-end timer wall-time bound. Historical complete definitions, including
direct `update --auto`, remain admitted for guarded migration and retirement;
effective argv projection uses the same historical command family and deduplicates
overlapping current/historical forms. The timer name, cadence, description and
surrounding file/manager/activity guards are unchanged. Existing registrations
do not change until their explicit lifecycle runs. Windows action bytes remain
unchanged. See [resource rollback](resources.md#fleet-update) before selecting an
older source that cannot recognize the wrapper.

The explicit fleet caller starts one monotonic 3,600-second command budget before tier
lock admission. Each probe/update receives at most its existing timeout or
the remaining aggregate budget, whichever is smaller; exhausted budget stops
before another process dispatch. Probe allowances do not extend the update
envelope. The runner retains its existing containment and up-to-thirty-second
post-timeout drain, so this is not a hard 3,600-second total wall guarantee.
Only a successful update advances last-success; no-work inhibition, explicit
ownership, contention, malformed observations and uncertain outcomes preserve it.
Absent or unrecognized selection never falls back to an ambient PATH command.
An opted-out tier still returns before policy, selection or process observation.

The legacy transaction intentionally spans the second observation and the
old receiver's update, since that receiver cannot enforce Manager ownership
itself. The guarded receiver has no caller-held transaction. This is exclusion,
not a latency budget. Actual private Linux Manager observations measured about
0.44 seconds total wall time for the three read-only stages, with waited-child
user/system CPU recorded. One uncontrolled-cache sample per stage establishes
no latency distribution, update cost or Windows qualification. Deterministic
caller controls cover shared-budget exhaustion and exact dispatch counts.
For reproducible fixture-only native wall samples, run
`PYTEST_ADDOPTS=-s tools/run-tests agent-machines --test-file tests/test_manager_compatibility_retained.py`.
It prints each synthetic stage's direct-child wall time and actual exit,
including expected removal failures. Use the separate prepared observation
flow with `PYTEST_ADDOPTS=-s` for actual read-only Manager wall/CPU samples.
Actual updates, controlled-cache and Windows measurements remain unmeasured;
neither fixture establishes a production tail-latency qualification.

## Requirement-package schema

`src\agent_machines\manifest.py` implements schema version `5` and retains read
compatibility for versions `1` through `4`. Required keys are:

- `schema_version: 1|2|3|4|5`
- `package: <name>`

Optional keys include `authority`, `gate`, `aliases`, `manage`, `per-machine` /
`per_machine`, `bootstrap-floor` / `bootstrap_floor`, `exclude`, `modules`, and
`resources`. `per-machine.<machine>` is deep-merged onto `manage`; a `null` leaf
unsets a key. Machine overlay keys resolve case-insensitively, matching package
gate semantics; keys are normalized once at load time for constant-time lookup,
and case-duplicate or surrounding-whitespace keys are rejected as ambiguous.

Schema version 4 is the fail-closed boundary for authority metadata. Authority
is an integer from `-1000` through `1000`, defaults to `0` at package level,
and may be overridden by a manage spec, resource, or module. Any authority field
under an older schema is rejected so an older runtime cannot silently ignore
the selection contract. Per-machine overlays remain manage-only: they may
override or remove a manage-spec authority, but do not introduce per-machine
package authority, resources, or modules.

Schema version 5 adds package `minimum_version` and `blocked_versions`.
Older engines reject these packages before restore rather than silently
ignoring compatibility constraints. Legacy exact-version declarations retain
their meaning. See [package resources](resources.md#package) for numeric
comparison, conservative merging and explicit WinGet pin migration.

Authority is rejected on `ensure-absent`,
`copilot.settings.plugin-tombstones`,
`copilot.settings.plugin-activation`, and any manage payload containing
`enabledPlugins` or `extraKnownMarketplaces`. Package authority is inherited,
so it is also rejected when the package contains one of those sensitive specs.
This keeps plugin tombstones, activation, marketplace bootstrap, and removal
protections outside authority arbitration.

Schema version 2 is the fail-closed capability boundary for
`enabledPlugins.<plugin>: false` tombstones. A v1 package cannot rely on that
behavior: current validators reject the declaration, and an older exact-v1
runtime rejects a v2 package before any surface is applied.

The exact `copilot.settings.plugin-tombstones` enforce group is the
backward-compatible migration form. It contains only
`enabledPlugins.<plugin>: false` leaves, uses the settings surface's existing
deep merge, and therefore works on older schema-v1 runtimes without replacing
undeclared operator plugins. Current validators reject any other disposition,
key, or value in that group.

The accepted dispositions are:

| Disposition | Current behavior |
| --- | --- |
| `enforce` | Applied by the settings surface as an authoritative merge for declared keys. |
| `ensure-present` | Applied as a union floor for settings, permissions, and trusted folders. In `enabledPlugins`, a declared `false` is an authoritative per-plugin tombstone; `true` remains additive. |
| `capture-only` | Accepted by the schema; no capture implementation in this plugin yet. |
| `ignore` | Default for undeclared/unhandled keys; restore is allowlist-based. |
| `exclude` | Accepted as capture guard data; no capture implementation yet. |
| `prune` | Accepted by the schema; `agent-machines prune` is a placeholder today. |
| `prerequisite-check` | Accepted as manage-schema data; no generic manage checker. Typed `gh-account` resources provide bounded read-only account prerequisites through the resource pipeline. |

## Reconcile pipeline

`src\agent_machines\reconcile.py` owns the restore flow:

1. Resolve each package for the target machine.
2. Compute `drift_key` from normalized effective operations (ordered floors,
   authority-resolved enforce values, explicit removals, resources, and
   modules) and `provenance_hash` from the full resolved package union,
   including package authority.
3. Apply Copilot surfaces first.
4. Apply declarative resources second (packages/files/registry/features/power
   settings/self-update/fleet-update opt-ins and Scheduled Task reconciliation;
   see below).
5. Run repo-local modules third.

Inside a Git repository, `plan`, `validate`, and `restore` default to the
adopted project containing the working directory plus its directly required
supplemental repository, or just the current repository if it is not an
adopted project. This relationship is one hop and requires an explicit, active
binding to a canonically registered repository. Entering a supplemental
repository directly does not include the project that requires it.

Outside a Git repository, with no `--repo` selector, the default is
`all-projects`. This is the same package set selected by `--all-projects`:
registered adopted projects, their required supplemental repositories, and
user-scoped packages. `--repo` selects exactly one physical repository.
Automatic fallback requires Git to confirm the working directory is outside
a repository. Other Git probe failures stop scope selection.
`validate` checks the entire selected package set for conflicts, including
conflicts between repositories. `restore` runs the same check before both
dry-runs and applies. If a required supplement is unavailable or the validator
reports any error, restore refuses to continue.

The read-only plan's `managed_keys["copilot.settings"]` is derived through the
same contribution collector used by settings restore, after package gating and
per-machine layering. It lists only sorted top-level key names for active
floor/enforce operations and nonempty activation removals, without values or
live-state reads. Both plan JSON and restore's nested plan serialize this map;
it describes the selected scope even when restore uses `--only`.

## Managed Copilot surfaces

The implemented surfaces live in `src\agent_machines\surfaces\`:

| Logical key | File | Behavior |
| --- | --- | --- |
| `copilot.settings` | `~/.copilot/settings.json` | `ensure-present` floors first, then `enforce`; enforce contributions use ascending effective authority and a source/package/manage-key tiebreak, while ensure-present remains an authority-neutral union floor with stable source ordering. Only declared keys are touched. `enabledPlugins.<plugin>: false` tombstones one plugin without replacing the map. |
| `copilot.permissions` | `~/.copilot/permissions-config.json` | Adds declared `tool_approvals` to existing concrete locations resolved from location classes. |
| `copilot.trustedFolders` | `~/.copilot/config.json` | Adds concrete trusted folders while preserving other config keys. |

Writes are dry-run-safe and create backups under `~/.agent-machines/backups/`
before mutation. Location classes are resolved by
`src\agent_machines\locations.py`; `$WORKTREES` applies to worktrees that exist at
restore time.

**`model`/`effortLevel`/`contextTier` get a second, independent guarantee at
launch time, not just at restore time.** Copilot CLI has been observed to
ignore these persisted `copilot.settings` values alone at startup (honoring
only an explicit CLI flag or a mid-session `/model` change) — this is also
the behavior a policy that forces the launch default to `Auto` would exploit.
`agent-worktrees` closes that gap on its side: it unconditionally re-expresses
whatever is currently persisted in `~/.copilot/settings.json` as explicit
`--model`/`--reasoning-effort`/`--context` CLI flags on every non-ACP
worktree create/resume/recovery launch (see
`plugins/agent-worktrees/docs/config-reference.md` § "Persisted model/effort/
context preference at launch"). Declaring these three keys in your own
`copilot.settings` package here is what feeds that downstream mechanism the
right values — restoring this surface and relying on `agent-worktrees`'
launch-time reinforcement are two halves of one guarantee, not two
alternatives. ACP sessions are a tracked exception (Copilot ignores these
flags in ACP mode); `agent-bridge` carries model/effort through its own ACP
configuration path there instead.

## Repo-local modules

`src\agent_machines\modules.py` is a generic runner. Module commands are argv
lists executed from the package repo root. Platform blocks are `windows`,
`linux`, and `wsl` with `wsl -> linux` fallback. A module runs during dry-run only
when its platform block declares `dry_run_args`; otherwise it is safely skipped.
Module failures are reported in the result but do not prevent later modules from
running.

Blanket maintenance-safe restore runs a module only when its declaration has
the boolean `maintenance_safe: true`. Omitted/false declarations produce skipped
results; explicit nonboolean values (including null) fail manifest loading.
This consent does not bypass applicability, trusted-source or preview gates.
Explicit `--only <module>` retains its operator-directed exception, with module
selection applied before command execution rather than filtering only results.
The same executor handles ordinary, opted-in maintenance and explicit runs.

The public plugin does not ship OS-mutating modules. Those stay repo-local.
Module authority is reporting-only and uses the explicit
`authority_mode: opaque-additive`: all applicable modules remain additive,
including same-named modules from different packages.

## Machine-local Playwright CLI provisioning

`src\agent_machines\playwright_cli.py` owns a focused,
source-neutral user-home provisioner. The directly callable
`agent-machines provision-playwright-cli` subcommand is also available through
the plugin's existing payload command, so a requirement package can use an
`invocation` module without introducing a second PATH command.

The provisioner resolves `node` and `npm`, then accepts npm's JavaScript CLI
entry point only from a standard package layout physically contained by the
resolved Node installation prefix. This trust rule intentionally does not
require npm itself to live under the user home: npm is part of the detected
runtime prerequisite, while the state it manages is separately constrained to
the selected user prefix. The common POSIX npm command symlink is accepted only
when it resolves to that trusted layout; a symlinked or reparse-point package
root is rejected. All npm operations execute as a direct Node argv; no shell or
batch shim is involved.

The provisioner queries `npm prefix -g`, normalizes the result, and accepts it
only when it is contained by the requested user home. Otherwise it selects
`~/AppData/Roaming/npm` on Windows or `~/.local` on POSIX/WSL without mutating
npm's global configuration, then resolves and revalidates that fallback against
the resolved home. Every subsequent npm operation uses that same explicit
prefix: registry latest lookup, installed package query, install, and
global-root discovery. Dry-run therefore performs a required network read;
inability to obtain registry `latest` is a failure.

A missing package or an installed version different from registry `latest`
plans or applies the prefix-scoped `@latest` install. Apply re-queries the
installed package and requires an exact match to the version observed before
mutation. The expected installed command may be reported from the selected
prefix when it resolves within the prefix and home, but command shims are
informational only and never executed.

The npm-reported package root must remain within both the selected prefix and
user home. It locates the canonical Playwright JavaScript entry point at
`@playwright/cli/playwright-cli.js` and the bundled skill at
`@playwright/cli/skills/playwright-cli`; both are resolved and validated within
that package tree. Before planning or applying registration, every existing
component beneath the resolved home in `~/.agents`, the target skill path,
`~/.playwright`, and the config path is inspected without traversing links;
symlinks, junctions, and other reparse points fail both dry-run and apply.
Skill traversal applies the same rule to every directory and file, and the
bundled tree must remain contained by the validated Playwright package, npm
root, selected prefix, and home. The skill must contain a non-empty `SKILL.md`.
Health compares the complete regular-file tree against
`~/.agents/skills/playwright-cli` by relative path and SHA-256 content, so
missing, extra, empty, unreadable, or byte-different files are stale. Stale
Hashing is incremental and bounded by file count, total bytes, and the shared
provision deadline. Stale state and every package update run
`node <playwright-cli.js> install --skills agents`, then require complete tree
equality. The CLI-created `~/.playwright/cli.config.json` remains reported
workspace state, but browser profiles, credentials, navigation, and product
policy are not owned here.

Default and explicit `--dry-run` modes are read-only. `--apply` verifies the
package, JavaScript entry point, and skill postconditions; a nonzero command or
missing postcondition is a failed result with bounded stdout/stderr evidence.
Each command runs in its own process group/tree. A timeout terminates the
group/tree, waits through the bounded cleanup path, preserves partial output,
and reports exit code `124`, including cleanup errors without replacing the
original timeout. The complete provision operation has a 1500-second deadline;
individual commands are capped at 600 seconds with a reserved cleanup margin,
while the module runner remains capped at 1800 seconds. On Windows a gated
launcher is assigned to a kill-on-close Job Object before it can spawn Node, so
root exit cannot orphan descendants; POSIX retains a new process group and
verifies it is empty after normal or abnormal root exit, escalating from
termination to forced cleanup within bounded waits. Any exact-PID Windows
fallback is bounded and evidence-bearing. The stable JSON
result is schema version 1 and reports
prerequisites, observed prefix/root/package/CLI/skill/config state, planned or
attempted actions, command evidence, and the literal failure.
Unexpected subprocess I/O failures terminate the same contained tree and return
structured exit code `126` evidence.

Requirement invocations use the established exact platform keys `windows`,
`linux`, and `wsl`. The payload shim starts from the package repository because
that is the generic module-runner contract, but Playwright workspace
initialization itself always receives the user home as `cwd`; no repository
content is registered or mutated.

## Declarative resources

`src\agent_machines\resources.py` sits between surfaces (which converge
`~/.copilot/`) and modules (the arbitrary-mutation escape hatch): typed,
identity-bearing declarations of *common* machine state the generic engine can
converge itself, so facts like "this package must be installed and pinned" or
"this config file must exist" move out of opaque per-repo scripts and into
reviewable data. A package declares them under a top-level `resources:` list.

Five types are fully handled:

| Type | Identity | Behavior |
| --- | --- | --- |
| `package` | `(manager, id)` | Install / pin / remove via a package manager (`winget`, `apt`, `pipx`, `uv-tool`, `pip`). |
| `file` | `(path, block)` | Converge a config file: whole-file `enforce`/`ensure-present` (`text`/`json`) or a `managed-block` that owns only a marked block. |
| `registry` | `(key, value-name)` | Converge a Windows registry value via `reg.exe` (typed value/state). |
| `feature` | `(manager, id)` | Enable/disable a Windows optional feature/capability (DISM) or a Linux/WSL unit (`systemctl`), selected by a `manager` field. |
| `power-setting` | `(scheme, subgroup, setting)` | Converge AC/DC indexes through `powercfg`, reactivate only when targeting the active Windows scheme, and verify the stored postcondition. |

Identity for a `file` carries a `block` id (empty for whole-file strategies), so
distinct managed blocks in one file are separate, compatible resources while a
whole-file owner and a block on the same path conflict. `registry` folds key and
value-name case-insensitively and expands hive short names (`HKCU` ->
`HKEY_CURRENT_USER`). Adding a type is a new `ResourceHandler` subclass
registered in `HANDLERS` -- nothing else in the engine changes.

Apply is dry-run-safe throughout: package, registry, and feature operations run
through an injectable runner (default `subprocess`, argv lists only,
`shutil.which` guarded, skipped on unsupported platform/manager/backend), and
file operations reuse the surfaces' atomic backup-before-write helpers. See
`docs/resources.md` for the full schema, the collision rules, and the adopter
guide.

## Conflict validation

`src\agent_machines\validator.py` is detect-not-arbitrate:

- conflicting scalar `enforce` values for the same leaf are errors;
- nested maps under `enforce` are traversed because settings restore deep-merges
  them; their scalar leaves participate in normal conflict detection;
- grouping suffixes such as `copilot.settings.sandbox` normalize to the physical
  `copilot.settings` root, and incompatible scalar/map/list shapes at one path
  are errors;
- setting identity preserves raw JSON path components (a dotted key never aliases
  a nested path), and scalar equality includes the JSON/Python type;
- known union maps (`enabledPlugins`, `extraKnownMarketplaces`) stay opaque and
  retain the collection-shape advisory under `enforce`;
- list/opaque collection leaves under `enforce` are shape advisories because
  they should be `ensure-present` unions;
- explicitly disabling or removing the user-global activation of a built-in
  bootstrap-critical plugin is an advisory (repositories enable it per
  project); removing a plugin a package names in `bootstrap-floor.plugins` is
  an error;
- enabled-plugin tombstones under schema v1 are errors;
- the false-only `copilot.settings.plugin-tombstones` enforce group is accepted
  under schema v1 and validated as a distinct backward-compatible contract;
- if any package manages marketplaces, omitting the bootstrap-critical
  `copilot-extensions` marketplace is an error.

For `resources:`, authority is applied at each existing semantic conflict
field rather than filtering whole declarations. Only highest-authority
participants decide package state/version, file format/content/block
state/content, registry state/value/type, feature state, and power AC/DC.
Equal-highest disagreement retains the field's existing error or advisory.
Compatible safety fields still merge from every declaration (`pin` OR and
case-folded `process_guard.names` union), and whole-file versus managed-block
ownership plus managed-block marker disagreement remain hard errors regardless
of authority.

For `copilot.settings*`, conflicting same-shape enforced scalar/collection
leaves use the same highest-authority rule. A valid lower-authority disagreement
emits an informational `authority-supersession` finding; equal-highest value
disagreement retains the existing error. Incompatible settings shapes remain
errors at every authority because declaration ordering cannot safely reconstruct
the effective tree. Disposition classes do not arbitrate against each other: an
`ensure-present` declaration cannot defeat `enforce` because it has more
authority.

The validator reads only manifests, not live `~/.copilot/` state.
Both CLI and library restore paths run it before any surface, resource, or
module mutation; direct callers receive `RestoreValidationError` on errors.
