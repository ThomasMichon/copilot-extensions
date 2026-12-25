# Automatic-update provider primitives

Parent: [Worktree Manager](../README.md).

The `automatic_updates_*` modules are a default-off implementation library.
The existing update receiver uses their admission and telemetry boundary for
explicit automatic intent. Explicit `fleet-update run` negotiates that receiver
before emitting its automatic origin; scheduled direct invocations do not yet
use that consumer boundary. Setup and schedulers do not enroll the
worker. The public `worktree-manager automatic-updates`
command retains read-only capability and ownership observations, exposes
explicit external ownership declaration on Linux, and on Windows exposes
native read-only status, guarded startup and Manager enrollment. Setup callers,
scheduler migration and native lifetime qualification remain separate.

## Boundaries

| Module | Responsibility |
|---|---|
| `automatic_updates_policy` | Installation-local consent, strict version-1 policy validation and serialized owner transitions. Missing policy means disabled; malformed policy is an error. |
| `automatic_updates_legacy` | Consume installed Machines inventory/support and selected Engine capabilities before enrollment; use the bounded absence-only fallback when that optional peer is genuinely absent. Incomplete or unavailable evidence refuses handover. |
| `automatic_updates_absence` | Same-generation, caller-contained Linux absence observation; never load, stop, reload or remove scheduler units. Unqualified platforms refuse. |
| `automatic_updates_cli` | Shared enrollment/admission owner. Previews and ownership reads do not write state; mutations require explicit apply intent. |
| `automatic_updates_enrollment_cli` | Strict public Linux external declaration and Windows enable/enroll/disable routing with versioned finite results. |
| `automatic_updates_support` | Bounded observation of the actual selected Manager's startup receiver before Windows Manager consent. |
| `automatic_updates_observation_cli` | Strict public parser; capability and policy observations remain effect-free. |
| `automatic_updates_worker_cli` | Windows-only public status and startup receivers with account-root admission; status never acquires lifecycle locks. |
| `automatic_updates_startup` | Standard-library bootstrap that selects a completed installed Manager slot without importing its mutable source checkout. |
| `automatic_updates_autostart` | Explicit current-user Windows Run or Linux/WSL user-unit registration and observation. Registration is not worker readiness; active-unit removal is refused. |
| `automatic_updates_process` | Selected-generation commands, unattended child environment and challenge/response worker liveness. |
| `automatic_updates_runtime` | Exclusive scheduling lease, bounded cycle observation, draining of active updates and successor handover. It invokes the canonical update command rather than installing components itself. |

The policy contract is `copilot-extensions.automatic-updates`, version 1.
Its owners are disabled, Manager or a named external controller. Explicit local
disable takes precedence over a trusted setup recommendation. Owner changes
require disabling the prior owner; no repository discovery grants consent.
An automatic trigger requires its corresponding owner, while explicit manual
updates remain independent of automatic consent. The admission adapter serializes
both under the installation's update transaction.
Startup and ensure return successfully without starting a worker for a valid
disabled or external-owner policy; malformed policy remains an error.
Slot inspection accepts the current wheel-installed application layout
(`application.json` and a nested `.venv`) and the historical direct-slot
environment with retained payload sources. Current application slots do not
need `payload/src`. Running identity names the outer immutable generation,
including when the interpreter prefix is its nested environment.

No automatic-update flag is added to ordinary callers in this provider layer.
The existing update event adapter accepts optional trigger/origin arguments while
retaining its manual defaults. Integration must establish receiver capability
before routing scheduler invocations to the new adapter; see the
[contract-evolution pattern](../../docs/patterns/service-contract-evolution.md).

## Public read-only observation

```text
worktree-manager automatic-updates capabilities --json
worktree-manager automatic-updates ownership [--root PATH] --json
```

Both responses declare `copilot-extensions.automatic-update-observation`,
version 1, independently of the package version. `capabilities` describes the
executing Manager without resolving an installation root or reading policy.
`ownership` adds `root` and the complete existing version-1 `policy`, using
`WORKTREE_MANAGER_ROOT` or the normal default unless `--root` is supplied.
An absent policy reports the default disabled preference; invalid or unreadable
policy returns exit 1 with `state: blocked` and a reason, never a default.
Successful observations return exit 0. Unknown verbs/options return syntax
exit 2 before policy observation. Without `--json`, successful output is the
same object formatted for reading.

The capabilities are `ownership-v1`, `automatic-trigger-receiver-v1`,
`unattended-receiver-v1` and `queued-automatic-ownership/v1`;
`automatic_triggers` lists the three supported origins.
These declare the installed update receiver's syntax and admission behavior,
not policy consent, worker readiness, enrollment, fresh-bootstrap support or
native lifetime qualification. Observations do not acquire locks, register
startup, start workers, submit updates or change policy. Non-Windows native `status`
remains private. Ownership declarations and Windows lifecycle receivers are
separate capabilities.

`queued-automatic-ownership/v1` projects the executing Manager's shared update
driver support: raw automatic engine work rechecks ownership under the queue
executor's existing execution lock, and this Manager's policy writer shares
that lock. It does not declare support for a separately selected engine or an
already-running older queue worker. A consumer must retain its compatible
baseline unless the actual effect owner supports the needed boundary; a newer
payload, observation or package version does not upgrade another executor.

Consumers must query the exact immutable Manager generation they would execute,
not an ambient command or newer payload. Version-1 JSON readers may ignore
additive properties and unknown capability names, but must require their needed
capability explicitly. A missing command, malformed declaration or unsupported
version is unknown support: keep a documented equivalent legacy baseline or
refuse before effects. This provider-only expansion changes no existing caller,
removes no legacy form and introduces no effectful probe/fallback retry.

## Public Linux external ownership declaration

The executing Linux Manager advertises `linux-external-automatic-owner-v1`:

```text
worktree-manager automatic-updates external --controller NAME --provenance SOURCE [--after-disable] [--root PATH] [--apply] [--json]
worktree-manager automatic-updates disable [--root PATH] [--apply] [--json]
worktree-manager automatic-updates ownership [--root PATH] --json
```

Omit `--apply` to preview the named controller and operator-supplied source.
The preview validates the policy and account-root binding without locks,
worker probes, scheduler access or writes. The result uses
`copilot-extensions.automatic-update-enrollment` version 1. `--apply` records
`owner: external`, `external_controller: NAME`, and `provenance: user:SOURCE`
in the existing policy at the selected user-local Manager root. Check the
result with the read-only `ownership` action at the same root.

This declares an **already operating** suite controller; it does not install
or start it, submit an update, or change any schedule. A local disable,
conflicting ownership, competing fleet trigger, or in-flight or unverified
handoff blocks the write. A retained Linux daily self-sweep does not block the
declaration when the installed Agent Machines inventory verifies its guarded
action, idle state, and inherited policy-root settings without loading or
modifying the units. Legacy inventory does not scan stock OS unit directories
or aliases such as `/etc/xdg/systemd/user` when the link and its path are
root-owned and the directories cannot be written by other users. A link
escaping those locations, an unsafe owner or directory mode, or a conflicting
user-manager environment blocks apply. On the next sweep, Agent Machines
skips the suite phase and retains repository and maintenance-safe machine
reconciliation. Absent ownership retains the
standalone sweep behavior. The update receiver's admission and origin rules
are unchanged.

On Linux, `disable` previews revocation of a previously declared external
controller and records an explicit disabled policy only with `--apply`.
It does not stop or uninstall the controller. To record a replacement after
that revocation, use `external --after-disable` with the new controller and
provenance, plus `--apply` to commit. This flag cannot clear any other explicit
disable or replace a still-declared owner. Other Linux Manager enrollment
controls remain unavailable.

The selected Agent Machines runtime must correspond to the daily timer's
launcher; a stale or unrecognized launcher refuses without trying
first-use provisioning. The qualified runtime must support
`fleet-update inventory --external-handoff --json` and return version-1
inventory with `purpose: external-handoff` for the same policy root. An older
installed peer or unknown evidence cannot authorize the declaration. Older
Manager generations retain read-only `ownership`; no legacy command is
removed.

## Public Windows status

The executing Windows runtime separately advertises
`windows-automatic-status-receiver-v1`:

```text
worktree-manager automatic-updates status [--root PATH] [--json]
```

The finite response declares `copilot-extensions.automatic-update-status`,
version 1, with `root`, the complete `policy`, authenticated `worker` liveness
and native `startup` observation. It uses the same standard operating-system
account-root binding as startup receivers, before policy or native reads.
Unlike startup admission, status observes residual workers and registration
even when policy is missing, disabled or external. It acquires no locks,
creates no files, registers no startup entry and starts no child or worker.
Windows startup observation reads HKCU and owned files; it does not load a
service. Worker observation uses the existing bounded local challenge/response.
These independent reads are not an atomic snapshot or enrollment authority.

Exit 0 means the observation completed, **not** that maintenance is ready.
A stopped/draining worker, missing installation or blocked/unknown startup
observation remains visible in its component fields. Malformed/unreadable
policy or worker status, invalid account-root binding and unsupported platforms
return exit 1 with `state: blocked` and a reason. Unknown options return syntax
exit 2. Without `--json`, the same object is formatted for reading.

Non-Windows runtimes neither advertise nor dispatch native status; Linux's
private service-observation path is not qualified by this expansion. Consumers
must require the status capability from the actual immutable executing Manager.
Older providers and supported rollback retain capability/ownership observation
and manual updates, but cannot receive this new form. No old form is retired.
This read-only expansion does not establish native worker lifetime or migrate
setup callers.

## Public Windows worker receivers

The executing Windows runtime additionally advertises
`windows-automatic-worker-receiver-v1` through the same version-1 observations:

```text
worktree-manager automatic-updates ensure [--root PATH] [--json]
worktree-manager automatic-updates run [--root PATH] [--json]
```

These are startup receivers, not enrollment or capability probes. They require
the standard operating-system account root and reject conflicting home,
installation-context or agent-home overrides before locks, daemon admission or
listeners. A missing, disabled or external-owner policy returns a successful
no-op without creating worker state. Malformed policy is a visible failure.
An active Manager policy uses the existing enrollment lock and ensure owner,
or runs the existing worker with its exclusive lease and factory custody.
No new process launcher, update executor, scheduler or implicit consent is added.
The internal `run --standby` form preserves the existing 32-character lowercase
hexadecimal handover identity. Unknown options and invalid identities fail
strict parsing before dispatch.

Finite outcomes declare `copilot-extensions.automatic-update-worker`, version 1,
with `root` and the existing policy/worker fields when available. Pre-effect
refusals return `state: blocked`, a reason and exit 1. Ensure returns exit 1
for blocked or unverified readiness, never turns partial activation into
success, and retains original unresolved-cleanup exceptions. Active `run` is
long-running and returns the worker's actual exit code; it does not print an
immediate readiness result. `--json` selects finite-outcome formatting, not a
new worker protocol.

Non-Windows runtimes do not advertise this capability and refuse these
receivers before policy or native startup inspection. Linux startup observation
and lifecycle qualification remain separate; this expansion does not expose
the private Linux status/register path. Consumers must select the actual
immutable runtime and require this capability before emitting the new forms.
An older provider or supported rollback without it retains read-only
observations and manual updates, but cannot receive these startup commands.
Setup callers are not migrated by this provider expansion, and no
old public form is retired. Native Windows lifetime and installed acceptance
are not established by parser or unit-test coverage.

## Public Windows enrollment controls

The executing Windows runtime separately advertises
`windows-automatic-enrollment-receiver-v1`:

```text
worktree-manager automatic-updates enable --project NAME [--interval-seconds N] [--root PATH] [--apply] [--json]
worktree-manager automatic-updates enroll --harness NAME --project NAME [--interval-seconds N] [--root PATH] [--apply] [--json]
worktree-manager automatic-updates disable [--root PATH] [--apply] [--json]
```

Without `--apply`, these return a policy-validated plan without locks, installed
peer probes, startup registration or policy writes. Manager enrollment requires
an explicit registered project; there is no ambient/default project guess.
Applied controls reuse the existing admission owner and its transaction.
User disable still wins over trusted setup enrollment before binding or peer
probes; explicit user enable remains a separate choice. Disable does not
require an Engine or startup capability and retains its written preference
when legacy verification remains blocked. Unknown per-command flags are
syntax errors, not ignored enrollment options.

Finite results declare `copilot-extensions.automatic-update-enrollment`,
version 1, independently of package versions. Existing plan/policy/startup/
worker fields and actual exit semantics are retained. A partial application
reports its changed policy and blocked readiness, never convergence; original
unsettled-cleanup resources still propagate instead of becoming retry permission.
If startup or worker observation raises after consent, public error JSON retains
the committed policy, completed startup result when available, and failing
`stage`. It does not claim an unknown worker result. Private adapter output
remains unchanged.
Non-Windows receivers refuse before dispatching the private adapter. Capability
and ownership observations remain pure on every platform.

Before Windows Manager consent, the existing update-admission transaction
queries the **selected installed Manager**, not this caller's newer payload,
using its retained immutable command's pure `capabilities --json` form. It
requires the version-1 observation contract and Windows worker capability.
Unknown/older providers, malformed or duplicate fields, nonzero exits and a
selection change refuse before consent or startup; no effectful fallback is
tried. The existing caller-owned process primitive bounds this explicit
observation to 60 seconds including cleanup/response reserves and 64 KiB streams.
After the Engine/Machines probes, admission acquires the installer's existing
selector-publication lease without waiting and revalidates the observed
selection. That same lease protects consent through startup/ensure settlement;
a concurrent self-install or rollback cannot change the startup selection in
that interval. It is not held during capability or peer probes and introduces
no second publication owner. A busy publisher defers enrollment, not manual
installation or updates.
It runs once per applied Manager enrollment, not during previews, disable,
manual updates, hooks or worker polling. Native cold/warm latency remains
unmeasured; the timeout is a containment bound, not a passing latency budget.

The provider sequence is additive: worker support precedes these enrollment
controls, and a future setup caller must require the actual selected enrollment
capability before invoking them. Supported rollback without enrollment support
retains observations and manual updates, but refuses new enrollment syntax.
No old form is retired, no setup preference is applied automatically, and
neither source publication nor capability discovery authorizes a host change.

## Installed support before enrollment

The callable enrollment adapter now requires actual installed execution
support before publishing a Manager owner. Under its existing dedicated
admission transaction it selects the installed Engine's exact invocation and
queries the existing `update --inventory --json` contract, version 1, for the
chosen project. The response must name that installation in `execution_source`
and declare both `queued-automatic-ownership/v1` and
`borrowed-engine-automatic-ownership/v1`. A selection change during observation
refuses enrollment. A newer Manager/Machines payload or package version is
not evidence that this separately selected Engine enforces ownership.

This one observation uses the existing Engine JSON client, a 60-second timeout
and its 1 MiB JSON-size validator. It runs once per explicit Manager enrollment
attempt, not on worker polling, launch, hooks or ordinary manual updates.
Selection is resolved before and after the probe; no new cache, per-project
fan-out, retry loop, executor or updater-lifetime lease is introduced. The
dedicated admission transaction remains held during observation, so a competing
admission defers rather than publishing an owner from stale evidence. Native
cold/warm latency for this composition is not established by unit timings.

When Machines is installed, its existing
[`fleet-update inventory` contract](../../plugins/agent-machines/docs/resources.md#fleet-update)
must additionally declare the guarded self-sweep, runtime repair and fleet
registration capabilities. Every required scheduler observation must be
explicitly complete; an `adoption_ready` summary cannot override unknown or
incomplete artifact evidence. Older providers without those declarations name
the missing support and canonical update path before consent is written.
Additive response fields remain ignored; package-version equality is not used.

The sequence is provider-first: Machines expands version-1 inventory with
additive support names; this adapter consumes them conditionally when that
provider is installed and separately checks the actual Engine for Manager
enrollment. Older callers retain the original inventory fields. Rollback
without required support refuses this new enrollment, not manual installation
or update. Optional Machines absence still uses the separate legacy handover
path rather than becoming an unconditional dependency. Disable and selecting
an external owner do not require a Manager Engine; they retain their existing
legacy handover checks.

The source-delivered optional-peer fallback below is an absence-only baseline,
not native/installed acceptance or retirement admission. Native qualification
and setup-caller migration remain separate. Public read-only observation and manual update
admission remain unchanged.

## Optional Machines absence

An installed Machines provider remains preferred. An unavailable runtime with
existing installation markers is not optional absence, including dangling
markers. Inaccessible metadata and orphaned sweep locks require verification
rather than falling through to a scheduler probe.

When Machines is genuinely absent, Linux uses one bounded, read-only observation
child from the executing Manager generation. It uses the retained runtime
launcher for an installed application/legacy slot, or the isolated interpreter
module path outside a slot, and verifies the returned module origin. It does
not consult a newer payload, invoke an ambient command or provision a runtime.
Missing or mismatched helper code refuses observation, never retries the old
`systemctl show` path. That command can load a unit and is no longer used.

The child addresses `/run/user/<uid>/bus` explicitly, authenticates normally,
and sends only non-activating D-Bus reads to the selected account's manager.
It binds the manager owner/account and `UnitPath`, asks `GetUnit` for the
fleet and self sweep service/timer names, and rechecks the owner/search path.
Only explicit `NoSuchUnit` replies establish unloaded-name absence. Every
loaded unit blocks this fallback, even if it might be inactive: the fallback
does not infer inactivity, cached-definition ownership or permission to retire
it. Permission, transport and malformed responses remain unknown.

Filesystem inspection includes the manager's actual search roots, normal
home configuration and a declared XDG configuration root. Stored units,
drop-ins, relevant aliases and activation entries block handover. Directory
changes, dangling configuration ancestors and unreadable locations refuse
instead of becoming absence. Scanning is limited to the unit directories and
one level of activation directories, with an aggregate 16,384-entry budget;
it is not a recursive home/filesystem walk.

The existing D-Bus library can block in its constructor before async connection
setup, and filesystem reads can block too. Therefore async timeouts alone are
not the outer lifetime bound. The existing caller-owned process primitive
contains the whole observation with a ten-second budget, response/cleanup
reserves and 64 KiB stdout/stderr limits. Inside that boundary, manager reads
share a five-second observation budget and connection cleanup is verified.
There is no helper daemon, schedule, updater, retry loop or new lifetime owner.
Unconfirmed process cleanup propagates its original owned exception/resources
instead of returning absence or starting another observation. Disable retains
its written user preference even when later legacy cleanup remains unconfirmed.

Windows and other unqualified fallback platforms require qualified installed
inventory; they do not issue a broad PowerShell task query or treat unavailable
observations as absence. This is a declared automatic-enrollment limitation,
not a manual installation/update veto or a new unconditional Machines dependency
on supported Linux absence paths. The original Windows lifecycle qualification,
setup-caller wiring and actual installed acceptance remain separate.

## Update receiver contract

The existing `worktree-manager update` receiver accepts explicit automatic
intent through `--automatic-trigger manager|external|legacy-agent-machines`.
On a new application footprint, Manager uses the verified selected Worktrees
application engine even when the caller did not enter through an Engine
frontdoor. It does not substitute a retained legacy engine for a missing or
unowned selected application. If `AGENT_HOME` selects the application under a
different state home, Worktrees must also be opted in under the receiving
process's user profile. Manager refuses inconsistent opt-in before launch
instead of changing that profile or its credential lookup.
External intent also requires `--controller <name>` matching the selected
external policy. The installation-local policy contract remains
`copilot-extensions.automatic-updates`, version 1. This expands the receiver;
it does not migrate any independently installed caller or advertise enrollment
support through the global help marker yet.
Shared option parsing refuses receiver-only automatic triggers and explicit
`--unattended` unless the installed receiver opts into its admission contract.
Ambient unattended-only bootstrap submissions also refuse instead of losing
their intent. Fresh construction does not gain these forms merely by sharing
the parser. Existing manual/control handling and the retained legacy `--auto`
baseline remain supported, including its automatic hold. Supporting the new
intent through fresh construction remains later integration.

The durable request retains the original automatic intent, normalizes it to
noninteractive `--auto` execution and marks it as non-repair. A borrowed
execution restores that retained origin before admission; conflicting origin or
controller values refuse rather than silently changing the request's meaning.
Targeted and project-controller routes share the same admission boundary and
consume Manager-only flags before forwarding the supported engine arguments.
Admission custody is released before an engine can call Manager back.
Retained automatic intent is also admitted before applying toolchain request
configuration, under the same short preparation transaction. A disabled owner
or mismatched controller cannot write toolchain configuration first.
Explicit `--unattended`, ambient unattended intent and legacy `--auto` requests
all enter the durable Manager receiver before either immediate-engine shortcut,
even when no toolchain configuration is selected.

Absence of the new trigger retains manual intent. Existing `--auto`, update
observation/recovery modes and targeted engine syntax remain supported with
their previous meaning. Explicit manual updates do not need automatic consent.
Unknown arguments and invalid combinations still fail strict parsing. No
effectful new-form invocation is retried using an older form.

Unattended execution scrubs ambient session credentials and transport overrides,
restores the request's validated provider/installation context and preserves its
existing telemetry ownership. Completion publishes the shared `schedule` trigger
with automatic origin as a separate event; it does not invent a new telemetry
enum. Automatic completion never publishes persistent Python PATH, including
the split and equals forms of the trigger option.
Targeted history resolves each distinct saved context once per refresh, not once
per historical request. A saved engine command override without a retained
installation identity is reported as unknown rather than attributed to the
default installation; this does not change update execution or its override.

Existing consumers must continue their supported baseline until they negotiate
the selected executing generation's receiver capability. The
[fleet compatibility caller](../../plugins/agent-machines/docs/architecture.md#compatible-manager-update-executor)
does so within its existing command budget; other consumer migration, actual
updates and native installed acceptance remain separate work.
Receiver discovery does not establish enrollment support.
Package version equality is not capability evidence.

## Worker lifecycle

Startup APIs have real effects when explicitly called by an authorized consumer.
They are not safe diagnostics to run against an arbitrary installed root.
Windows startup is scoped to the current user's logged-in session, not a
logged-out or pre-logon service. Linux/WSL startup requires a running user manager
and distribution; no linger setting is configured. A worker preserves an active
update that exceeds its observation budget rather than killing an installer.

Healthy worker polling reuses immutable-slot validation while the selector's
file identity and metadata are unchanged. Selection observation runs off the
health-server event loop; selector changes invalidate the cache. Actual command
launch and handover still perform full selected-slot validation independently.

An unconfirmed successor-launch failure retains its native process/error custody
and original instance receipt. Its diagnostic pointer survives worker resumption;
another replacement is refused until the recorded native identity is gone and
the existing instance owner confirms settlement. Missing identity remains
unknown, not permission to guess a PID or retry a launch. The exact-instance
settlement observation is non-terminating and bounded; this adds no cleanup
daemon or manual-installer veto.

Initial ensure and successor creation use that same gate in `spawn_worker`.
Before native creation it writes `launch-custody.json` in the installation's
automatic-update state directory, with schema
`worktree-manager.automatic-update-launch-custody`, version 1. A dedicated
launch-admission lease serializes creation; it does not own the update queue or
installation transaction. Successful creation remains `pending` until matching,
authenticated readiness transfers custody, or native exit and exact-instance
settlement are confirmed. A readiness timeout resumes observation of that same
launcher on the next ensure, including after the original caller exits.
Another worker's liveness does not release it. Unconfirmed creation/cleanup retains the
original process and receipt plus its resumable pointer. If failure metadata
cannot be completed, the earlier reservation still prevents a second launch.
Malformed or incomplete custody is not silently discarded and has no expiry.
An initialized worker can adopt its own initial pending record when preparing
handover if its ensure parent exited before acknowledging readiness. Candidate
handover acknowledges the same process identity before promotion. The factory
owns that durable lifecycle once; worker diagnostics do not replay an already
consumed settlement as a separate authority.
Readiness transfer and confirmed cleanup persist an attempt-scoped acknowledgment
before removing the shared reservation. Other observers, including the original
caller, reconcile their retained handles against that acknowledgment. A missing
reservation alone never releases local custody. Acknowledgments remain in
`launch-acknowledgments/<attempt>.json` so a delayed caller can reconcile even
after a newer attempt begins; they are not expiry-based launch permission.
If reservation removal fails, retries require an acknowledgment matching the
entire retained reservation and finish that removal without repeating consumed
cleanup. Native child exit alone does not confirm instance settlement, even
when the launch provider reports its process cleanup complete.
An ordinary provider error can release its reservation only when it explicitly
confirms both non-creation and completed cleanup; exception class or error text
alone is not that evidence.

Shutdown closes admission for new cycles and successor promotion, including
after awaited observation/preparation. A prepared standby does not infer a
handover from a released scheduling lease: it also requires the predecessor's
nonce-, worker- and runtime-matched commit in the existing worker snapshot.
Aborted/recovered handover clears that commit. Active installer work still drains;
shutdown does not kill it or rewrite the user's maintenance policy.

## Validation scope

The focused Manager packet is `test_automatic_updates.py`,
`test_automatic_updates_autostart.py`, `test_automatic_updates_enrollment.py`,
`test_automatic_updates_legacy.py` and `test_automatic_updates_lifecycle.py`.
The receiver integration adds `test_automatic_updates_telemetry.py` and
`test_automatic_update_python_path.py` alongside the existing update,
durable-request, targeted-inventory and Python completion suites.
`test_automatic_updates_observation_cli.py` exercises the real public dispatcher,
default-off and invalid policy observations, strict refusal of effectful verbs,
and subprocess execution without creating an installation root.
`test_automatic_updates_capabilities.py` exercises current/prior inventory
providers through a real strict parser/process, unsupported metadata, wrong
installation identity, selection changes and truthful pre-enrollment refusal.
Enrollment tests retain transaction exclusion and prove support failures
precede legacy inspection, policy publication and startup.
`test_automatic_updates_absence.py` exercises the real D-Bus message types through
a private fake bus, filesystem/alias/shadow evidence, changed manager identity,
permission failures and strict helper parsing. It is Linux-only.
`test_automatic_updates_absence_transport.py` covers same-generation launch,
finite transport bounds, malformed/wrong-origin responses and retained cleanup.
Its contained real Linux process control verifies that a blocking observer
cannot outlive the caller's actual budget; it never contacts an account bus.
Run it with the [repository test runner](../../docs/testing/the-turn-key-runner.md).
It exercises actual policy files, lock contention, private liveness sockets and
startup/handover control flow. Native service, registry and launcher effects use
inert fixtures. Windows-shaped fixtures on Linux are not Windows qualification.

Installed dispatcher execution, real startup after caller exit, installation
replacement and unchanged/advancing maintenance cycles require their separate
native integration controls. Passing this packet does not enable enrollment or
qualify those effects, and it does not enlarge required unit-only CI.
