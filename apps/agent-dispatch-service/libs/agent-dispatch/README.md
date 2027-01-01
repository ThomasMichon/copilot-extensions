# agent-dispatch

Start with [how an automated task runs](../../docs/agent-lifecycle/README.md)
for the cross-plugin map, or the [Dispatch state model](#state-model) for
the difference between a task, a reservation and a worker.

### `[DATA]` / `[PROC]` CLI Convergence (`agent-cli-core`)

Behind KillSwitch GUID `3f7a1c84-5e29-4b10-9d63-8a4e2f7c1b50` (and subsystem
`agent-dispatch`):
- **`[DATA]` streaming (`--format {table,json,jsonl}`):** `list`, `inbox`,
  `find`, `sweep`, `show`, and `events` emit NDJSON (`jsonl`), human tables
  (`table`), or default pretty JSON (`json`).
- **`[PROC]` previews & idempotency:** `create`, `propose`, `claim`, `bind`,
  `complete`, `yield`, `release`, and `abandon` support `--dry-run` plans;
  `create --key <k>` enforces OS-locked SQLite-WAL receipt replay with
  coordinator `lookup_dedup` reconciliation (`created: false` on replay); and
  `bind <id> --allocate` binds a task and records outbound claims on
  `$CE_PARENT_CLAIM_REF` plus `$CE_JOB_ID` emergent artifacts.
- **Noun-verb & `MIGRATION_MAP` re-learning:** `task <verb>` routes to canonical
  task commands, while legacy aliases (`enqueue`, `task-list`, `task-create`,
  etc.) emit `[CLI-RELEARN]` on `stderr` and forward automatically.

See the [configuration reference](docs/configuration.md) for coordinator
environment, reusable registrar/identity fields and configuration boundaries.
Windows scheduling is optional and separate from service capability; see
[scheduling and classic-lane readiness](docs/windows-scheduling.md).

Payload-local and installed compatibility command gates admit their selected
completed application environment through prepared-only exact UV selection.
The PowerShell gate uses the existing bounded native capture owner, independent
of the declared bootstrap interpreter. Missing UV or admission support refuses
application entry without acquisition or a new self-provision attempt. Current,
last-known-good and newest-complete selection, configuration-only telemetry,
readiness isolation and native argument/stdio/exit behavior remain unchanged.

The native gates record failures through the packaged command-evidence helper;
ordinary module forwarding uses the same selected interpreter and packaged
archive. Readiness retains its isolated probe. Windows application entry and
error-report scopes are supported; the POSIX automatic report worker stays
disabled. Missing evidence assets warn and retain the original dispatch path,
not runtime acquisition. These records establish local observations, never
coordinator or backend acceptance.

The POSIX focus-guidance contributor reuses the payload's declared, prepared
managed bootstrap interpreter for its isolated JSON readers. It never searches
PATH for Python or acquires an interpreter. Missing prerequisites retain its
quiet unavailable result; the existing opt-in, native PowerShell contributor
and session-writer deadline remain unchanged.

`telemetry hourly --hour YYYY-MM-DDTHH:00:00Z` exports a bounded, privacy-reduced
hour from the existing retained telemetry namespace without starting the
coordinator, capture or a schedule. Its selected runtime ships the optional
[hourly reporting declaration and protocol](../../libs/process-telemetry/hourly-reporting.md);
unknown coverage is not service health or an active-agent count.

The optional [consumer telemetry command](docs/consumer-telemetry-command.md)
routes existing lifecycle and producer-fence observations to an independently
owned receiver through explicit coordinator admission. It preserves legacy
sinks and does not install a daemon or choose a backend.

Sustained role charters that may use Dispatch as one adapter, such as
sustained pull-request review (`agent-roles:review-pull-requests`) and fleet
progress monitoring (`agent-roles:monitor-agent-fleet`), live in the separate
`agent-roles` plugin. Dispatch is not required to run them.

Task and coordination skills:
[agent-dispatch](skills/agent-dispatch/SKILL.md),
[pick-and-claim](skills/pick-and-claim/SKILL.md),
[auditing-worktree-conclusions](runbooks/auditing-worktree-conclusions/RUNBOOK.md),
and [troubleshooting-agent-dispatch](runbooks/troubleshooting-agent-dispatch/RUNBOOK.md).

Native `uninstall` removes named runtime slots, snapshots, selectors, generated
helpers and service launchers while retaining task databases, supervisor
profiles, environment configuration, endpoint receipts, logs and unknown files.
`--purge` / `-Purge` remains explicit and retains transaction coordination;
dry runs are non-mutating. Foreign manifests, linked roots and unclassified
runtime consumers refuse removal. Windows daemon attribution requires both
the installation executable path and the expected module/subcommand.
Canonical batch-removal custody covers runtime generations, snapshots and
redirect publication through finite cleanup; released lease files remain
without being mistaken for contention. See the
[install contract](../../docs/install-contract.md). Native adapter fixtures do
not establish whole-suite removal around a live session or retained transport.

A **portable agent task-queue + per-host coordinator**. It lets multiple
Copilot CLI agents (worktree sessions, bridged sub-agents, scheduled/reactive
producers) coordinate work through a single, low-latency authority -- instead of
racing each other through `origin/master` pushes or needing a dedicated user
account per agent.

agent-dispatch owns the **durable task loop**: queued intent, deduplication,
atomic claims, routing, retries, supervision, and terminal task state. It does
not own generic process/service lifecycle management, live conversational
control of an agent, or the decision to delegate a bounded subtask. Use
agent-bridge for live cross-boundary conversation and steering. This capability
does not prescribe whether arbitrary work should be delegated.

Each queue operation owns a short-lived SQLite connection. Leaving its context
commits or rolls back the transaction and closes the connection immediately,
including on commit failure. Setup failures also close the connection; resource
release does not depend on garbage collection.

Held housekeeping on a completed task has a separate preview-first
[`reservations retry-cleanup` recovery flow](docs/cleanup-recovery.md).
It preserves failure and attachment history and never rearms completed work.

For bounded task evidence and distinct assignment-detach, Proposed/Queued
reset and original-wake reconciliation, see [task recovery](docs/task-recovery.md).
These controls do not stop agents, erase unknown sends or authorize live recovery.

Task-backed context handoffs retain an exact creator binding in existing task
metadata. Their nonblocking terminal hook and explicit `handoff-claim` retry use
the actual task owner and guarded native settlement; unbound legacy tasks stay
protected. Native claim commands explicitly select the qualified creator's
project; they never derive it from where the coordinator was started. See the
[creator-claim contract](../context-handoff/docs/creator-claim-closeout.md).

The optional [execution handoff construction APIs](docs/execution-handoff.md)
define the effect-adapter boundary and durable queue-level admission closure.
They expose no live handoff command, destination activation or acknowledgement;
coordinator authentication, runtime enrollment and final-effect integration
remain unwired. Unconfigured ordinary execution is unchanged.

Internal coordinator deployment accepts optional `conditional`/`routing_dir`
keyword arguments using the shared
[conditional cutover contract](../../libs/zdd/README.md#conditional-owner-operation-partial-lifecycle-support).
Only adopter-captured effective configuration and credentials may drive this
operation; it does not overlay caller environment or infer compatibility from
`service.env`. Production capture/attestation remains unwired, so a legacy
coordinator correctly refuses conditional auto-retirement. Ordinary deployment
is unchanged, and health attestation must honor configured coordinator auth.

> **Status: installable runtime.** This ships the queue **engine**
> (`agent_dispatch.queue`), the per-host **coordinator daemon**
> (`agent-dispatch serve`), the **`agent-dispatch` CLI**, **local MCP tools**
> (`agent-dispatch mcp`), a **lifecycle installer** (marketplace-registered;
> `scripts/install.sh` / `scripts/install.ps1` --
> `stamp|provision|install|update|status|start|stop|uninstall` -- stamp a
> self-provisioning binstub, then deploy a versioned venv + binstub + deploy
> manifest), an **SSE event stream** (`GET /events` /
> `agent-dispatch watch`), **agent-bridge spawn** (`create --spawn`), and a
> label-gated **embody supervisor** that can run locally or fan bodies out to a
> remote host pool (`supervise --pool`, with `--headless` for headless
> agent-bridge ACP fleet bodies). On its
> deploy machines the coordinator installs by default and auto-starts as a
> service on both platforms: a **systemd user unit** (Linux) and a **Windows
> Scheduled Task**.

## Task categories

For opt-in user-level tracing of the existing ordinary Bridge CLI launch
boundary and exact-prefix manual diagnosis, see
[launch debugging](docs/launch-debugging.md). Tracing defaults off and never
changes launch or task ownership behavior.

Task purpose is an orthogonal [work/maintenance category](docs/task-categories.md):
compatible creation defaults, before-limit selection, independent Tasks and
Maintenance tasks pivots, full evidence inspection and preview-first historical
classification. Category separation never prunes task history.

## Standing charters

[Standing charters](docs/standing-charters.md) are durable, revision-fenced
tasks for continuing lanes of responsibility. They are reconciled and governed
only through control-authorized `agent-dispatch standing` commands, may parent
ordinary finite tasks, and are never completed or launched by finite paths.

## Offline CI repair construction

The optional [verified-failure emitter](docs/ci-repair.md) reuses the existing
leased emitter, coordinator dedup and headless container dispatch. It is OFF
by default. A separately reviewed admission adapter must verify the CI source,
attempt policy and independent venue authentication; a signature/issue label is
not authorization. Container selection and charter selection remain distinct.

## Task-only worker client

A trusted supervisor can give an isolated worker a coordinator-issued task
grant without handing it the fleet bearer or control token. The CLI accepts
four explicit projection fields: `AGENT_DISPATCH_TASK_TOKEN`,
`AGENT_DISPATCH_TASK_ID`, `AGENT_DISPATCH_TASK_URL`, and
`AGENT_DISPATCH_TASK_WORKER_ID` (or the corresponding global flags
`--task-token`, `--task-scope`, `--task-url`, and `--task-worker`).
For renewable projections, substitute `AGENT_DISPATCH_TASK_TOKEN_FILE`
(`--task-token-file`) for the token value. It must name an absolute path to
a private regular UTF-8 file containing only the printable ASCII token
(at most 8192 bytes). Directories and named pipes are refused. Each CLI
invocation reloads it; the trusted supervisor should replace it atomically.
Direct and file credentials cannot be combined, even if one is empty.
Any supplied field selects task-only mode; an incomplete projection fails
closed rather than falling back to ordinary coordinator discovery. Global
options require their full spelling, so task-worker flags do not intercept
existing subcommand flags such as `claim --task` or `doctor --task`.

Only `show`, `payload`, `start`, `progress`, `heartbeat`, `complete`,
[`relevance-closeout`](docs/relevance-closeout-worker.md), and
`abandon --permit` are accepted, for the projected task only. `show` returns
the authorized task snapshot without separate progress-history, attachment,
or worktree-tracking reads. `heartbeat` retains its explicit worker positional;
other owner verbs use the projected worker when omitted. Task abandonment
reports the worker's own failure directly, not a fleet/session cleanup request.
Fleet/history/cleanup options are refused. The coordinator independently
checks the signed task, owner, session, generation, expiry and fencing epoch
on every request; terminal transitions invalidate ordinary task authority.
The captured-original-owner closeout routes retain their documented exact
acknowledgement-replay exception, not generic terminal-task access.
Task-only `start` uses the already-bound native session and never returns a
new credential; grant renewal remains a trusted-supervisor operation.
The coordinator's fencing floor is retained in the task queue database.
Coordinator presence expiry, deregistration, demotion and process restart do
not restore superseded grants or permit epoch-zero renewal after federation.
An untouched standalone queue still uses epoch zero.
HTTP-backed leases read that floor through `/directory/fencing-epoch` before
takeover, even when `/directory/coordinator` has no live entry. An older
authority lacking the retained-floor endpoint must be upgraded before a new
coordinator/standby lease can safely activate; unavailable or malformed floors
never downgrade to epoch zero. Existing live-presence discovery remains unchanged.
An observed higher floor revokes an active lease before any discovery-outage
renewal fallback. A discovery-only outage at the same floor still permits
heartbeating the already-held lease.

This client pins the supplied HTTP(S) endpoint and sends only the task header.
It does not discover endpoints, autostart a service, resolve machine identity,
fetch ambient credentials, use environment proxies, or follow redirects.
Explicit fleet credentials, `--shared`, and a different `--url` are rejected.
Python callers can likewise use `DispatchClient(url, task_token=grant)`;
the server denies every route outside task authority. Credentials must not
appear in task payloads, prompts, public metadata, or logs. Automatic supervisor
delivery and renewal are not yet wired by this client boundary.

Trusted supervisors can call `DispatchClient.task_grant()` or control-authenticated
`POST /tasks/{id}/task-grant`, supplying `worker_id`, `owner_session_id`,
`expected_generation`, and `expected_epoch`. The coordinator returns a
short-lived `task_token` and its `expires_at` only for that current held
incarnation. Renewal changes neither ownership, generation, status, nor the
task lease; it does not call `start` or bind a session. The response is
non-cacheable and no grant is stored in the task, event stream, or audit trail.
The ordinary fleet bearer and task-only tokens cannot authorize this route.
Supervisors retain the control credential and signer stays on the coordinator.
Token-file delivery must remain private to the exact worker incarnation:
use a supervisor-owned, worker-read-only file, not a peer-visible or
worker-writable shared mount. This client loader does not establish container
isolation or schedule automatic renewal on its own.

## Install

Ordinary Dispatch clients without a retained application slot or an explicit
`AGENT_DISPATCH_INSTALL_DIR` or `AGENT_DISPATCH_HOME` use the selected
footprint for queue, rendezvous, and registrar state. Scoped application
roots keep their paired Worktrees registry. Explicit state and registry
overrides remain in effect; selecting a footprint does not migrate state.
Opted-in WSL clients look for the Windows rendezvous file under the mounted
profile's selected footprint unless `AGENT_DISPATCH_WINDOWS_RUN_DIR` is set.

Dispatch's direct startup resolver accepts both flat versioned environments
(`versions/<version>/bin|Scripts/python`) and physical application environments
(`versions/<version>/.venv/bin|Scripts/python`), preferring the latter within a
slot. Current-version, last-known-good and complete-slot fallback order is
unchanged. UTF-8 markers may include a Windows BOM; redirected slots and
environment directories are refused. This does not change daemon cutover.

The legacy PowerShell session-start check also recognizes a healthy current
nested environment without a root `.venv` link. It uses the canonical resolver
in read-only mode and accepts only that exact selected nested path; incomplete,
stale or fallback-only selections do not suppress reconciliation. Existing flat
and root-link handling is unchanged.

Runtime identity also recognizes flat or nested `.venv` reconstructed slots
with an exact package-qualified repair suffix, as well as Source profile and
repair suffixes. An installed standalone wrapper supplies the package
version only when its own physical Source slot matches; unrelated wrapper
metadata cannot override the plugin version. A Dispatch process loaded from a
physical application environment selects relaunches from that application's
`current-version`, not from a separately configured data root. Missing selection
refuses rather than silently choosing last-known-good or another installation.
These identity/selection controls do not establish application staging,
installed readiness, coordinator replacement or release acceptance.

Passive coordinators leave rendezvous and running-version records with the
incumbent until they observe active-route ownership. Before ownership, their
HTTP surface admits only health and cutover lifecycle controls; queue requests
return 503. Liveness, orphan, handoff and worktree-status reconciliation also
recheck ownership before mutation, including between GC subpasses. These
source controls do not qualify native replacement or installer startup.

Generated application startup now has a strict `__source-start` receiver.
It requires the selected, complete physical Source slot and uses the existing
guarded cutover owner, authenticated application health, native process birth
and effective database/configuration identity. A healthy unchanged owner is
reused. Supervisor startup goes through the existing singleton/cohort owner
and requires its selected native runtime status; unknown declaration sources,
classic-mode migrations and unconfirmed readiness fail rather than report
installation success. A committed cutover with an unsettled startup result is
not proof that the incumbent or selectors were restored.

Selected, complete physical Source or repair generations also provide
`python -m agent_dispatch.coordinator_observation --probe` and `--apply`.
The version-1 `agent-dispatch.coordinator-serving-observation` JSON contract
reports a verified local serving generation, an evidenced inactive state, or
an explicit unknown result. Observation checks routed process liveness and
birth, effective configuration and route identity. The version-1 behavior
fingerprint covers sweep cadence, orphan grace and handoff-fallback settings
without including credentials. A relative database path is compared against
the coordinator's installed working directory, not the invoking shell; an
incumbent using a different database is not admitted. An incumbent lacking or
differing in the fingerprint is not reused, even when its code generation
matches; a verified owner can instead be transitioned to the selected
configuration. Health reports
whether data authentication is required and whether the request matched the
actual data token, without exposing credentials. When a token is configured,
an unauthenticated health request must also be rejected. An older owner without
the match signal can be admitted for guarded replacement but is not reported
ready or reused. A data token equal to the control token is invalid; replacement
fails without disturbing the incumbent. Legacy discovery or an unverified
endpoint is not treated as inactive. Local control uses loopback without
environment proxies and does not pass update-driver custody to the daemon.
For `localhost`, observation uses the same resolved address family as the
service bind; inactive checks also refuse an IPv4 or IPv6 legacy listener.
Probes refuse a pending cutover breadcrumb and report the start-lock path
resolved from the captured service environment. That path is coordination
information, not evidence that a caller holds the lock or may alter selection.
`--apply` reuses the existing guarded coordinator cutover without starting an
absent service or running broad reaping. It rechecks incumbent liveness before
spawn and bounds each native routing-lock wait by the requested timeout. It
uses asynchronous self-retirement only when the incumbent reports that its
retirement loop is enabled and armed. Otherwise it drains and shuts down the
exact predecessor without force after the successor serves, retaining committed
recovery evidence if predecessor exit cannot be confirmed. It does not update
the supervisor or claim suite-wide readiness. Older runtimes
without this module remain unchanged:
callers must establish support before invoking the new form and must not replay
an effectful request through another command after an uncertain result.
`agent_dispatch.config.coordinator_start_lock_path()` resolves the same native
start/cutover lock used by serve and deploy; the pathname alone is not custody.

Source validation compares the actual installation identity and normalizes
equivalent Windows extended-path spellings without relaxing module containment
or redirected-slot refusal. Supervisor intent is captured before coordinator
publication: foreign scopes, unknown declarations, classic child profiles and
invalid poll intervals fail before replacement. A modern cohort does not
implicitly opt into the legacy environment bridge.
Unreadable, malformed or wrong-type supervisor configuration also refuses
preflight; only genuinely missing optional files/directories count as absent.

An enabled user-mode Source supervisor prepares independently before it takes
the original singleton scope. Its existing status format is published at an
instance-specific path under SDK artifact custody only after selected-slot,
cohort, governance and authenticated data-access checks. It does not reconcile
or claim work before singleton admission. The outgoing supervisor retains its
lock while preparation, units, futures or native executor workers remain
unsettled; a process PID or SDK `running` record alone is not readiness.
Currentness also requires a completed cycle from the selected native owner.
Unconfirmed legacy declaration sources and native-service-owned transitions
remain explicit holds rather than an invented readiness or service manager.
Selection changes settle the exact owned candidate and local retirement work
before retargeting or resuming the original owner. Unknown creation outcomes
remain held; discovered peers are never terminated as owned children.
Managed uncertainty continues normal reconciliation before withdrawal.
Confirmed-dead/reused preparation records do not hide a later healthy candidate,
but unavailable identity observations still refuse readiness without deleting
unowned artifacts.
Owned live candidates are cancelled through native identity checks before SDK
settlement; ordinary production cleanup alone is not cancellation. Candidate
exit restores the original owner's admission only after local work settles,
including when selection has not changed. Confirmed non-starts with settled
reservations retry under normal cooldown; unknown outcomes retain their identity.
An update hold at either preparation or pre-release settles only an owned
candidate and local retirement work, then restores the same original owner's
admission/reconciliation without releasing its singleton. A discovered live peer
is retained, never terminated to implement the hold. Native supervisor and child
identities are both preflighted before any cancellation signal.
Retained unknown-launch receipts are re-observed through the SDK. Verified native
exit plus SDK settlement permits clearing the attempt and starting its existing
cooldown; pending, unavailable, foreign or reused identities remain held. Receipt
absence alone is not settlement and the application never deletes that evidence.
The passive application lane requires a profiled nested `.venv`; ordinary Source
layouts retain their existing handoff. Preparation attests machine/environment,
interval and legacy-source mode, which startup must match to its captured plan.
Startup strictly captures `service.env` before planning either service and reuses
that snapshot. Source startup can withdraw a confirmed dead or PID-reused
coordinator of any version through guarded routing CAS, without contacting or
signaling the stale endpoint. It rechecks the exact record and process identity
inside the guard. A cutover breadcrumb or retained previous generation requires
owner-led recovery instead; an unknown process identity never authorizes withdrawal.
Native exit is checked separately from creation time: a retained Windows process
handle can keep the original birth token queryable after the process has exited.
Unavailable mutable status reads retain custody and retry only within the existing
readiness deadline. Persistent I/O reports its reason at expiry; malformed status
still refuses immediately, and no retry treats an unknown observation as absence.

The opt-in Windows `test_supervisor_source_faults_native.py -k installed_supervisor`
lane uses the same canonical profile/native-root inputs as the enabled-master
fixture. A finite controller imports the constructed old slot's code, holds the
real scope singleton, and drives actual prepared successor processes through
withdrawal, selection flap and admission restoration. Test-only worker/cancellation
gates call the original owner methods; production code and immutable slots stay
unchanged. A native creation refusal uses the SDK's process-factory seam and its
real reservation cancellation before a successful normal candidate retry.
The unknown-outcome control is a real leased no-preparation sentinel with an
injected lost reply, not an operating-system permission-denial qualification.
Its continuation follows the same original receipt through natural exit and SDK
settlement, then requires cooldown before a normal prepared-candidate retry.
The fixture also injects update holds at preparation and pre-release after local
withdrawal starts, verifies same-owner reconciliation resumes, and retains an
independently prepared live peer without subject termination.
These controls require qualification against the actual built Source under test;
older live-sentinel-only evidence does not establish that continuation.
`DISPATCH_NATIVE_REMAINING_ONLY=1` skips the already-completed selection/exit cases
when resuming that bounded fixture. Ordinary nonprofile installation remains a
separate native lane; these profiled applications are not reshaped to impersonate it.

`tests/test_source_start_native.py` consumes an explicitly prepared canonical
Source/profile snapshot; it never rebuilds one. Its opt-in generated-frontdoor
checks use private roots and renewed daemon leases. The repair-generation
matrix is distinct from a two-Source update: it exercises the same admitted
wheel/profile closure under canonical repair slots. Preparation time, each
frontdoor's 300-second deadline, native exit and cleanup outcomes remain
separate evidence.
`tests/test_source_caller_job_native.py` separately exercises nested caller-Job
closure, an admitted bounded control and a restrictive outer-Job negative.
Its full installed-owner survival checks require a matching admitted artifact;
the bounded control alone is not application lifetime qualification.
`tests/test_source_ab_native.py` consumes two distinct admitted Git snapshots
for forward/reverse selection, native outgoing exit, held work and data
preservation, construction-failure retry and root-unset global frontdoors.
Pre-startup construction retry is separate from an unknown startup outcome;
the latter is observed and retained without automatic rollback or replay.

Supervisor transitions have a [structured lifecycle audit](docs/supervisor-lifecycle.md)
that separates runtime-slot readiness from service reconciliation and preserves
observed native disablement without guessing its author.

Ordinary supervisor exit, including `once=True` and interruption, retains its
daemon admission, client and singleton until tracked local work finishes and
owned executor threads retire. Borrowed executors are not shut down.
`shutdown()` itself remains bounded; its cached grace verdict is not proof of
later retirement. Committed self-update keeps its existing bounded force-exit
authority. If force-exit returns or is refused, the old admission remains until
local settlement. Committed handoff checks owned worker termination, including
callbacks after a future finishes, within that same grace budget; an unrelated
borrowed idle pool is not a reason to force-exit. Client-close or singleton-release
interruptions cannot bypass retirement, and the first interruption is preserved.
Production receives no new expiry.

[Reversible action controls](docs/action-controls.md) pause automatic resident
self-update without stopping readiness or lane polling. The guide names the
supported boundaries, legacy bootstrap interaction and running-adoption limits.

`agent-dispatch` is a standalone runtime plugin. Enabling the plugin installs the
payload; the session-start hook can **stamp** a binstub into `~/.local/bin` so
the first `agent-dispatch` invocation self-provisions the runtime. Repos that use
agent-worktrees may also machine-gate the runtime and reconcile it automatically,
but that is composition, not a requirement. To install/manage it directly:

With UV, Windows prepares the declared local workspace dependencies in the
root package transaction, matching the POSIX path. Per-package reinstall and
refresh flags, governed dependency policy and before/after build-artifact
scrubbing remain intact. Standalone prerequisite installs remain only for the
non-UV fallback. Supervisor enablement also leaves an already-enabled native
task unchanged; a disabled task still requires a successful enable operation.

```bash
# via the marketplace (once published):
copilot plugin install agent-dispatch@copilot-extensions
# then deploy the runtime (venv + binstub + coordinator service + picker pivot):
bash "$(copilot plugin path agent-dispatch)/scripts/install.sh" install    # Linux/WSL/macOS
# Windows:  pwsh -File <plugin>\scripts\install.ps1 -Action install
```

Agent-facing sessions receive an exact payload-local command through the
session command catalog. That command resolves and, when necessary, provisions
the runtime from its own payload without searching `PATH` for another
marketplace's same-named plugin. The existing `provision` lifecycle remains a
full first-use installation, including the legacy compatibility wrappers and
eligible local services; this adoption changes command selection, not that
installer behavior.

Both the catalog command and stamped global/board commands resolve the addressed
installation through the canonical installation-context helper. A completed
current or last-known-good runtime remains callable in managed-deployment mode.
Cold invocation checks publication permission before tracing, status, locks,
downloads or installer dispatch, and checks it again under the provisioning
lock. Managed, malformed, foreign and unsupported deployment policies refuse
without repair or fallback to another installation. Older admission/resolver
helpers produce an explicit readiness error instead of running an unchecked
installer.

On POSIX, the coordinator unit and both supervisor modes enter the installed
runtime gate. Warm invocation asks PATH `uv` to select the exact completed
environment chosen by the runtime resolver, without downloads or project/config
discovery. It then executes that interpreter in place, preserving the
supervisor's native main-PID ownership; `uv run` would introduce another process.
Service launch never provisions a missing runtime. Use explicit installation
management to prepare it and the service's uv prerequisite. This covers `serve`,
`supervise serve`, and the bare/option-driven legacy `supervise` loop.
Supervisor client subcommands (`register`, `status`, `list`, `remove`,
`daemon-status`, and `override`) retain the ordinary first-use publication
policy above. Native uninstall recognizes both the new root-bound coordinator
gate command and historical completed-runtime registrations; effective-unit
ownership, drop-in and foreign-root refusal remain unchanged.

The POSIX cold policy gate and session-start metadata/readiness readers inspect
their declared prepared uv-managed bootstrap Python through the same packaged
selector. They never run ambient `python`/`python3`, download Python, or borrow
the application runtime. Missing prerequisites refuse before cold provisioning
or background reconciliation; session-start still emits its JSON object.
Only an unmaterialized source installer may use its canonical repository
bootstrap support. Installed commands retain the helper and selector locally.
This changes interpreter selection, not reconciliation-lock ownership.

PowerShell first-use callers retry native Windows sharing violations and POSIX
`EAGAIN` while another owner holds the provisioning lock, then reuse the
owner's healthy runtime without running another installer. Other I/O errors
remain fatal rather than becoming an indefinite contention wait.

An active installation cell or explicitly selected custom root uses its own
healthy runtime, never another root. Cold cell/custom-root provisioning reports
explicit unsupported readiness: Dispatch's native installer still stages under
the default legacy home and scoped service publication is not yet qualified.
An otherwise permissive policy does not authorize using that legacy installer
against a cell. Use the owning installation's explicit management path; this
command-side adoption does not enable a new deployment owner or background
publisher.

An explicit scoped stamp copies its selected-root metadata and runtime helpers,
but preserves existing global primary/board compatibility launchers byte-for-byte
or leaves them absent. Only a default legacy-root install publishes those global
names. Scoped stamping is not proof of isolated staging or service readiness.
Launcher ownership compares actual directory identity, not the case-folded
service-name suffix: equivalent legacy path spellings retain publication, while
distinct case-sensitive directories do not acquire global commands.
The installed admission helpers include the complete SDK, fragments and
caller-lifetime worker bundle, not just shell entrypoints. The global wrappers
therefore resolve policy through their own installed helper files.

The actual process-boundary portfolio is the explicit T3 suite
`libs/payload-invocation/tests/test_dispatch_first_use_publication.py`. Run it
through the repository test runner with `--allow-explicit-tiers`; select
`not cell`, `cell`, or a narrower `-k` expression to keep each job bounded.
The shared OS-contention and unrelated-I/O controls are in
`libs/payload-invocation/tests/test_containers_review_regressions.py`, selected
with `-k "cold_caller or unrelated_io"`. These process-boundary controls are not
part of required unit-only PR CI.
Scoped-stamp ownership and healthy retained-command controls are in
`libs/payload-invocation/tests/test_dispatch_scoped_publication.py`, also exposed
by the explicit `dispatch-binding` manual portfolio described in
[the testing guide](../../docs/testing/optional-dispatch-scoped-stamp-binding.md).

The legacy global wrappers remain explicit compatibility and management
boundaries for callers that do not inherit session catalogs: coordinator and
supervisor services, scheduler/webhook launchers, picker pivots, remote SSH
commands, startup-generated handoff and worker seeds, and committed static MCP launch
configuration. Catalog adoption does not make those callers payload-aware; they
retain their current commands until an attributable launcher contract reaches
each surface.

### Opt-in worktree focus guidance

Repositories can opt into a concise `sessionStart` context kernel that asks an
agent to record substantial operator-led or task-less work before another agent
chooses overlapping work. The project-owned configuration is
`.agent-dispatch/session-guidance.json` at the Git root:

```json
{
  "session_guidance": {
    "focus": true
  }
}
```

`session_guidance.focus` is repository-owned because collision posture is a
project choice. This exact object is the complete schema: unknown keys and
values other than the literal JSON boolean `true` disable the guidance. Missing,
malformed, oversized, non-UTF-8, NUL-containing, symlink/reparse-point, or
out-of-root configuration also fails open. The hook reads the authoritative
`cwd` from a bounded `sessionStart` payload, resolves its Git root in an isolated
Git environment, and emits only when `agent-worktrees` identifies a managed
project and exposes its status core. If agent-worktrees is absent, the plugin
remains fully standalone and the hook emits `{}`.

The guidance asks agents to check `agent-dispatch worktree-status` before
starting new work, resume or claim tasks explicitly assigned to their worktree,
then check `agent-dispatch focus --list` before choosing likely-overlapping
work and advertise their own focus early.
`agent-dispatch focus` is shorthand for writing the same agent-worktrees
status-core summary; agent-worktrees conduct and regular
`agent-worktrees status --summary` remain authoritative for ongoing disposition
and retain their normal cadence. Agent-dispatch maintains no parallel store.

Focus reads take current names from Worktrees' optional version-1
[`reporting_context`](../agent-worktrees/docs/engine-picker-contract.md#live-reporting-context),
not from per-row machine/environment fields. `focus --list --machine <owner>`
selects the serving host's execution owner, not the physical host shared by
native and guest environments. Focus JSON keeps its one-term `machine` owner
and projects the current tuple under `machine_identity` using the shared
dependency-free codec. A rename takes effect on the next read without changing
the rows. Older providers without the envelope use one live `get machine`
probe for the entire local listing and omit the unavailable tuple. An invalid
or unavailable envelope fails visibly before filtering or summary omission;
it never revives stored names or falls back to another identity source.
This changes neither stored worktree records nor task ownership, queues or
transport routing.
Checkout-based PowerShell stamping embeds the codec and rewrites its source
mapping into the standalone snapshot; installer cache refresh includes the
declared library on both platforms.

When an adopting repository enables this opt-in, remove any superseded
hand-written **Worktree Focus** prose from its instructions. This coordination
hint is not a safety policy, so it needs no static fallback on launch paths that
do not load hooks, and adopters should not create a duplicate marked block.

`scripts/install.{sh,ps1}` is a lifecycle manager --
`stamp | provision | install | update | status | start | stop | uninstall`
(`init.{sh,ps1}` is a thin alias for `install`). `stamp` publishes the
self-provisioning binstub + payload marker without building a venv. PowerShell
materializes a standalone snapshot with both installer-engine files and all
declared local libraries; local-checkout stamps use content-addressed snapshot
identities over the materialized tree. Unchanged stamps reuse one snapshot,
while source, engine or library edits publish a new immutable identity.
Ordinary runtime admission also fingerprints the complete package and transitive
declared local-source graph through the canonical construction helper, including
executable-source edits without version changes. It uses the existing bootstrap
TOML parser rather than requiring an additional installed dependency. Missing or
invalid inputs refuse before construction. Exact healthy completed inputs reuse
without rewriting completion; conflicting or unverified completed content,
including historical metadata-only hashes, refuses even under force. Select a
distinct qualified generation rather than retrofitting a completed slot.
Windows runtime builds use the snapshot's own dependency-policy helper for
both the library pre-installs and the selected package extras. This attributes
the copied sources without widening the caller's trusted roots or relaxing
dependency seasoning; a missing snapshot helper aborts the build.
On Windows, `install`, `update`, and `provision` enter the finite native
installation driver before staging. After immutable-slot completion, while its
construction retention remains attached, they adopt the installation's finite
launch broker before selecting the runtime or reconciling services.
`-NoService` skips broker adoption as well as coordinator/supervisor setup.
`status`, `start`, `stop`, and `stamp` do not provision a broker; ordinary durable
launches require prior adoption. Owned uninstall removes the broker contract
before deleting runtime content and fails closed if removal is refused;
`uninstall -DryRun` remains a preview. Retained-runtime `restore` uses the same
native driver with its exact record digest, holds the retained assembly's lease
and adopts before selection. Its already-complete slot must contain the
qualified broker dependencies and retained bootstrap helpers; an older
helper-less assembly refuses rather than being rebuilt or retrofitted.
Delayed same-version local stamps reject a superseded snapshot candidate before
publishing markers or launchers. POSIX
retains its owning-payload pointer. Global compatibility first use primarily fetches and runs the
**upstream installer** (`services/dispatch/bootstrap.{sh,ps1}` on `main`
-- the same Copilot-independent entrypoint the standalone package uses)
rather than relying on the plugin's own already-staged payload; the locally
stamped snapshot is a fallback for offline/network-restricted hosts
(`AGENT_DISPATCH_PROVISION_OFFLINE=1` skips straight to it). `provision`/`install`/`update` build
a versioned runtime under `~/.agent-dispatch/versions/<v>/` (published by the
`current-version` marker), an `agent-dispatch` binstub in `~/.local/bin`, a
deploy manifest, the **"Tasks" picker pivot** (see below), and -- unless
`--no-service` (`-NoService`) -- the coordinator service (a per-host local
coordinator, matching agent-bridge).
`update` is downgrade-guarded (a stale checkout won't silently roll back a newer
deployed runtime; override with `--force`).

For controlled updates that must never fall back to a restart, use
`update --require-graceful-cutover` on POSIX or
`update -RequireGracefulCutover` on PowerShell. The option requires a live,
routed coordinator and a successful cutover with an explicit JSON `ok: true`
and zero exit status. Missing routing, failed execution or ambiguous output
fails the update before coordinator restart/legacy process retirement and
supervisor reconciliation. The default update behavior is unchanged. This is
not a build-only or transactional rollback option: the candidate runtime,
launchers and manifest may already be selected/published when it fails.
Inspect routing, resident processes and runtime selection before recovery;
do not blindly retry or revert database files. The option is valid only for
`update` without `--no-service` / `-NoService`.

For an explicitly authorized historical restoration, capture the currently
selected immutable marketplace assembly **before** changing it:
`python scripts/retained_runtime.py capture --root <runtime-root>` emits a JSON
record to save in a private operator-owned file. It binds the original manifest,
payload and completed slot by content, rejects editable dependencies, and does
not copy or modify the runtime or database. Retain the payload and slot; this
record is not an archive or a schema-compatibility certificate.

Use the **current guarded controller**, not the historical installer:
`bash scripts/install.sh restore --retained-runtime <record> --install-dir <runtime-root>`
or `install.ps1 -Action restore -RetainedRuntime <record> -InstallDir <runtime-root>`.
Restoration holds the runtime manager's retention lease through the full
operation, checks the retained bytes again, skips construction/completion-marker
rewrites and GC, restores the original deployment manifest and payload selectors,
and refreshes launchers, native service definitions and the configured supervisor.
Its coordinator cutover is always strict; failed or ambiguous cutover never
falls back to a restart or supervisor reconciliation. As with strict update,
selection/publication can precede a failed cutover and is not automatically
undone. The regular update path is unchanged.

Before restoring an older writer, contain new admissions, resolve all pending
startup/cooling operations, verify database compatibility and inspect routing
and resident generations. Stop on uncertainty; never restore database/WAL files
or treat a retention lease or archive as proof of writer quiescence. A changed,
missing or source-managed assembly is refused rather than rebuilt or relabelled.

Both installers source the canonical installer engine during development;
release tooling materializes byte-identical payload-local copies. The engine
owns pinned, checksum-verified uv acquisition, transient venv/package retries
and deploy-manifest writing. Dispatch retains dependency order, build-artifact
scrubbing, required `[mcp]` dependencies, launchers, and coordinator/supervisor
lifecycle. Windows prefers signed Python with `--copies` and validates the
result independently of its exit code before accepting it; Python venv/pip
remains the fallback when uv is unavailable.

On Windows, set `AGENT_DISPATCH_BASE_PYTHON` to an absolute base `python.exe`
path in the **updater process** to explicitly choose a Dispatch-only interpreter.
The installer requires a valid Python Software Foundation Authenticode signature
and probes the executable in isolation for supported 64-bit CPython 3.10+.
It uses that base for runtime construction without changing the global Python
default, PATH, or other plugins' interpreter selection.

Source-validation and construction helpers separately require Python 3.11+.
The Windows installer retains explicit wheel or native admission bindings and
qualifies a compatible explicit runtime base. Otherwise it uses the existing
prepared uv-managed bootstrap owner, not PATH applications, launcher registrations,
standard installation roots or an unselected runtime venv. This lookup does not
acquire Python or create a runtime, and its external-only fallback requires the
physical managed base outside the runtime root. Bootstrap assets follow the
already-selected installer engine: canonical in an unmaterialized source
checkout, payload-local after composition. An incomplete packaged asset set
cannot borrow repository support. An explicit signed 3.10+ choice
still controls the runtime venv; it does not lower the helper floor. The default
runtime request is independent of that helper's version. Missing preparation refuses explicitly without changing global
PATH or Python.

Windows runtime construction preserves an explicit signed base or wheel binding.
Without that binding it requests managed Python 3.10 through the existing
resilient uv owner, preferring a signed copy only from that managed request.
It never consults the ambient Python launcher or falls back to another
interpreter after construction failure. Child-only bootstrap normalization keeps
foreign Python/project/virtualenv selectors and uv configuration from changing
that request; managed storage and offline policy remain effective. The versioned
owner retains partial-slot receipts, cleanup and completed-runtime reuse.
Completed Windows candidates bypass uv acquisition and construction while still
passing their existing health and publication gates.

The POSIX installer uses that selected engine's declared prepared managed Python
for source fingerprints, construction-control helpers and lifecycle recording.
It does not borrow the active runtime or search PATH Python, and inspection
cannot download an interpreter. Missing packaged bootstrap assets cannot fall
back to repository files. New POSIX runtime environments
use the shared resilient uv constructor with an explicit managed Python 3.10
request, separate from the prepared 3.11+ installer helper. Project/virtualenv
selectors and uv configuration cannot override that request; configured managed
storage and offline policy remain effective. Failure does not fall back to PATH
Python or `python -m venv`. The versioned construction owner still controls
candidate cleanup, receipts and completed-runtime reuse.

POSIX index discovery uses that same prepared helper and the canonical data-only
pip configuration reader, never ambient `pip` or `pip3`. Explicit uv index and
effective project/configuration selection retain precedence; an active venv or
Conda prefix contributes its site pip configuration without executing it.
Malformed selected configuration refuses installation before construction.

On Windows, successful implicit selections are reused only within the current installer
invocation and matching bootstrap directory, runtime root and admission mode.
A repeated read still probes the selected interpreter; cached external/removal
reads recheck the physical base against the runtime root. Explicit bindings and
invalid runtime preferences retain their priority over that local reuse.

After a qualified candidate publishes, Dispatch atomically stores the choice in
`base-python.json` under its runtime root. Later updates use that preference
without needing the environment input again; an explicit process input takes
precedence. Missing, invalid or untrusted selected interpreters and malformed or
reparse-point preference files fail closed instead of reverting to another
interpreter. A completed candidate using a different base is rejected without
rebuilding it in place. Failed or superseded builds do not save a new preference.
With neither an explicit choice nor a stored preference, construction's existing
fallback policy is unchanged. Dependency seasoning, configured resolver feeds,
required MCP installation and import-health gates apply to every selected base.
Saving a preference is not proof of a successful coordinator cutover.

The installer also manages optional, label-gated **embody supervisor** services.
The primary supervisor reads `~/.agent-dispatch/supervisor.env` and installs as
`agent-dispatch-supervisor.service` on Linux or Scheduled Task
`agent-dispatch-supervisor` on Windows. Add named profiles under
`~/.agent-dispatch/supervisors/<name>.env` (safe names: letters, digits, `_`,
`-`) to get independent
`agent-dispatch-supervisor-<name>` units/tasks with the same env schema; deleted
profile env files are reconciled by removing their orphaned unit/task, and
`--no-service` / `--no-supervisor` removes all supervisors. Put advanced flags
such as `--pool host-a,host-b --origin origin --headless` in
`AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS`. See
[`docs/spawn-supervisor.md`](docs/spawn-supervisor.md#running-as-a-persistent-service-the-always-on-last-mile)
for the full supervisor/profile contract.
On Windows, an already-registered interactive-logon launcher is also eligible
for the installer `start` action when its env selects
`AGENT_DISPATCH_SUPERVISE_MODE=serve`, even without legacy embody labels.
Unlabeled legacy launchers remain inert, absent registrations are not enrolled,
and an explicitly disabled Scheduled Task is not bypassed through a logon
registration.
The installer start-now path asks its generated launcher for a versioned launch
description, preserving profile gates and slot selection, then submits the actual
Python command to the shared durable-process SDK. This binds daemon admission to
the supervisor PID, not a PowerShell wrapper. Description mode prepares the log
path and rotates oversized logs but never starts the supervisor; normal logon/task entrypoints are unchanged.
An explicit Python `-X agent_dispatch_install_dir=<root>` ownership marker keeps
the direct base interpreter installation-scoped for retirement. It is combined
with exact supervisor command parsing, never used to select arbitrary Python
processes or to bypass process creation-identity checks.

### Same-cell sibling invocation

With an explicit `COPILOT_EXTENSIONS_CONTEXT`, dispatch's worktrees/bridge
`list[str]` launch prefixes enter the packaged `agent_dispatch/peer_launch.py`
native child boundary. It validates dispatch, the namespace, and the peer using
the canonical installation-context primitive, then checks the peer's own shipped
governance API and calls its `scripts/resolve-runtime.{sh,ps1}`. Runtime selection
belongs to that peer, including completion-marker and last-known-good semantics;
dispatch does not reconstruct a slot resolver or require exemplar-only
`.runtime-slot-completion` receipts from generic runtime peers. Dispatch's
resident loop-governance rechecks use the same packaged canonical primitive,
without loading code through a deploy-manifest payload pointer.

The boundary rebinds `COPILOT_EXTENSIONS_CONTEXT` to the peer's `install.json`,
`COPILOT_PLUGIN_ROOT` and its plugin-specific payload root to the peer payload,
and runtime/config routing to the peer installation. The entire `AGENT_DISPATCH_`
environment namespace is removed, including credentials and endpoint routing,
along with generic/sibling root overrides and Python import overrides. Peer code runs under
isolated native Python with UTF-8 and inherited stdio. User argv, including seed
JSON, quotes, empty strings, and shell metacharacters, never enters a shell:
PowerShell 5.1 or POSIX shell executes only a constant, read-only resolver probe.

Receipt/governance failures report a diagnostic and exit 126 before running peer
code, even if the dispatch install root points at legacy. Missing runtimes fail
without provisioning, activating, or starting services. Validation is repeated
at invocation time so a previously constructed prefix cannot bypass deactivation.
Without an explicit context, the historical home-root resolver and POSIX PATH
fallback are unchanged, including their argv and environment behavior.

### Worktree-picker task-category pivots

The Picker's existing activation-aware materializer publishes schema-v3 pointers
at `~/.agent-worktrees/pivots/` from the enabled plugin's verified payload
templates; the plugin installers do not copy raw manifests there. The Textual
picker grows a **Tasks** pivot that explicitly requests ordinary work.
The independent `agent-dispatch-maintenance.json` contribution adds
**Maintenance tasks** after Tasks, without replacing the built-in worktree
Maintenance view. Both render the status-grouped board through
`agent-dispatch-board`, including a capability check before category reads
(Blocked / Proposed / Started / Queued / Suspended / recently terminal). A separate **ACTIVE** badge appears only
when embodiment tracking reports an assigned agent executing a turn; **STALLED**
marks a running turn with no recent activity. That execution badge is independent
from lifecycle phase -- `Started` alone never implies a live agent. The
background supervisor publishes this observation into coordinator-owned task
state; the board client reads the coordinator directly and expires
observations older than 90 seconds, so the Picker never shells to
agent-worktrees or agent-bridge. Enter
opens a per-task action sub-menu. The seam is a filesystem manifest registry,
not a Python import -- the plugins live in separate venvs -- so a stale or absent
picker simply ignores it. Sources: `pivots/agent-dispatch.json` and
`pivots/agent-dispatch-maintenance.json`; the [category reference](docs/task-categories.md)
documents defaults, history and full evidence access.

The manifest declares `"stream": true, "subscribe": true` (pivot-streaming-
transport Phase 1): the Picker runs `agent-dispatch-board --stream` instead of
the plain one-shot call, consuming a line-delimited NDJSON envelope
(`begin`/`row`/`done`) so the board paints progressively, then holds that
channel open -- every two seconds (`--interval`, `board_cli.py`'s
`DEFAULT_SUBSCRIBE_INTERVAL`) the board is re-fetched in-process and diffed
against the last snapshot, emitting `delta`/`removed` frames so an open pivot
updates live without re-invoking the CLI per refresh. Falls back automatically
to the plain one-shot JSON call on an older `agent-dispatch-board` that
doesn't understand `--stream` (`stream` is "always safe to declare" per the
Picker's own contract); a held channel that drops mid-session reconnects with
bounded backoff rather than freezing (the Picker-owned `subscribe` EOF/
reconnect contract -- see `worktree-manager`'s `tasks.py`).

### Declared lifecycle tier (per `docs/patterns/service-lifecycle-supervision.md`)

- **Default tier: 2 — scheduled activation**, layered around a tier-1
  user-mode ensure path — **partially realized today, one gap found and
  filed** (#2524, not yet fixed): the coordinator's Windows `Invoke-Start`
  already falls back to a direct detached launch when no Scheduled Task is
  registered (fixed for #3602), but the POSIX `do_start` still hard-fails
  when the systemd unit isn't installed/available, with no direct-launch
  fallback (unlike agent-bridge's own `do_start`). Until #2524 lands, POSIX
  `start` is effectively tier-2-only, not tier-1-convergent.
- **Availability promise:** starts with the user's session; restarts at
  logon; does not survive full logout or start before login.
- **Windows:** Scheduled Task `agent-dispatch`, `AtLogOn`, non-elevated;
  the embody supervisor(s) register their own named tasks the same way.
- **POSIX:** systemd **user** unit `agent-dispatch.service` (no system-level
  unit); supervisor profiles register their own named units.
- **No escalation:** no tier-3/tier-4 requirement has been identified for
  the standalone per-host coordinator.

### Running the coordinator as a service

On the host that *is* a coordinator, the service is installed by default
(`install`/`update` above). To manage it explicitly, or install only the client
on a machine that points at a remote coordinator:

```bash
# Linux/WSL -- a systemd user unit (installed by default; --no-service to skip):
bash "$(copilot plugin path agent-dispatch)/scripts/install.sh" status   # or start | stop
systemctl --user status agent-dispatch          # manage it directly
# edit ~/.agent-dispatch/service.env (host/port/token), then: systemctl --user restart agent-dispatch
```

```powershell
# Windows -- a Scheduled Task (starts at logon; installed by default):
pwsh -File <plugin>\scripts\install.ps1 -Action status   # or start | stop
Get-ScheduledTask -TaskName agent-dispatch | Get-ScheduledTaskInfo   # manage it
# edit %USERPROFILE%\.agent-dispatch\service.env, then: Start-ScheduledTask -TaskName agent-dispatch
```

Both read an editable `service.env` (host/port/db/client token/control token)
beside the runtime. A
client-only machine installs with `--no-service` (`-NoService`) and points
`AGENT_DISPATCH_URL` at the coordinator host.

The service uses the local-endpoint-discovery pattern: by default `serve` binds
loopback on an OS-assigned port, writes `~/.agent-dispatch/run/endpoint.json`,
and publishes the active generation in the zdd routing table for graceful
cutover. Set `AGENT_DISPATCH_PORT` only when you deliberately need a fixed
legacy port; clients resolve `AGENT_DISPATCH_URL` first, then the routing table /
rendezvous file, then the legacy `127.0.0.1:9847` fallback.

On Windows a venv `python.exe` can be a launcher whose child actually serves
requests. Cutover verifies the `/health` server PID against that launcher's
creation identity and direct ancestry before publishing the **server** PID,
so active-route ownership and wake/self-retire checks agree. Post-cutover
cleanup preserves only the verified matching launcher/server pair, not an
arbitrary process family. Missing, changed, or ambiguous identities refuse
promotion or explicitly skip cleanup; unrelated old coordinator generations
remain eligible for retirement. The abandoned-passive backstop uses the same
proof when a pre-health breadcrumb still records the promoted launcher PID.
The existing health deadline still bounds
readiness, and contained tests still suppress Job breakaway.

## Why

A queue needs an **atomic leased claim** to be a correct coordinator: two agents
must never both "win" the same task, and a crashed agent must not hold work
forever. Git and issue trackers give neither cheaply. `agent-dispatch` provides
that primitive as a single-writer SQLite (WAL) queue, reachable over HTTP --
loopback on a lone dev box, one designated host in a multi-machine system. Same code, one
config switch.

## The engine (`agent_dispatch.queue`)

For the opt-in Linux native handoff, a receiver can use `EpochTaskQueue` with an
explicit writer epoch for the existing database inode. Ordinary, pooled, and
re-entrant handles borrow that epoch until their SQLite operation closes.
Fresh SQLite connections check the pinned database identity and main pathname
before setup. SQLite still opens a pathname; the owner must serialize any
replacement under `hold_queue_replacement`, which excludes admitted checkouts
and native SQLite/WAL handles, including idle pooled handles. Close the prior
owner's opted-in queue and all its handles before changing the namespace.
A replacement cannot reuse the old inode's epoch. Uncoordinated pathname
replacement is unsupported.

A trusted `core_v2` supervisor embedding can opt its `TaskStoreV2` into the
same epoch for the configured database. The existing store lock holds
admission through nested SQLite operations; closing an idle stale store
remains possible.

On Linux, the lifecycle owner can also start a local foreground headless V2
lane with `agent-dispatch --local supervise --writer-epoch <generation>`.
The selected generation must already be committed for the queue, worktree
steering, and status relay databases. A selected lane holds custody across
each cycle, including outgoing task operations. It refuses incompatible
scope, configured pool or retained legacy custody, and missing, partial, or
stale epochs without falling back to ordinary SQLite. After an epoch change,
the owner must reselect the committed generation; the lane does not discover
or adopt it on its own. This option does not enroll databases or authorize
retirement or transfer.

For a local Linux supervisor master, `supervise serve --lane-writer-epoch
<registration-id>=<generation>` passes the selection to newly launched
children in the matching machine and environment. The owning master requires
local coordinator authority, and each selected child still verifies the
same writer custody. The selection does not modify registrations, restart
a live child, or qualify an existing generation merely because it remains
running.

Ordinary coordinator and supervisor startup refuse a database with existing
epoch enrollment, including an incomplete epoch marker. The legacy retained
work probe also refuses to migrate such a database without a selected epoch.
For an explicitly selected V2 lane, the existing pre-marker ownership
backfill runs through the guarded connection before classifying retained
work. Cooperative refresh on an explicitly opted-in coordinator uses that
coordinator's selected epoch. These checks do not fence a legacy process that
was already running before enrollment.

For a trusted Linux lifecycle owner, `arm_native_serving_after_enrollment`
can stage a settled native preparation immediately after first enrollment.
The owner supplies the exact cutover lock, authenticated fences from the
complete writer cohort, and a positive closure and replacement-admission
observation for all three existing databases. Staging neither starts the
service nor flips the route. If enrollment commits but staging is
unconfirmed, the owner must reconcile the retained records; ordinary startup
does not enroll, recover, or fall back.

An unfinished cursor is finalized before releasing the checkout, including
an autocommit statement with unconsumed `RETURNING` rows.
The owner cannot advance it while an operation is admitted, and a stale
receiver cannot use a cached handle or write through background queue cleanup.
Task creation holds admission through any post-commit payload spill and its
final result read. Initialization can resume an owner-validated empty lock
with missing or exactly matching evidence; an initialized lock with missing
or conflicting state refuses rather than allowing a reset.
The same task, reservation and worker lease remain in that database across the
change. A trusted coordinator embedding can pass the exact epoch to
`build_app`; this retains worker admission and relationship ownership and
refuses any other configured database. Ordinary coordinator startup remains
unchanged. This option does not fence separately opened stores, qualify
native activation, or authorize a live writer transfer.

```python
from agent_dispatch import TaskQueue

q = TaskQueue("~/.agent-dispatch/tasks.db")

# Producer: enqueue a task (or propose a draft that isn't claimable yet)
t = q.create("Add narration track", prompt="segment 42", requires=["logger"])

# ...or a durable GOAL a worker loops toward and resumes rather than restarts:
g = q.create("Drive PR #128 to ready", goal="PR #128 is approved and merged",
             done_criteria="review approved, CI green, merged")

# Consumer: a worker advertises capabilities and atomically leases one task
task = q.claim_one("worker-1", capabilities=["logger"])
if task:
    q.start(task.id, "worker-1")
    # ... do the work ...
    q.complete(
        task.id,
        "worker-1",
        result_ref="artifact/123",
        result={"summary": "completed", "checks": {"passed": 8, "failed": 0}},
    )

# Crash recovery: return any task whose owner is confirmed gone to the queue
q.reconcile_liveness()
```

### State model

The task records the job; a spawn reservation records one attempt to provide
its worker. In the **legacy path**, reserving does not claim the task. In
**configured-pool placement**, the same transaction reserves capacity and
changes the task to `claimed` before a worker or native session exists.
Neither path treats launch or prompt delivery as worker acceptance.
The [task and reservation diagrams](../../docs/agent-lifecycle/dispatch.md)
show their separate transitions. The [PR review snapshots](../../docs/agent-lifecycle/review-snapshots.md)
show how they join in the queue.

- **proposed** -- written but not yet claimable (a draft handoff / undecided idea).
- **queued** -- claimable.
- **claimed** -- held for evaluation by a worker, or assigned to a pool and
  awaiting the selected worker's acceptance.
- **started** -- under active implementation.
- **suspended** -- previously started but dormant and non-claimable; retains the
  same owner/session, worktree identity, generation, progress, and card while
  clearing active lease/activity.
- **submitted** -- the worker's provisional completion claim. With
  `require_verification=true` it stays here while waiting for a
  whole-goal evaluator or an operator decision. A successful evaluator rejection
  restores `started` to the same worker and session and queues feedback and a
  wake. It does not create, retire or advance a reservation.
- **completed** / **abandoned** -- terminal (abandon requires permission).
  Liveness GC moves a held task whose owner has gone past the attempts cap to
  **abandoned**, clearing its ownership and completion metadata. The legacy
  **dead_letter** value is retained only for migration/read compatibility.
  `completed`/`submitted` briefly traded names (2026-09-25..2026-09-29) --
  if you see a stray `confirmed` status anywhere, see
  [`docs/status-rename-migration-2026-09-29.md`](docs/status-rename-migration-2026-09-29.md).
- `require_verification` is explicit and opt-in. The default (`false`) keeps the
  legacy single-call behavior: `complete` self-attests and lands the task at
  **completed** immediately. When `true`, `complete` stops at **submitted**
  instead, and the task needs evaluator corroboration or a manual override.
- The Tasks pivot is the manual override surface for that gate: a submitted
  verification-gated task can be **Completed** (accept the claim) or
  **Force-abandoned** directly from the picker.
- A **liveness** GC pass returns a held task to **queued** only when its owner's
  **session** is *confirmed gone* (keyed on the captured `owner_session_id`, not
  mere worktree occupancy) -- never on elapsed time, so a long-running live
  worker is never disturbed and a bridge blip (verdict *unknown*) leaves it
  alone. The requeue is **fenced** on (owner_session_id, generation) so a
  reused worktree or a resuming stale worker can't corrupt recovery. The
  coordinator runs GC automatically every `AGENT_DISPATCH_GC_INTERVAL` seconds
  (default 60; `0` disables); `recover` forces a pass on demand.
- `suspend <id> --reason <why>` is owner-gated and moves **started → suspended**.
  For a pool assignment, `resume <id>` requests an exact-native continuation
  while retaining **suspended** until the worker explicitly affirms its current
  recovery revision; delivery alone does not start it. See
  [affirmative suspended recovery](docs/pool-claim-start.md#affirmative-suspended-recovery)
  for bounded attempts, holds and capacity-preserving exhaustion.
  For a non-pool interactive owner, `resume <id>` restores **suspended → started** under
  the same owner and atomically enqueues its durable wake. A supervised owner
  headless owner without a captured native session instead remains **suspended**
  with `resume_requested` set on the normal wake path. `release <id>`
  explicitly clears ownership and moves **suspended → queued**. Suspended tasks
  do not participate in liveness GC or claiming. Intentional waits do not spend
  recovery attempts; an explicitly requested pool recovery has its own bounded
  accounting on the existing assignment. Their
  reservations retain process capacity while startup or cooling is unresolved;
  see [startup and cooling fencing](docs/spawn-startup-fencing.md).
- A bare `suspend` always attaches a **cooldown monitor** (default
  `DEFAULT_SUSPEND_COOLDOWN_SECONDS`, override with `--cooldown-seconds`, or
  suppress with `--no-cooldown` for a caller that has arranged its own, more
  specific wait) -- see `agent_dispatch.monitors`. The coordinator's
  liveness-GC loop piggybacks a cooldown reconciler on the same always-on
  cadence: once a monitor elapses, pool tasks request affirmative recovery and
  non-pool tasks are auto-resumed under their existing owner
  (a non-pool cold-headless owner's `resume` flips `resume_requested`
  for the supervisor's own pool reservation poll rather than transitioning
  straight to `started`) -- turning a bare suspend into a genuine
  round-robin time-slice instead of an unwatched idle a task can get stuck
  in forever.
- `complete <id> <owner>` is also legal directly from **suspended**. An external
  resolver may therefore record a satisfied dormant goal atomically under the
  preserved owner without waking a process or fabricating an active turn.
- A steer submitted while suspended is stored and requests affirmative recovery
  for a pool assignment, without bypassing a hold. For non-pool tasks it either
  resumes an interactive task to **started**, or leaves a headless task
  **suspended** with `resume_requested` set for its supervisor. Steering is
  retained for the worker. The HTTP request never
  calls the bridge. The coordinator service drains interactive wakes
  asynchronously, retries with exponential backoff across restarts, and uses
  the stable wake id as the bridge idempotency key. Task
  generation, owner/session identity, lifecycle status, and latest-wake identity
  fence stale delivery after a requeue, completion, or newer wake. Delivery is
  additionally fenced by the bridge against the exact captured session.
  Hosted bodies use their retained Bridge/native identity and the standard
  keyed native `send` command, never the represented CLI inbox. Explicit CLI
  owners keep queued delivery; see [wake delivery and custody](docs/execution-wake-custody.md)
  for compatibility, busy refusal and unknown-outcome limits. Only
  the active coordinator route claims wakes; short delivery leases let its
  promoted successor recover an interrupted claim without racing a live
  predecessor. Wakes are edge-triggered: the resumed/replacement worker runs
  `steer take <id> --all` to atomically drain every pending answer. Suspension
  is refused while an untaken steer exists, closing the response-before-park
  race. The response
  reports `steer_wake_status: pending`; `wakes <id>`, `/tasks/{id}/wakes`, task
  events, `task.wake` SSE events, and `/health` wake metrics expose
  pending/delivering/delivered/failed/stale state. The steer is durable even
  when all delivery attempts fail.
- A detached `run --detach --task <id>` wait is also durable: the coordinator
  records the waiter PID, host, and start-identity fence. On startup it sweeps
  any still-active waiter records; a confirmed-dead waiter wakes the task with an
  explicit infrastructure-failure retry note, while a live or indeterminate
  waiter is left alone. A subscribed emitter's event note can supersede a still-
  running waiter and wake the task early, with the waiter-generation fence
  dropping any later stale completion from that superseded process.

### Goal-bearing tasks -- a durable goal, not a fire-once prompt

A task may carry a durable **`goal`** (objective) + **`done_criteria`** (the test
for *done*) plus an append-only **`progress_log`**. A worker treats it as
something to **loop toward**: work a unit -> append a progress beat -> re-check
the done-criteria -> repeat, completing only once it judges them met (**deferred,
self-judged completion**, corroborated against a recorded result + progress for a
goal-bearing task). Because the goal *and* its accumulated progress are durable,
a worker confirmed gone mid-goal is replaced by one that **resumes from the
recorded `progress_log`** rather than restarting -- the fabric loses only the
*remainder*. Both fields are nullable: omit them and it is a plain one-shot task.
The supervisor re-embodies a confirmed-gone goal to resume it, and nudges an
alive-but-quiet worker rather than yanking its goal. See the **`agent-dispatch`**
skill § *Goal-loop tasks* and the vision leaf (*resumable-goal*,
*resume-the-goal-not-restart-it*) for the full contract.

### Worktree-owned task obligation evidence

Ordinary task detail and `claim-status` callbacks now expose optional version-1
[task obligation evidence](docs/task-obligations.md) from the running coordinator.
It distinguishes completed or confirmed unbound-queued responsibility from
submission, suspension and retained assignments. This provider-first expansion
does not yet journal or release ordinary assignment claims or change cleanup.

### Read-only native restart policy

The claim-provider callback has an explicit opt-in for restart inspection:
`agent-dispatch --local claim-status <task-id> --native-restart-policy`
(or `--shared` for the original central writer). An unqualified/default task
reference cannot select that writer from reachability or historical dispatch
provenance. Ordinary callbacks retain their status fields and may include the
separate optional task-obligation evidence above.

The opt-in requests `GET /tasks/<id>?native_restart_policy=true`. The owner reads
only reduced task fields and active/preparing waiter presence in one SQLite read
snapshot, then returns `native_restart_policy` with schema
`native-restart-task-policy`, version 1. It binds task id, repo, owner,
original native conversation UUID, positive current generation, status and
hold/steer/resume/waiter fields. Only a started task with a canonical native
owner, no hold, no pending steer/resume and no waiter can match. Missing,
malformed or oversized fields refuse; task prompts and results are not returned.
An older coordinator that ignores the opt-in query cannot satisfy the contract.
`pending_steer` reports unconsumed inbox entries in that same SQL read snapshot:
an answered form can clear `awaiting_steer` while its submitted instructions
still block qualification. Partial consumption does not clear that blocker.

This callback never starts a coordinator, probes/opens SSH failover, changes
tasks or fetches credentials through configured token commands. It uses only
existing credentials for the selected writer, without a control credential.
An unavailable provider remains unavailable, not confirmed task absence.
`task_qualified` is a provisional policy snapshot: it retains the current
generation for a future action-time fence, not proof of historical-generation
continuity or a reservation. `launch_authorized` and `automatic_eligible` are
always false. It cannot restore a conversation or supersede a hold.

### Routing: `requires` / `excludes` (hard) vs `affinity` (soft)

- **`requires`** -- a set of capability or identity tokens (e.g. `logger`,
  `review`, `machine:<m>`, `worktree:<w>`, `repo:<lane>`). A task is claimable
  only when `requires` is a subset of the worker's advertised token set. This is
  how the same capability on two machines gives **cooperative, redundant**
  coverage: first writer wins; when a worker goes away, a liveness GC pass
  requeues its task and the other reclaims it.
- **`excludes`** -- hard anti-affinity tokens. At claim time the worker's
  capability set is augmented with identity tokens (`machine:<m>`,
  `worktree:<w>`, `repo:<lane>`); any matching exclude makes that worker
  ineligible.
- **`affinity`** -- soft preferences (preferred agent/worktree) that order
  candidates but never exclude.

### Payloads (inline + content-addressed blobs)

A task carries a Markdown `payload` (the graduated handoff's asset). Small
payloads live **inline** in the row; a payload over `blob_threshold` bytes
(default 4 KiB) is spilled to a **content-addressed blob** under
`~/.agent-dispatch/payloads/<sha256>.md`, and the row keeps only a `blob:<hash>`
ref -- so `list`/`find` stay lean and identical payloads dedupe to one file (no
external deps). `read_payload()` (engine) / `GET /tasks/{id}/payload` /
`agent-dispatch payload <id> [--raw]` resolve either form transparently; an
external `payload_ref` (e.g. `pr/123`) is left opaque for the caller.
`agent-dispatch consume <id>` is the resume-and-consume shortcut: it idempotently
drives the task to `submitted` (approve → claim → start → complete) and then
prints the payload, so a handoff successor's single command both loads the brief
and spends the baton. A handoff that is already spent, or was abandoned because a
newer handoff superseded it (or it was aborted), is refused with exit `3`
instead of delivered.

### Dedup & scheduling

- `dedup_key` makes `create` idempotent within a repo while a task occupies
  the logical live identity: proposed, queued, claimed, started, suspended, or
  submitted with `require_verification: true`. A pending verification therefore
  retains the original task through repeated discovery and evaluator rejection.
  Unverified submitted, completed, abandoned, and legacy dead-letter rows release
  the key.
- `not_before` defers a task until a wall-clock time (scheduled creation).

Use an exact read when another producer, such as a recipe emitter, already
authors the task:

```bash
agent-dispatch lookup --repo github.com/example/project \
  --dedup-key 'recipe:reviewer:target=github.com/example/project#42'
```

`GET /tasks?repo=<lane>&dedup_key=<key>` and
`DispatchClient.lookup_dedup(key, repo=lane)` return `[]` or `[task]`, using
the same exact repo/key and live-state selection as `create`. Keys are literal,
including SQL wildcard characters. This is not a capped roster scan or a
title/prompt search: `find`/`q` remain text search only. Lookup retains the full
single-task detail shape, including result, hold, evaluator, session, and any
existing spawn reservation/run waiter, without enrichment or lifecycle changes.
It does not create, rearm, wake, or clear holds; the CLI does not autostart a
coordinator. A missing task remains missing.

The repo lane is required by the API/client; the CLI defaults to the calling
repo when `--repo` is omitted. Other list selectors (including `q`, `sweep`,
status/category filters, and `limit`) cannot accompany `dedup_key`. Clients
require the coordinator's `exact_dedup_lookup: 1` health capability instead of
letting an older coordinator ignore the selector and return unrelated tasks.
Exact lookup does not perform the reviewer recipe's legacy-key alias matching;
it reads the stored key, not an equivalent target encoded under another key.
Recipe creation does apply legacy reviewer aliases with the same live-state rule.

Creation checks and inserts under its existing `BEGIN IMMEDIATE` transaction.
That serialized logical check protects verification-pending submissions even
though the unchanged five-state physical unique index is only a supplementary
constraint. No stronger index is rebuilt at startup. Historical multiple live
candidates produce a local HTTP `409` / `dedup_conflict` naming the repo, key,
and candidate task IDs, rather than selecting one or rewriting records; unrelated
keys and coordinator startup remain usable.
Selection combines disjoint active and verification-pending queries with
`UNION ALL` in one read snapshot. Active candidates use the existing partial
dedup index; pending submissions use the existing status index. Exact lookup and
reviewer-alias selection therefore avoid scanning completed lane history without
adding an index or changing startup migrations.

## Producers

The coordinator core only owns the queue -- it runs **no** scheduler and **no**
PR/alert logic. Anything that *creates* tasks is a **producer**: any client that
can POST. Two ship in-box (both driven by a declarative JSON spec, both talking
to the coordinator through the ordinary client):

### Producer creation fences

A coordinator can make creation authority for one producer scope durable and
monotonic. Its canonical identity is one exact **repo lane + task source**
(`repo`, `source`). An optional `required_label` binds the protected pool in
both directions: every task in that repo/source must carry the label and its
fence, and every task in that repo carrying the label must use that exact
managed source and fence. A caller cannot evade the fence by asserting an
alternate source or omitting the source. One required label cannot be owned by
multiple scopes anywhere on one coordinator: label ownership is
coordinator-global, and every task carrying it must match the owning repo and
source.

The boundary is deliberately **label-bound plus source-scoped**, not control of
arbitrary tasks in the repo. An unlabeled task under another source remains an
ordinary task and is not eligible for a supervisor pool filtered to the
protected label; it must not be treated as authorized work from that managed
producer.

Managed scopes are permanent. There is no unmanage/delete operation that can
reopen an old generation; retiring the production domain requires a new source
identity. Generation `0` means the scope has never been managed. The first
handoff activates generation `1`; every later compare-and-swap names current
generation `N`, retires it permanently, and activates `N+1`. A previous
`producer_id` may be selected again at a higher generation, but `producer_id` is
audit metadata, not authority.

Scope transitions require the coordinator's separate
`AGENT_DISPATCH_CONTROL_TOKEN` (or
`AGENT_DISPATCH_SHARED_CONTROL_TOKEN` for `--shared`). The ordinary client bearer
does not authorize them. The control token is intentionally a **superset queue
credential**: it can authenticate ordinary queue operations and additionally
authorize scope transitions, so it is not a least-privilege producer
credential. Keep it out of process arguments; set it directly, or resolve it
**on demand** via `AGENT_DISPATCH_CONTROL_TOKEN_COMMAND` (or
`AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND` for `--shared`) -- a fetch
command (e.g. a credential/vault CLI) so the secret need not persist in the
environment, mirroring `AGENT_DISPATCH_SHARED_TOKEN_COMMAND`'s pattern for the
ordinary shared bearer. On the client side, a successful command result is
reused from process memory only for `AGENT_DISPATCH_TOKEN_CACHE_TTL` seconds
(default 300; `0` re-runs the command on every use), so a long-lived loop does
not re-run the fetch per operation; failures are never cached, and a `401`/`403`
evicts the credentials the rejected request carried. A CLI invocation runs the
command only when its first request actually needs control authority, so
commands that never send control headers (for example an emitter tick that only
acquires its lease and creates tasks) never run it; a tick whose spec enables
`relevance` still runs it for receipt reconciliation. The coordinator never fetches the control token at
startup: a configured command only marks control authority as *configured*
(enabling pool publication, periodic relevance and the advertised
capabilities), and the secret is resolved on first use by a single
background fetch -- no request ever waits on it. A successful fetch is
cached; a failed fetch is never cached and is retried after a bounded backoff
(5s doubling to 60s), so a vault that is briefly unavailable when the service
starts never crashes or degrades it -- control-authorized requests return a
retryable `503` ("control authority temporarily unavailable") until the fetch
succeeds, then recover without a restart. A
tokenless local coordinator still refuses to manage scopes until a control
token is explicitly configured. Each successful new transition mints a
high-entropy `producer_capability`, stores only its SHA-256 hash, and returns
the plaintext capability exactly once in that transition response. Status,
history, events, telemetry, and tasks never expose the capability or its hash.
A transition first proves the required-label scope is quiescent: every
nonterminal task already carrying that label must have matching accepted fence
metadata. Otherwise it returns structured `scope_not_quiescent` diagnostics
with bounded task ids and status counts, without minting a capability or
changing generations.

```bash
# Read-only inspection (returns managed=false for a new scope):
agent-dispatch producer-fence status --repo example.com/acme/widget \
  --source scheduled

# AGENT_DISPATCH_CONTROL_TOKEN must be configured for both server and client.
# The response contains the generation-1 producer_capability exactly once.
agent-dispatch producer-fence handoff \
  --repo example.com/acme/widget --source scheduled \
  --required-label nightly \
  --producer-id scheduler-a --expected-generation 0

# Hand authority to generation 2; this returns a new one-time capability.
agent-dispatch producer-fence handoff \
  --repo example.com/acme/widget --source scheduled \
  --producer-id scheduler-b --expected-generation 1

# The selected producer supplies its returned capability and a request id.
# Prefer AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND; the raw env value is fallback.
agent-dispatch create "Run the nightly sweep" \
  --repo example.com/acme/widget \
  --source scheduled --label nightly \
  --producer-id scheduler-b --producer-generation 2 \
  --producer-request-id occurrence-2026-08-31 \
  --dedup-key scheduled:nightly:2026-08-31
```

Every managed create must supply `producer_scope={repo,source}`, `producer_id`,
`producer_generation`, `producer_capability`, and a separate
`producer_request_id`. The capability is checked against the named generation
before either a new create or an accepted-request replay; a valid retired
generation capability may retrieve only its exact accepted request, while a
missing or invalid capability cannot retrieve it. `producer_id` only has to
match the generation's selected metadata. Validation, the committed-request
ledger, ordinary dedup, and task insert serialize under the same SQLite write
transaction as handoff, so a concurrent create is either committed before
retirement or rejected afterward. At claim time the coordinator defensively
rechecks protected-label rows against their persisted scope, generation, and
request ledger, so legacy or directly injected malformed rows stay
unclaimable and produce a bounded, one-shot `producer.claim_rejected` event per
mismatch fingerprint. A new managed request that collides with any existing
dedup row other than its own accepted request replay is rejected as
`unfenced_dedup_conflict` before its request id is recorded. Oversized payloads
commit inline first, then spill via portable
atomic replacement outside the write lock; a failed insert creates no blob,
and a crash or compaction failure leaves readable inline content rather than a
broken reference. Cross-machine managed creates carry the capability inside
the SSH stdin envelope, never in either process's command arguments.

The request ledger, not `dedup_key`, owns transport idempotency. Its key is exact
`(repo, source, generation, producer_request_id)`. An accepted retry with the
same canonical request hash returns the same task after completion or generation
retirement; a hash mismatch is rejected. A late request that never committed has
no ledger row and a retired capability cannot create it. A **new request id**
does not adopt an existing dedup row; it is rejected unless ordinary terminal
release has already made the key available for a genuinely new task.

The canonical request hash includes: title, repo, prompt, proposed/queued status,
normalized requires/excludes/affinity/labels, payload ref or inline content,
target machine/worktree/repo, source, origin ref, evaluator ref, dedup key,
producer scope/id/generation, goal, and done criteria. It excludes
`producer_request_id` (the ledger key), the secret capability, `not_before`,
`claim_as`, and the current time. Thus a retry may recompute scheduling/claim
knobs without becoming a different semantic request. Non-finite values and
invalid JSON are explicit HTTP 400 errors.

If a successful handoff response is lost, retrying the same expected generation
and selected producer under control authority returns `replayed=true` and no
capability. Status never recovers it. The safe operator recovery is another
transition to generation `N+2` (the same producer may be selected again), which
mints a new one-time capability.

REST exposes `GET /producer-scopes/status` and control-authenticated
`POST /producer-scopes/handoff`. Both MCP surfaces expose
`dispatch_producer_scope_status` and `dispatch_producer_scope_handoff`.
Transitions publish `producer_scope.transitioned`; rejected transitions and
creates publish `producer_scope.transition_rejected` and
`task.create_rejected`. HTTP, MCP, and CLI return the same structured rejection
code/reason/scope/generation metadata. Events and telemetry are bounded and
content-free: never task titles, prompts, payloads, dedup keys, capabilities, or
control credentials.

This closes the agent-dispatch vision's durable task/outcome and
observable-lifecycle intent while keeping producer quiescence as a generic queue
primitive. Domain policy about when to hand authority over remains in the
producer/orchestration layer, consistent with the fabric's
primitives-below-orchestration invariant.

### Scheduler / timer producer (`agent-dispatch schedule`)

Turns recurring task templates into deferred tasks. Each *tick* creates one task
per due occurrence, with `not_before` set to the occurrence time and a
deterministic `dedup_key` (`sched:<id>:<epoch>`) so re-ticks never double-create.

```jsonc
// schedules.json
{
  "default_repo": "example.com/acme/widget",   // lane fallback
  "schedules": [
    { "id": "hourly-sweep", "title": "Sweep service health", "interval_seconds": 3600 },
    { "id": "morning-digest", "title": "Morning digest", "at": ["09:00"],
      "require": ["logger"], "labels": ["scheduled"] }
  ]
}
```

A schedule uses **either** `interval_seconds` **or** `at` (a list of local
`"HH:MM"` times). Drive it one-shot from any external timer, or use the built-in
loop:

```bash
agent-dispatch schedule tick  schedules.json          # one pass (cron / systemd timer / manage_schedule)
agent-dispatch schedule serve schedules.json --interval 60   # built-in timer loop
```

#### Managed registry + single-producer job-lease

Instead of driving a hand-edited spec file, recurring schedules can be
**registered** with the coordinator as first-class objects, then listed,
inspected, paused, and removed. A **job-lease** elects a single producer for a
scope so one host (e.g. a fleet chronicler) runs the registry tick while others
idle -- *pin-not-failover*: a first writer wins the scope and renews it, a
different holder is refused and the lease is never auto-stolen (reassignment is
an explicit `lease-release --force`). This is distinct from the engine's
per-task claim/recovery; it only picks *which machine* ticks.

```bash
agent-dispatch schedule register schedules.json        # upsert every entry into the registry
agent-dispatch schedule list [--active]                # registered schedules
agent-dispatch schedule inspect <id>                   # entry + next occurrences + lease
agent-dispatch schedule pause|resume <id>
agent-dispatch schedule remove <id>

# tick / serve the *registry* (no spec file); serve is lease-gated:
agent-dispatch schedule tick  --registry
agent-dispatch schedule serve --registry --lease-scope chronicle --holder $(hostname) --interval 300

# manage the job-lease directly:
agent-dispatch schedule lease-list
agent-dispatch schedule lease-show    <scope>
agent-dispatch schedule lease-acquire <scope> --holder <machine> [--ttl N]
agent-dispatch schedule lease-release <scope> --holder <machine> [--force]
```

A registered entry is the same schedule dict, but self-contained (it carries its
own `repo`; `register` bakes in a spec's `default_repo`). Registry ticks reuse
the same `not_before` + `sched:<id>:<epoch>` idempotency, so a lease holder that
sleeps and wakes simply replays just-missed occurrences via each schedule's
lookback window without double-creating.

### Periodic command emitters (`agent-dispatch emitter`)

For election-versus-production diagnostics and explicit renewal-fenced
migration recovery, see [Emitter recovery](docs/emitter-recovery.md).
Task-authoring command emitters can opt into
[retained-receipt relevance checks](docs/emitter-relevance.md) without a new daemon.
Companion evaluators can opt into
[coordinator-owned periodic reconsideration](docs/periodic-relevance.md).
An opted-in [managed creation carrier](docs/managed-command-emitters.md) resolves
an existing producer grant separately from credential-free source output.

A domain producer that exposes an idempotent one-shot command can be declared as
an **emitter** and run on a cadence by the singleton supervisor. The supervisor
owns the process lifetime; the emitter loop owns the interval and a
pin-not-failover job lease, so multiple eligible hosts may discover the same
declaration but only the lease holder invokes the command.

```yaml
name: review-inbox
kind: emitter
spec:
  id: review-inbox
  command: [review-emitter, tick]
  interval_seconds: 3600
  timeout_seconds: 900
  cwd: /path/to/producer
filters:
  permit:
    machine: [host-a]
```

Place the declaration in a registrar-discovered directory and run the singleton
with `agent-dispatch supervise serve`. `supervise daemon-status` and registrar
listing inspect it; `supervise override disable|enable
declared:<owner>:review-inbox` pauses/resumes it immediately without editing the
declaration. The command is an argv list (never a shell string); optional `env`
adds string-valued environment variables. `lease_scope` defaults to
`emitter:<id>` and can be supplied explicitly when several declarations share
one producer election.

`supervise override disable|enable` also accepts `--machine <name>`: the
override store is per-machine (`~/.agent-dispatch/overrides.json` on whichever
host the daemon actually runs), so naming a different machine (its SSH alias)
runs the mutation *there* over SSH -- the same `ssh <alias> <remote argv>`
transport `agent-dispatch create --machine` already uses, reusing `list`/
`inbox --machine`'s own peer-queue-browse plumbing rather than a second one.
Naming this machine itself (or omitting `--machine`) is unaffected and edits
the local store directly, no SSH involved. `supervise override list` has no
`--machine` -- it always reports this machine's own store.

### Workers configuration and local instances

The Manager's **Configuration → Workers** table
(`pivots/workers-config.json`, `placement: config`, `scope: global`) lists
configured user-local instances, read-only repository/plugin source declarations,
and available templates. Descriptions, provenance, capacity, effective disable
masks, and observed activity are separate facts; absent/stale supervisor receipts
mean unknown activity, never active.

Select an existing local instance to **Edit**, or a template to **Instantiate**
a distinct local configuration. Both expose separate **Save only** and
**Save and Activate** actions with explicit values/effects confirmation.
Save-only drafts do not affect discovery or running workers. Activation publishes
to the existing supervisor's registrar authority and can produce agentic work;
the receipt distinguishes persistence from pending or failed activation.
Cancel performs no provider mutation. This always targets the invoking CLI's
local machine, independently of the Manager's operational machine selection.

See [Workers catalog and instance lifecycle](docs/worker-instances.md) for inputs,
prerequisites, effects, storage/revision semantics and CLI examples.

The earlier status/override CLI remains compatible:

```bash
agent-dispatch workers config-section            # summary: every declared pool
agent-dispatch workers config-section my-pool     # one named pool's status
agent-dispatch workers config-section my-pool --toggle disable --reason "noisy"
```

With no pool name, it prints one joined ≤200-char line across every
`kind: supervised-lane` declaration `registrar discover` finds -- e.g.
`"my-pool: 2 lanes declared -- active; other-pool: 1 lane declared --
overridden off (noisy)"` -- collapsing into a trailing `"+N more"` marker
rather than truncating mid-pool-name once the budget would overflow. With a
pool name, it reports (and optionally toggles, via `--toggle enable|disable`,
the existing `supervise override` local kill-switch) that one pool only;
`--toggle` without a name is rejected (toggling always needs one target).
`--json` emits full structured detail instead of the compact line, for either
shape. See `workers_config_cli.py` for the full contract.

`workers pool-options` is a read-only JSON list of declared local pool names.
`workers config-section <name> --toggle enable|disable
--require-declared`, which rechecks discovery and rejects absent or ambiguous
declarations before changing the override store. Empty/error choices stop the
form rather than permitting an arbitrary target. Existing terminal invocations
without `--require-declared` remain deliberately permissive, including
pre-disabling an undeclared logical pool.

Disable writes the existing logical user-local override; Enable removes that
override and restores the declaration's authority. Removing an override does
**not** guarantee the declaration is enabled or the pool is running. No
declaration, repository, or template is edited, and no daemon is started.

`agent-dispatch emitter tick|serve SPEC --holder HOST` is the diagnostic/direct
surface used by the supervised child. Normal deployments declare the emitter
rather than wiring cron, a Scheduled Task, or another external timer. `serve`
runs each tick in a fresh `tick` process, so that process's interpreter and
import cost (plus the spec's own command) is paid on every interval. A tick
that only acquires its lease and creates tasks never sends control headers, so
it never runs a control-token command; a spec with `relevance` enabled also
reconciles receipts with control authority, so its ticks still run the
configured command once each.

### Registered repository resources

Repository-owned declarations can refer to `repo:<registered-name>:<relative-path>`
for emitter/evaluator argv resources and execution `cwd`, script-forge
`command`/`cwd`, effort-driver `state_root`, and recipe `extends:`. These
references remain unchanged in declarations and generated emitter specs; the
concrete root is derived at use time from the owning repository registry.
Paths must remain within that root, including after symlink resolution.
One validation or script invocation uses a transient root snapshot shared by
execution context, argv, cwd and effort state. A recipe chain likewise shares
its resolved roots for identity, document reads and nested references.
Inherited relative emitter cwd values retain their named repository authority,
including placeholders filled by a later hop. Discovery's field-provenance
walk and recipe merge share that same snapshot. Repository class is checked
per use: a reference checkout may supply read-only effort state or recipe
content, but an execution use of the same cached root is refused.
Registry lookups share a 15-second execution budget rather than receiving a
new full budget per field. Finite probes own a non-breakaway Windows Job or
POSIX process group. POSIX keeps the leader unreaped until group retirement,
using kernel child custody rather than signaling a potentially reused PID;
unknown custody is refused. Timeout teardown gets at most one additional second and
unconfirmed teardown is an explicit error. These bounds are separate from
the script execution timeout. A standby emitter does no resource lookup before
acquiring its schedule lease. Expanding repository/effort loops, loading or
registering a builtin emitter, and validating a standby tick check declaration
shape only. Expanded specs preserve the declared worker identity and resource
context; registry, worker-identity and filesystem resolution occur in the held tick.

Shape-only validation still parses resource syntax in emitter argv, cwd and
side-load argv, and inline evaluator argv/cwd. Malformed resources are refused
at loading or registration; valid syntax does not require a locally available
checkout before admission.
Cross-repository inherited relative script-forge cwd values are also refused
during shape validation, even when the command uses a named resource. Use a
named cwd or declare the relative cwd in the leaf declaration so its authority
is explicit.

Windows Job custody has native Windows coverage; Linux unreaped-leader custody
has native Linux coverage. macOS custody remains unverified: named-resource
probes require Python's `waitid` and `WNOWAIT` support and refuse before spawning
when those primitives are absent. There is no PID-only or uncustodied fallback.

Repository and effort loops may set `execution_repo: tools` to bind their
script/worker-identity context to a registered repository. This is independent
of `repo`, which continues to identify the forge/task lane. For example:

```yaml
kind: evaluator
name: verify-work
spec:
  repo: example/project
  evaluator_ref: verify-work
  evaluator_spec:
    cwd: "repo:tools:."
    scripts:
      verify-work: ["python", "repo:tools:scripts/verify.py"]
    timeout_seconds: 30
```

An identity-only discovery pointer uses the same registration:

```bash
agent-dispatch registrar add-pointer tools --kind repo --repository tools
```

The stored pointer contains `repository`, not a second checkout `location`.
Explicitly migrating an existing repo pointer to the same registered root
preserves its effective owner and lane aliases, materializing an implicit
checkout-derived owner so registration identities do not change. A different target remains a retarget,
not an inferred migration; an unavailable legacy target requires provenance
verification before replacement. Legacy setup writers cannot downgrade a named
pointer back to a checkout path; changing a named target requires an explicit
registered repository name.

`agent-dispatch registrar remove <name>` drops the pointer and withdraws the
`declared:<owner>:<declaration>` coordinator registrations its declarations
materialized (exactly its effective owner, so owner `pointer:a` never matches
`pointer:a:b`), so a removed source stops running even when the supervisor
daemon that published those rows has since restarted. Only rows published for
the local supervise machine are withdrawn (`--machine <m>` overrides it); rows
of the same owner on another machine are reported on stderr and left for that
machine. Unrelated registrations are untouched; withdrawal is skipped while
another pointer still shares the same owner. `--owner <owner>` withdraws
orphans left by an earlier remove, and `--keep-registrations` removes only the
pointer. An unreachable coordinator never blocks pointer removal: it warns on
stderr, while a partial withdrawal exits non-zero with the rerun command.

Named resources require the optional agent-worktrees integration's
`repos find <name> --registered-only --json` contract. Missing, malformed or
duplicate registrations, absent local checkouts and older peers fail explicitly;
no PATH/ancestor/srcroot discovery substitutes for registration. Acquire or
adopt an absent checkout through its owner's standard `repos clone`/adoption
flow before retrying. Read-only discovery never clones or registers it.
Reference and knowledge registrations may supply definitions, recipes, script
files and effort state, but cannot supply execution context. Named registrar
pointers enumerate the complete valid declaration corpus, independently of
execution admission or machine placement. For a read-only supplier, discovery
qualifies implicit and supplier-local emitter cwd values and script-evaluator
`spec.evaluator_spec.cwd` values as `repo:<supplier>:<relative-path>` rather
than losing their authority in bare checkout paths. Supplier-local absolute
script-forge cwd values retain the same qualification. This lets an old,
inapplicable profile coexist with explicitly harness-bound profiles without
silently dropping either. Worktree/singleton suppliers retain their legacy
cwd behavior.

Enumeration grants no execution authority. Repository/effort loops generate
an explicit named `spec.cwd` from `execution_repo`; script evaluators declare
their execution cwd in `spec.evaluator_spec.cwd`. Runtime checks the
named execution cwd against its registered class before resolving source argv:
read-only source arguments require that independently fenced named cwd.
Omitting cwd, using an ordinary path, or naming a knowledge/reference cwd does
not grant permission to execute from a read-only repository.

For example, definitions registered with
`registrar add-pointer state-notes --kind repo --repository state-notes`
can declare `execution_repo: control-harness`, script-forge
`command: ["repo:state-notes:scripts/backlog.py"]`, and
`cwd: "repo:control-harness:."` in their `forge` mapping. Evaluator scripts use
the same source URI and harness cwd shape in `spec.evaluator_spec`. Effort
state can remain `state_root: "repo:state-notes:."`.

`execution_repo` selects the producer's context, **not** its workers'
workspace. `repo`/worker `repos` remains the queue lane. Select an existing
harness-bound Bridge agent/namespace in `pool.body.agent` for headless workers;
do not target the state supplier. Keep `pool.body.no_pair: false` (the default)
to retain canonical paired-knowledge allocation. CLI workers likewise require
their execution project to resolve to the harness through existing allocation
routing. No second root store or supplier checkout path is persisted.
Discovery/shape validation is not proof of allocation, pairing, or live launch.
Existing standalone non-repository commands and legacy
path declarations remain compatible; migration is explicit, not a startup rewrite.

### Repository reviewer loops (`agent-dispatch reviewer-loop`)

A repository can compose its review source, lifecycle evaluator, and bounded
worker pool in one `kind: reviewer-loop` declaration. The registrar expands it
in memory to the same existing emitter/evaluator/supervised-lane units; the
declaration remains the only source of truth.

By default a loop named `project-review` expands to `project-review-source`,
`project-review-evaluator`, and `project-review-workers`, with evaluator selector
`project-review-lifecycle`. Optional `pool.name`, `evaluator.name`, and
`evaluator.evaluator_ref` preserve an adopter's existing worker/evaluator
registration names and task selector independently:

```yaml
name: project-review
kind: reviewer-loop
repo: github.com/example/project
task_label: external-review
emitter:
  command: [python, tools/reviews.py, discover]
  interval_seconds: 60
evaluator:
  name: existing-review-evaluator
  evaluator_ref: existing-review-lifecycle
  evaluator_spec: {rules: []}
pool:
  name: existing-review-workers
  body: {type: headless, agent: reviewer}
```

The emitter and evaluator both use the selected `evaluator_ref`; inspect,
status, doctor, and side-load consume these same expanded units. Registration
names must use letters, digits, hyphens, or underscores and be unique across
the declaration and trusted registry. The evaluator selector is a non-empty,
non-whitespace string, not a registration name. Explicit empty or malformed
values are rejected, not replaced with defaults. The emitter name/id remains
derived; `emitter.evaluator_ref` cannot override the shared selector.
Keeping names and selectors does not change declaration trust, task/session
identity, or runtime claim authority, and does not rewrite stored tasks.

The loop's `task_label` is always included in its worker pool. A repository
that already shares one bounded reviewer fleet with another producer may add
that producer's labels through `pool.additional_labels`; duplicates are removed
and the loop still expands to one pool with one process cap.

Optional top-level `filters` place the whole loop on one or more machines: the
source, evaluator, and worker pool inherit the same `machine` constraint.
`pool.filters` remains the worker-specific filter surface and may narrow that
placement further; permit values are intersected, reject values are combined,
and an impossible composition is rejected instead of creating a loop with no
runnable worker.

An optional top-level `stale_after_days` adds a reviewer-lifecycle stale-exit
policy to the declaration's evaluator registration. When set, submitted
verification abandons a reviewer task once the target change's last commit is
older than that many days. The timestamp may come from inline reviewer metadata
(`payload_inline.reviewer_loop.last_commit_at`) or, for the built-in
provider-backed flows, from a `payload_ref` like
`github-pr:owner/repo#123`,
`azure-devops-pr:organization/project/repository#123`, or
`gitea-pr:key/owner/repo#123` (where `key` is resolved against a
configured `key -> API base URL` mapping, never trusted as a URL
directly) resolved through the
persisted PR-observation cache. Suspended reviewer tasks also use the same
deadline to wake a parked hibernation waiter instead of remaining dormant
forever. The threshold is per declaration; omitting the key disables
stale-exit checking entirely.

**Provider state today.** The reusable `reviewer-loop` lifecycle is recipe-able
today (`global:reviewer` / `global:conflict-resolution` in the `extends:`
registry below). Its read-side provider observation *primitives* now cover
GitHub, Azure DevOps, and Gitea (provider-backed `payload_ref` parsing,
persisted observation lookup for stale-exit checks, a provider-aware poll
observer helper, and read-only Azure DevOps/Gitea PR adapters alongside the
existing GitHub one). The forge-facing webhook receiver and the worker's
direct verdict-posting / merge-or-close action path remain GitHub-shaped
today, and this plugin does not yet ship a live Azure DevOps or Gitea
webhook/poll-service producer that seeds observations on its own.

```bash
agent-dispatch reviewer-loop setup .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json
agent-dispatch reviewer-loop inspect .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json
agent-dispatch reviewer-loop status .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json
agent-dispatch reviewer-loop doctor .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json
agent-dispatch reviewer-loop disable .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json \
  --reason "maintenance"
agent-dispatch reviewer-loop enable .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json
agent-dispatch reviewer-loop side-load \
  .copilot-extensions/agent-dispatch/registrar/reviewer-loop.json owner/repo#123
```

`setup` validates that the declaration lives under the repository's canonical
`.copilot-extensions/agent-dispatch/registrar/` directory (legacy
`.agent-dispatch/registrar/` remains accepted), then idempotently adds the
repository to the existing registrar pointer index. It never copies or rewrites
the declaration. The runtime reads the canonical directory first, falls back to
the legacy directory, and merges an explicit marketplace overlay from
`.copilot-extensions/agent-dispatch/marketplaces/<marketplace-id>/registrar/`.
`inspect` shows the three effective declared registration ids and their local
override state.

`status` joins the declaration with its pointer, local supervisor scope,
effective registrations, the supervisor's atomic per-cycle child-process
snapshot, associated actionable tasks, pool filters, and failed spawn
reservations. `doctor` emits the same JSON and exits nonzero when it finds a
missing pointer, a declared-but-unserved unit, an unavailable coordinator, a
local override, a task excluded by the worker filter, a task awaiting input, a
spawn-dead-lettered task, or a truncated task scan.
Dead-lettered task entries include the existing atomic
`reservations rearm <task> --permit --reason <reason>` action; doctor does not
mutate task state.

`disable` and `enable` atomically apply or clear the existing machine-local
supervisor overrides for the whole loop. `side-load` invokes the declared
emitter's on-demand command directly, preserving its producer-owned provenance,
evaluator association, and target-stable dedup.
Disabling prevents a new side-load from starting; like disabling a periodic
emitter, it does not cancel a command that was already in flight.
An explicitly conflicting direct registration remains a separate supervised
unit; loop controls do not guess that a different spec should be stopped.

### Repository issue loops (`agent-dispatch repository-issue-loop`)

A repository can adopt a bounded issue-backlog worker with one complete
`kind: repository-issue-loop` declaration. The registrar expands it into an
epoch-anchored periodic issue-source emitter and one concurrency-one headless
worker lane. No overlay or second policy file is merged into the declaration.

```yaml
name: repository-backlog
kind: repository-issue-loop
repo: owner/project
source: repository-backlog
cadence_seconds: 21600
tick_interval_seconds: 60
quiet_period_seconds: 1800
include_labels: [ready]
exclude_labels: [bootstrap, wontfix]
priority_labels: [priority:high, priority:medium]
batch_size: 3
task_label: repository-issue-work
forge:
  provider: github
  producer_login: issue-bot
reservation:
  label: agent-reserved
  comment: true
  orphan_after_seconds: 3600
pool:
  max_active_processes: 1
  body:
    type: headless
    agent: repository-issue-worker
```

An optional top-level `task_contract:` mapping lets a declaration replace
the created task's `title`, `goal`, `done_criteria`, and/or `prompt`
templates without changing the issue-discovery/reservation engine itself.
Each field is a string template with the placeholders
`{issue_numbers}`, `{issues_bullets}`, `{self_config_clause}`, and
`{worker_guidance}`. This is how `global:backlog-triager` keeps the same
repository-issue-loop forge/emitter mechanism while swapping in a triage-only
task contract instead of the default implementation-through-merge one.

The emitter may tick more frequently than the configured cadence, but each
occurrence is anchored to the Unix epoch. A completed task suppresses a replay
of its occurrence after restart, and any nonterminal loop task backpressures
later occurrences. Eligible issues must satisfy the quiet window and label
policy, then sort by configured priority-label rank, creation time, and issue
number. One goal-bearing task represents at most `batch_size` issues and carries
a loop-wide `exclusive_key`; the lane's concurrency-one cap is defense in depth.
Suppressed occurrences return before forge discovery. Unsuppressed GitHub
discovery fetches issue fields and marker comments in bounded GraphQL pages,
avoiding one comment request per issue.

GitHub is the first forge adapter. It reserves each issue visibly with the
declared label and an ownership marker comment before task creation, promotes
the marker after creation, and reconciles its own orphaned reservation after a
partial failure. A coordinator-atomic canonical repository/issue reservation
elects exactly one winner before task creation when overlapping declarations
race. Opaque acquisition tokens fence stale same-owner bind/release calls, and
an indeterminate create response is resolved by deterministic task lookup
before any release. Each token is renewed before a non-runnable proposed task
is created; the task enters the worker queue only after every issue binds, and
a bind failure abandons it. Later ticks retry approval for fully bound proposed
tasks and terminal abandonment for incomplete ones, retaining reservations
until terminal state is confirmed. Losers visibly release their provisional
marker; an exact shared label remains while a distinct loser label is removed.
Reservations owned by another loop are selection blockers and are never
silently cleared.

**Provider state today.** The provider-neutral backlog surface is realized for
GitHub, Azure DevOps, and Gitea. GitHub uses the label + marker-comment flow
described above; Azure DevOps implements the same list / reserve / claim /
release surface for work-item backlogs through its own adapter; Gitea
implements it through the Gitea REST API (`gitea_provider.py`), configured via
`forge.api_base` (the instance base URL) and an optional `forge.token_env`
(the environment variable holding an API token, default `GITEA_TOKEN`).

The configured producer identity is verified against the selected provider
immediately before every mutation (for example `gh` against the GitHub repo,
the authenticated Azure DevOps surface against its project/work-item backend,
or a Gitea instance's own `/user`/`/repos/{owner}/{repo}` reads); comments
from other authors are untrusted issue data.

**Rehearsing a new or edited declaration before trusting it to run
unattended:** `rehearsal_mode: true` (default `false`) makes every
auto-approval step above a no-op -- the forge-side reservation/label still
binds for real (so the rehearsal is observably real, not a dry run), but the
task itself is deliberately left `proposed` rather than promoted to `queued`,
so no pool worker ever auto-claims it. It stays parked across every later
tick (re-examined and left alone each time, not abandoned) until an operator
explicitly promotes it with `agent-dispatch approve <task-id>` -- at which
point it becomes claimable exactly like any other queued task, and the
normal evaluator/verification path applies unchanged once it completes. This
is the recommended way to validate a brand-new declaration end-to-end (one
real occurrence, one manually-approved task, watched through to completion
via `agent-dispatch watch`/`agent-bridge`) before removing `rehearsal_mode`
and letting it run autonomously. `discover` (below) remains the right first
step when you don't want *any* forge-side side effect yet; `rehearsal_mode`
is the next step once you do.

```bash
agent-dispatch repository-issue-loop setup .copilot-extensions/agent-dispatch/registrar/issues.yaml
agent-dispatch repository-issue-loop inspect .copilot-extensions/agent-dispatch/registrar/issues.yaml
agent-dispatch repository-issue-loop discover .copilot-extensions/agent-dispatch/registrar/issues.yaml
agent-dispatch repository-issue-loop status .copilot-extensions/agent-dispatch/registrar/issues.yaml
agent-dispatch repository-issue-loop doctor .copilot-extensions/agent-dispatch/registrar/issues.yaml
agent-dispatch repository-issue-loop disable .copilot-extensions/agent-dispatch/registrar/issues.yaml \
  --reason "maintenance"
agent-dispatch repository-issue-loop enable .copilot-extensions/agent-dispatch/registrar/issues.yaml
```

`discover` is read-only. `status`/`doctor` report the last emitter success or
failure, staleness, active occurrence, forge-visible reservations, pool state,
and local kill switch. Forge discovery or credential failures are explicit
health failures, not indistinguishable from an empty eligible set. See
[`docs/repository-issue-loop.md`](docs/repository-issue-loop.md) for the worker
contract, migration sequence, and provider boundary, and
[`docs/repository-issue-loop-adoption.md`](docs/repository-issue-loop-adoption.md)
for the declaration schema reference, the available worker identities, and a
worked example for standing up a new declaration from scratch.


### Registrar `extends:` -- recipe references

For ordinary file-based adoption, the
[inactive base files](.agent-dispatch/registrar/templates/README.md) expose
five existing global recipes without copying their implementation or creating
registrations. They are not provider-catalog instances or an activation API.

Any registrar declaration file (not just `repository-issue-loop`/
`reviewer-loop`) may carry an `extends:` key instead of (or in addition to)
spelling out every field directly:

```yaml
extends: "global:<name>"                 # plugin-shipped recipe (see below for the shipped set)
# or
extends: "./recipes/my-loop.yaml"        # repo-local, relative to the repo root
# or
extends: "../other-repo/.../recipe.yaml" # cross-repo, an explicit path

# ordinary override keys sit alongside `extends:`, same file:
name: concrete-lane
repo: owner/name
```

Resolution happens once, before any other registrar processing: `extends:`
is replaced by its referenced recipe document, every string leaf of that
document is filled from the declaration's own scalar override values
(`{param}`-style placeholders -- see below), then the declaration's own
keys (everything except `extends`/`params`) are **deep-merged over** the
filled template -- a nested mapping (`forge:`, `pool:`, `reservation:`,
...) merges key-by-key; a list or scalar is replaced wholesale, never
concatenated; the declaration's own value always wins on conflict -- and
the result is an ordinary `kind:`-shaped declaration indistinguishable from
one written out by hand. A declaration with no `extends:` key is
completely unaffected.

**Placeholder substitution.** A recipe template's string fields may contain
`{param}` tokens, filled from the declaration's own scalar (`str`/`int`/
`float`/`bool`) field values before the deep-merge step:

```yaml
# the recipe template:
spec:
  command: ["review", "{repo}", "--login", "{producer_login}"]

# the concrete declaration:
extends: "./recipes/review-loop.yaml"
repo: owner/name          # an ordinary field: fills {repo} AND is merged into the output
params:
  producer_login: issue-bot  # substitution-only: fills {producer_login}, never merged in
```

An ordinary override field (like `repo` above) both fills a placeholder
*and* becomes part of the resolved declaration, since it's a legitimate
field in its own right. The reserved `params:` block is for a value the
template needs purely for substitution but that isn't itself a valid
top-level declaration field (e.g. a provider login interpolated into a
nested command string) -- it's used to fill placeholders and then
discarded, never merged into the output. If the same key appears in both
an ordinary field and `params:`, the `params:` value wins for substitution
(only for substitution -- the ordinary field still ends up in the resolved
declaration as always). An unresolved placeholder (no matching override or
`params` entry) is left completely intact, and only a bare `{identifier}`
token is ever recognized -- a template's prose may freely contain literal
unrelated braces (e.g. documenting an expected JSON shape like
`{"decision": "emit"}`) without being mistaken for a placeholder or
breaking substitution.

A repo-local or cross-repo ref is a plain file path (relative paths resolve
against the repo root when known, otherwise the declaration file's own
directory), read with the same suffix contract (`.yaml`/`.yml`/`.json`)
every other declaration file uses; a `global:<name>` ref looks up a
plugin-shipped recipe built into
`agent_dispatch.registrar_recipes.GLOBAL_RECIPES`.

**Shipped global recipes.** Eight named recipes ship today. Four are the base
archetype recipes (`reviewer`, `conflict-resolution`, `goal-driven`,
`repository-issue-loop`). `backlog-triager`, `issue-reproducer`, and
`effort-builder` are thin named instantiations of the existing
`repository-issue-loop` engine, while `effort-driver` is the repo-local
active-effort recipe and expands to `kind: effort-driver-loop` rather than the
forge-backed issue engine. Each recipe covers the fields real adopters already
repeat verbatim (shared exclude-label conventions, the headless pool body type,
the archetype's standing-conduct charter) while leaving everything genuinely
repo-specific (target repo, forge producer login, task label, emitter discovery
command, evaluator verdict-application policy) for the declaration itself to
supply:

| `global:` name | Resolves to | What it supplies by default |
|---|---|---|
| `repository-issue-loop` | `kind: repository-issue-loop` | The common `exclude_labels` set (`bootstrap`/`wontfix`/`invalid`/`duplicate`/`question`) and `pool.body.type: headless`. Genuinely thin -- what the loop is *for* varies completely per adopter, so no charter/identity default is supplied. |
| `goal-driven` | `kind: repository-issue-loop` | The same defaults as above, plus `worker_identity: goal-driven` (a built-in identity: drive the assigned issue's stated goal to completion through one or more pull requests, suspend/resume on external waits, never supersede another contributor's open PR). The standing-loop counterpart of this package's ad-hoc `goal-driven` CLI recipe -- same standing-conduct clauses, reused rather than duplicated. |
| `backlog-triager` | `kind: repository-issue-loop` | The same common loop defaults as `repository-issue-loop`, plus `worker_identity: backlog-triager`, `require_verification: true`, and `evaluator_ref: backlog-triager`. The built-in identity handles the shared backlog-triage shape (classify the issue, confirm it is a legitimate bug, assign priority, apply the repository's own triage markers, and ensure it is attached to tracked effort work before triage is considered complete). The *exact* triage label/body-marker schema and what counts as "assigned to an effort" stay repository-specific and are enforced by a consumer-supplied trusted evaluator registration under that `evaluator_ref`; this package deliberately does not hardcode one repo's label taxonomy into every adopter. |
| `issue-reproducer` | `kind: repository-issue-loop` | The same common loop defaults as `repository-issue-loop`, plus `worker_identity: issue-reproducer`, `require_verification: true`, and `evaluator_ref: issue-reproducer`. The built-in identity handles the shared reproduction-only shape (attempt reproduction with relevant repo/stack strategies, attach durable evidence, and leave either a reproducible marker or a not-reproducible outcome plus strike marker). The *exact* evidence/comment schema, reproducible/not-reproducible tags, and strike-marker convention stay repository-specific and are enforced by a consumer-supplied trusted evaluator registration under that `evaluator_ref`; this package deliberately does not hardcode one repo's issue-process vocabulary into every adopter. |
| `effort-builder` | `kind: repository-issue-loop` | The same common loop defaults as `repository-issue-loop`, plus `worker_identity: effort-builder`, `require_verification: true`, and `evaluator_ref: effort-builder`. The built-in identity handles the shared planning-only shape: take a bounded set of already-triaged related issues (for example a filtered query result or an explicit `issue_numbers` set), group them into one coherent tracked effort, create or join that effort, assign every selected issue to it, and stop once the effort's own tracking artifact has reached the repository's review gate. The *exact* effort-assignment marker and review-gate evidence stay repository-specific and are enforced by a consumer-supplied trusted evaluator registration under that `evaluator_ref`; this package deliberately does not hardcode one repo's effort schema into every adopter. |
| `effort-driver` | `kind: effort-driver-loop` | `worker_identity: effort-driver`, `require_verification: true`, and `evaluator_ref: effort-driver`. Unlike the forge-backed `repository-issue-loop` family, discovery is repo-local: the emitter recursively sweeps `<state_root>/efforts/active/**/README.md` for active effort READMEs, so either a flat `efforts/active/<slug>/README.md` layout or one nested an extra level deep (for example `efforts/active/<repo>/<slug>/README.md`, when one state root serves several repos) is discovered the same way -- an effort's identity is always its immediate parent folder name, regardless of how deep that folder sits, with no separate nesting-depth config knob. A slug found at more than one path is rejected as an authoring conflict (rename one) rather than picked arbitrarily. Discovery still requires an explicit `effort_slugs` selector so it drives only already-assigned efforts, never every draft in the tree by default. The built-in identity handles the shared execution-only shape: drive an already-assigned effort relentlessly through its remaining PRs and tightly-coupled bug fixes until it reaches archive state. The *exact* archive-state evidence, PR-proof shape, and constituent-issue-resolution contract stay repository-specific and are enforced by a consumer-supplied trusted evaluator registration under that `evaluator_ref`; this package deliberately does not hardcode one repo's effort archive schema into every adopter. |
| `reviewer` | `kind: reviewer-loop` | `pool.body.type: headless` plus a default `pool.body.charter`: a generalized (no `{repo}`/`{pr}` placeholders -- those vary per discovered PR and live in that PR's own task, not this static charter) standing-reviewer charter covering the `land=self`/`land=author` landing models, suspend/resume, the no-unattended-supersession default and its operator-directed Maintainer exception, and stagnation handling. |
| `conflict-resolution` | `kind: reviewer-loop` | Same pool defaults as `reviewer`, with a charter specialized to taking a stuck, conflict-producer-opened PR the last mile: rebase, resolve, force-push back over the same PR head, never open a second PR. |

A declaration can still override any of these defaults outright (an
ordinary scalar/mapping override replaces the template's value, same
deep-merge rule as everywhere else) -- e.g. `extends: "global:reviewer"`
plus its own `pool.body.charter` to replace the shipped default charter
entirely, or its own `worker_identity`/`exclude_labels` to replace
`global:goal-driven`'s or `global:repository-issue-loop`'s defaults. For
`global:backlog-triager`, the expected adoption shape is: use the shipped
recipe/identity as the shared generic half, then register the repo's own
trusted evaluator named `backlog-triager` to validate its concrete triage
label/marker schema and effort-assignment convention. `global:issue-reproducer`
follows the same split: the shipped recipe/identity owns the generic
reproduction workflow, while a repo-scoped trusted evaluator named
`issue-reproducer` validates the repo's concrete evidence/comment schema and
its reproducible / not-reproducible / strike-marker convention.
`global:effort-builder` follows the same pattern: the shipped recipe/identity
owns the generic grouping-and-effort-creation workflow, while a repo-scoped
trusted evaluator named `effort-builder` validates the repo's concrete
effort-assignment convention and what "that effort reached the review gate"
means there (for example an open or merged effort-creation PR).
`global:effort-driver` mirrors that split for the execution half: the shipped
recipe/identity owns repo-local active-effort discovery plus the generic
drive-through-archive worker contract, while a repo-scoped trusted evaluator
named `effort-driver` validates the repo's concrete archive-state evidence
shape (for example which archive path, which merged-PR proof, and how the
effort demonstrates its constituent issues are resolved or transferred).

To discover the worker identities a declaration can select -- the packaged
built-ins above plus any repository overrides -- use the read-only
`identities` verbs. They resolve through the same tiers as `worker_identity`
itself (marketplace overlay, repo-local, legacy repo-local, packaged), so the
reported `source`/`path` is exactly what a declaration would load:

```bash
agent-dispatch identities list [--repo-root PATH]         # JSON: [{name, description, source, path, shadows, error}]
agent-dispatch identities show <name> [--repo-root PATH]  # the same fields plus the full markdown `rules` body
```

See [`docs/repository-issue-loop-adoption.md`](docs/repository-issue-loop-adoption.md)
§2 for the field meanings and the resolution order.

**Adoption boundary and provider matrix.** The shipped recipe library gives a
consumer the shared loop shape and lifecycle contract; it does not erase the
remaining provider boundaries:

- Backlog-side provider neutrality is realized for GitHub, Azure DevOps, and
  Gitea.
- Reviewer-side provider neutrality is still partial. The `reviewer-loop`
  engine and its `global:reviewer` / `global:conflict-resolution` recipes
  exist, and the read-side observation adapter surface plus provider-aware
  poll helper now cover GitHub, Azure DevOps, and Gitea; however, the
  forge-facing webhook receiver plus the worker's direct verdict-posting /
  merge-or-close action path are still GitHub-shaped, and no live Azure
  DevOps or Gitea trigger/poll producer is wired yet.
- `global:pr-reviewer` pairs `reviewer-loop` with a `pr_service:` block that
  synthesizes a built-in `pr_service_reviewer` emitter and companion
  `PRServiceReviewerEvaluator` inside `agent-dispatch` for both GitHub and Gitea
  repositories, leaving `pool.body.charter` free for the consuming repo's own
  role/charter overlay. `agent-pull-requests` remains strictly unaware of
  `agent-dispatch`: the emitter subscribes directly to the `agent-pull-requests`
  HTTP master endpoint (`agent-pull-requests.repository-cache/v1`:
  `capabilities`, `subscribe`, `events`, `acknowledge`, `next-actions`, and
  `audit`) and owns all task creation, retained-task steering, retained
  relevance observation, and whole-goal submission verification directly through
  `DispatchClient`. When pointed at an older HTTP master that has not yet
  enabled `subscriptions`, the emitter degrades gracefully to cursor-pinned
  `next-actions` polling unless `require_subscription: true` is declared.
- For `global:backlog-triager`, `global:issue-reproducer`,
  `global:effort-builder`, and `global:effort-driver`, the shared recipe stops
  at the reusable lifecycle contract. The consuming repo still supplies its own
  trusted evaluator registration for the repo-specific schema (labels, markers,
  archive evidence, effort-linking rules, and similar local policy).

There is no path-traversal hardening on a file-path ref today; a
declaration author is already a trusted party for the repo's own registrar
declarations.

**Worked migration example.** A hand-written `repository-issue-loop`
declaration:

```yaml
name: my-backlog
kind: repository-issue-loop
exclude_labels: [bootstrap, wontfix, invalid, duplicate, question]
repo: owner/name
source: my-backlog
cadence_seconds: 28800
task_label: my-backlog-work
forge: {provider: github, producer_login: my-bot}
reservation: {label: agent-reserved}
pool:
  max_active_processes: 1
  body: {type: headless, agent: my-worker}
```

becomes, with `extends:`, the same five genuinely repo-specific fields and
nothing else:

```yaml
name: my-backlog
extends: "global:repository-issue-loop"
repo: owner/name
source: my-backlog
task_label: my-backlog-work
cadence_seconds: 28800
forge: {provider: github, producer_login: my-bot}
reservation: {label: agent-reserved}
pool: {max_active_processes: 1, body: {agent: my-worker}}
```

(`exclude_labels` and `pool.body.type` are dropped entirely -- the recipe
already supplies them; every field that *is* still spelled out is
genuinely repo-specific, matching exactly what the sub-plan calls the
"fields a real declaration commonly varies".)

A hand-written `reviewer-loop` declaration with repo-local emitter wiring and
an inline copy of the stock standing-reviewer charter collapses the same way:

```yaml
name: external-review
kind: reviewer-loop
repo: github.com/example/project
task_label: external-review
stale_after_days: 7
emitter:
  command: ["python", "tools/reviews.py", "discover"]
  interval_seconds: 60
  cwd: "../.."
  task_output: json
  side_load:
    command: ["python", "tools/reviews.py", "side-load", "{change_ref}"]
evaluator: {evaluator_spec: {rules: []}, interval: 30}
pool:
  max_active_processes: 2
  body:
    type: headless
    agent: reviewer
    charter: |
      You are a standing reviewer for this pool's target repository...
```

becomes:

```yaml
name: external-review
extends: "global:reviewer"
repo: github.com/example/project
task_label: external-review
stale_after_days: 7
emitter:
  command: ["python", "tools/reviews.py", "discover"]
  interval_seconds: 60
  cwd: "../.."
  task_output: json
  side_load:
    command: ["python", "tools/reviews.py", "side-load", "{change_ref}"]
evaluator: {evaluator_spec: {rules: []}, interval: 30}
pool:
  max_active_processes: 2
  body: {agent: reviewer}
```

The repo still owns the genuinely local parts (its discovery command,
evaluator registration, worker agent name, and any lane-specific
concurrency/filtering), but the shared standing-reviewer charter and headless
body type are no longer a repo-local copy.

**Chaining `extends:` (any already-resolved declaration is a valid base).**
`extends:` is not fenced to the eight named `global:` recipes above -- any
ref (`global:<name>`, a repo-local path, or a cross-repo path) may itself
point at a document that carries its *own* `extends:` key, and that is
resolved recursively before merging. A declaration can chain through
several hops:

```yaml
# recipes/review-loop.yaml (repo-local, itself extends a global recipe)
extends: "global:reviewer"
stale_after_days: 7

# the concrete declaration:
name: external-review
extends: "./recipes/review-loop.yaml"
repo: github.com/example/project
```

resolves the same as writing out `global:reviewer`'s own fields, then
`review-loop.yaml`'s overrides (`stale_after_days: 7`), then the concrete
declaration's own overrides (`repo: ...`) -- each hop's overrides deep-merge
over the previous hop's resolved result, closest override wins, same rule
as a single-hop `extends:`. Each hop's own nested `extends:` ref resolves
against *that hop's own* file's directory (or the plugin root for a
`global:` ref) -- never the original declaration's directory -- so a
cross-repo base's own repo-relative ref still resolves correctly against
its own repository rather than the consuming repo. A chain that revisits
the same resolved ref (`A` extends `B` extends `A`) raises a clear
`RegistrarError` naming the full chain (`A -> B -> A`), never a
`RecursionError`; an excessively long (but non-cyclic) chain raises the
same way once it exceeds a fixed maximum depth. Placeholder substitution
and the override deep-merge both apply correctly at every hop, in order.

Supported path fields retain their nearest defining hop. Inherited
`emitter.spec.cwd` and `reviewer-loop.emitter.cwd` resolve relative to that
declaration's directory, including when a later hop finally fills a
placeholder. An explicit field override starts a new origin.
`repository-issue-loop.worker_identity` remains a named selector: its
repository-local identity tiers come from the defining declaration's
repository (or plugin payload), not the outer leaf's execution cwd.
Canonical/legacy registrar directories and repository/plugin roots identify
that context; an arbitrary standalone template without one uses its own
directory. Shipped `global:` identity defaults bind in the declaration
that first instantiates them, including its explicit `execution_repo`,
preserving normal repository-local overrides. An authored selector likewise
retains that defining declaration's effective identity context, even if a
later hop selects a different execution repository.
Pure `extends`/`params` aliases remain transparent: they carry an unbound
global identity default until the first specializing declaration.
Direct declarations retain their existing leaf-file/repository behavior.

Expansion preserves the identity context separately as generated emitter
`spec.worker_identity_cwd`; it does not load identity files during shape
validation or change the loop's execution cwd. Named repository origins stay
named through registration and resolve through the existing resource owner
when the identity is actually used.

Script-forge fields retain their raw values through resolution so admission
still refuses an inherited *relative* `forge.command`/`forge.cwd` whose
nearest defining hop is cross-repository. Absolute and named resource values,
same-repository definitions and explicit leaf overrides retain their valid
behavior. Provenance tracking is not permission to normalize a cross-repo
relative script path before that refusal.

**Cross-origin addressing (`plugin:<name>:<path>`) -- any registrar can
extend any other, regardless of where each lives.** A reference's *origin*
(a repo checkout's own declarations, or a specific installed plugin's own
bundled recipes) is independent of its *direction*: all four crossings
work --

| Extending declaration lives in... | ...extending a recipe in | Ref form |
|---|---|---|
| A repo | Another repo (cross-repo) | a plain path, e.g. `"../other-repo/.../recipe.yaml"` |
| A repo | A plugin | `global:<name>` (this plugin's own built-ins) or `plugin:<name>:<path>` (**any** active plugin's own bundled recipes, addressed by name) |
| A plugin | Another plugin | `plugin:<name>:<path>`, resolved against the named plugin's own live root |
| A plugin | A repo | a plain path naming that specific repo's file (mechanically identical to the repo-to-repo case -- a plugin that needs to reach one known repo's file names it directly; there is no name-based "address a repo" ref, since a plugin generally should not know, or depend on, a specific consuming repo) |

`plugin:<name>:<relative-path>` resolves `<name>` against every
currently **active** plugin (`plugin_activation.resolve_active_plugins()`
-- the same identity-verified live-root resolution a `registrar.d`
manifest's own `plugin_root` is validated against), then reads
`<relative-path>` relative to that plugin's root. Two active plugins
sharing the same bare name across different marketplaces is ambiguous and
rejected with a clear error naming every candidate source; disambiguate
with `plugin:<name>@<marketplace>:<path>`. A `plugin:` ref's path must
stay inside the named plugin's own root (no `..` escape, no absolute
path) -- it exists specifically to scope a reference to *that plugin's
own* content, and an escaping ref fails loudly rather than silently
reaching unrelated content. A plugin-owned recipe reached this way is
itself first-class in the chain: its own nested `extends:` ref (`global:`,
another `plugin:`, or a plain path) resolves against *its own* root, the
same per-hop directory-provenance guarantee repo-to-repo chaining already
has -- a plugin-to-plugin-to-plugin chain is exactly as safe as a
repo-to-repo-to-repo one.

**Circular-dependency prevention is origin-agnostic.** The existing
cycle/depth guard (`A -> B -> A` raises a clear `RegistrarError` naming the
full chain; an excessively long acyclic chain raises once it exceeds a
fixed maximum depth) tracks each ref's **resolved identity** -- a
`global:<name>` string, or a fully-resolved absolute path -- regardless of
whether that path was reached through a plain repo-local/cross-repo ref or
through a `plugin:` ref's name-based lookup. A cycle that crosses between
two plugins, between a plugin and a repo, or any mix of the four
directions above, is caught exactly the same way a same-origin cycle is;
there is no separate, origin-aware cycle rule to maintain.

**`script` forge provider (a script-path hook inside `repository-issue-loop`'s
own engine).** When no named recipe fits a domain's backlog source --
nothing forge-shaped to poll -- `repository_issue_loop`'s `forge.provider`
may be `script` instead of `github`/`azure-devops`/`gitea`. The declaration
names a script; `repository_issue_loop` keeps owning the loop (scheduling,
leasing, quiet-period, dedup) and invokes that script once per backlog
operation -- the script supplies only the domain-specific decision, never
the loop shape:

```yaml
name: internal-health-queue
extends: "global:repository-issue-loop"
repo: internal-health-queue          # the script's own backlog label -- not `owner/name`
source: internal-health-queue
task_label: internal-health-queue-work
cadence_seconds: 300
forge:
  provider: script
  command: ["python", "scripts/health_queue_backlog.py"]
  # cwd and timeout_seconds are optional -- cwd defaults to the declaring
  # repo root, timeout_seconds defaults to 30s (matching ScriptEvaluator).
reservation: {label: agent-reserved}
pool:
  max_active_processes: 1
  body: {agent: health-worker}
```

The script is invoked once per operation, named via a trailing
`--op <name>` argument (`list_open_issues` / `reserve` / `claim` /
`release`), with a structured JSON request object on stdin and expected to
print a structured JSON response object on stdout:

| Op | Request (stdin) | Response (stdout) |
|---|---|---|
| `list_open_issues` | `{"repo": "<repo>"}` | `{"issues": [{"number": int, "title": str, "url": str, "labels": [str, ...], "created_at": number, "updated_at": number, "reservations": [...]}]}` |
| `reserve` | `{"repo", "issue", "reservation"}` | (ignored) |
| `claim` | `{"repo", "issue", "reservation", "task_id"}` | (ignored) |
| `release` | `{"repo", "issue", "reservation", "reason"}` | (ignored) |

Every request also carries `producer_login` when the declaration sets one.
A non-zero exit is always a real error (the script's stderr is surfaced,
truncated, in the raised exception); a timeout, a start failure, or a
malformed/non-JSON/wrongly-shaped stdout are equally real errors -- never
silently treated as an empty success. `forge.command`'s first element (the
script path) and `forge.cwd`, when relative, resolve against the declaring
repo root, never the daemon's own incidental working directory; a `.py`/
`.sh`/`.ps1` script is automatically prefixed with the interpreter/shell its
suffix requires so it runs on Windows too. An optional `forge.namespace`
pins the coordinator resource-key identity explicitly (recommended for a
redundant/failover deployment); absent one, it is derived from the
declaration's own as-declared command/cwd/repo-identity. An optional
`forge.backlog` decouples the label the script sees from `repo`, which
otherwise also doubles as the task's own routing lane.

**Worked migration example: a hand-written `command:`-backed emitter
becomes a `script`-provider `repository_issue_loop`.** A bespoke emitter
polling an internal API directly, reimplementing scheduling and dedup
itself:

```yaml
name: internal-health-queue
kind: emitter
spec:
  command: ["python", "scripts/poll_health_queue.py"]
  interval_seconds: 300
  cwd: "."
  task_output: json
pool:
  max_active_processes: 1
  body: {type: headless, agent: health-worker}
```

Its own `poll_health_queue.py` owns everything: polling cadence, which
items are already claimed, leasing, and producing one task per eligible
item -- all logic this package's `repository_issue_loop` engine already
provides generically. Migrated to a `script`-provider
`repository_issue_loop`, the engine takes over scheduling/leasing/dedup and
the script shrinks to the four backlog operations above:

```yaml
name: internal-health-queue
extends: "global:repository-issue-loop"
repo: internal-health-queue
source: internal-health-queue
task_label: internal-health-queue-work
cadence_seconds: 300
forge:
  provider: script
  command: ["python", "scripts/health_queue_backlog.py"]
reservation: {label: agent-reserved}
pool:
  max_active_processes: 1
  body: {agent: health-worker}
```

`scripts/health_queue_backlog.py` replaces `poll_health_queue.py`'s mixed
polling-and-leasing logic with four small, stateless operations (read the
queue and report open items; mark one reserved; mark one claimed once a
task starts; mark one released on abandonment) -- the reusable
`repository_issue_loop` engine now owns the scheduling, leasing, and dedup
that the bespoke emitter previously had to reimplement itself.

### Reactive webhook producer (`agent-dispatch webhook`)

A small HTTP app that maps three generic, forge-neutral event shapes onto tasks:

- `POST /webhook/pr` -- a git-forge PR event; when **merged**, creates a
  follow-up task (`source=pr-webhook`, `origin_ref=pr/<n>`) in the lane derived
  from the payload's repository remote. Handles the shape GitHub and Gitea share.
- `POST /webhook/telemetry` -- a monitoring alert; a **firing** alert creates a
  remediation task (`source=telemetry`). Accepts an Alertmanager-style
  `{"alerts": [...]}` batch or a single flat alert object.
- `POST /webhook/issue` -- a git-forge issue event (GitHub's `issues` webhook
  shape, which Gitea mirrors closely enough to reuse). Driven by a list of
  independent **rules** (`config["issues"]`) rather than one fixed template, so
  several label-watching backlogs can share one listener. Each rule matches on
  issue `action` (default `opened`/`labeled`/`label_updated` -- the latter is
  Gitea's own label-change action name, fired for both additions and
  removals; a pure removal, with no `changes.added_labels`, is treated as a
  no-op and never enqueues) and a set of required forge labels, optionally
  restricts to a repo allowlist, and creates a task
  (`source=issue-webhook`, `origin_ref=issue/<n>`) with a deterministic
  `dedup_key` of `<task_label>:<repo full name>#<issue number>` -- this is the
  reactive half of a "webhook-primary, polling-fallback" pair: a deployer-owned
  periodic poller using the same dedup-key shape is an idempotent backstop for
  a missed or undelivered webhook **while the first task is still
  non-terminal** (the dedup key releases once its task completes/is abandoned,
  so a very late redelivery or poll after that point mints a fresh task rather
  than being recognized as a repeat).

Every task carries a deterministic `dedup_key`, so a redelivered webhook
doesn't double-enqueue **as long as the original task is still in flight** --
see the caveat above for what happens after it reaches a terminal status.
Behavior (templates, base-branch/severity/label allowlists, the coordinator
URL) is set in an optional JSON config. Two authentication mechanisms are
supported, and `github_secret` takes precedence when both are configured:
`github_secret` verifies GitHub's own `X-Hub-Signature-256` HMAC header (the
mechanism a real GitHub webhook delivery actually uses -- GitHub never sends
a bearer header); `inbound_token` is a simple shared-secret bearer check for
any other caller (a Gitea delivery, a manual/scripted trigger). Both also
accept an env-var fallback (`AGENT_DISPATCH_WEBHOOK_GITHUB_SECRET` /
`AGENT_DISPATCH_WEBHOOK_INBOUND_TOKEN`) when the config key is omitted --
for a declarative registrar deployment (`kind: emitter`, no `command` key),
the config dict *is* the committed registrar spec, materialized verbatim to
a file; it must never carry a literal secret, so a deployer sets the real
value via a local, non-committed env file instead.

```bash
agent-dispatch webhook --config webhook.json --host 127.0.0.1 --port 9331
```

### Evaluator -- a producer's lifecycle handler (`agent-dispatch evaluate`)

A producer puts work on the queue; a **whole-goal evaluator** decides whether a
verification-gated submitted task is actually done. It is event-triggered, not a
polling audit loop: the coordinator invokes it when a task first reaches
`task.submitted`, when an operator explicitly backfills a named submitted task
(`agent-dispatch verify-submitted --evaluator-ref <name> <task-id>...` for a
legacy row that is not yet opted in, or the same command without
`--evaluator-ref` for an already-flagged row), and when a subscribed emitter's
event note re-triggers a still-submitted task after external state changes.

Two evaluator kinds are supported:

- **Declarative `SpecEvaluator`** — a `rules` list matching on the event/task
  fields and returning `confirm` / `abandon` / `noop` / `reject`.
- **Trusted script evaluator** — a separately registered opaque selector mapped
  to a fixed `argv`, run with `shell=False` and no caller-supplied arguments;
  the task's `evaluator_ref` names that selector, never a literal command.

For the verification gate itself, evaluators may decide only **complete**,
**abandon**, **noop**, or **reject**. They do not rewrite the task goal, perform a generic
progress audit, or run as an interval sweep.

```bash
# apply an evaluator to an event read from stdin (a hook/producer pipes it in):
echo '{"type":"task.submitted","task":{"id":"t1","labels":["recipe:reviewer"],"status":"submitted","origin_ref":"o/n#42"}}' \
  | agent-dispatch evaluate --spec evaluator.json --repo o/n
agent-dispatch evaluate --spec evaluator.json --event-file event.json --dry-run
agent-dispatch verify-submitted t1 t2
```

Spec shape (JSON): either a `rules` list, each with `on` (event type, or a
list), an optional `when` predicate (`labels_any` / `labels_all` / `status` /
`source`), and `confirm` / `abandon` / `noop` behavior; or a trusted `scripts`
registry mapping opaque evaluator refs to fixed argv lists. The **degenerate
case is the ad-hoc kick**: a one-off task with no evaluator still runs -- an
evaluator is opt-in judgment, never required. See
[`visions/plugins/agent-dispatch`](../../visions/plugins/agent-dispatch/README.md)
(§Concepts/*The evaluator*, §Features/*emitters-and-evaluators*).

#### Rejection and same-session recovery

An evaluator can reject an incorrect whole-goal completion claim:

```json
{"decision":"reject","reason":"The external goal remains open; the submitted verdict was already obsolete","feedback":{"stale_verdict":true,"next":"Suspend until a fresh author submission or terminal closure"}}
```

`reason` is required, nonblank, NUL-free UTF-8 text (at most 4096 bytes).
`feedback` is optional (`null` or a JSON object), encoded as strict UTF-8 JSON
without NaN/Infinity (at most 16384 bytes in compact encoding). Unknown decision
keys are rejected. Declarative rules use
`"reject":{"reason":"...","feedback":{...}}` instead of `confirm` or `abandon`.
Only coordinator-owned whole-goal verification applies rejection; the general
`evaluate` command can preview it with `--dry-run`, but cannot apply an unfenced
rejection from a caller-provided lifecycle event.

The coordinator atomically restores `submitted -> started`, the recorded
`completed_by` owner, and the same exact `owner_session_id`. Task ID, generation,
goal, progress, routing, and attachment history remain unchanged. It clears
the current completion projection so a later submission can publish a fresh
result, but saves the inspected result, reference, completing identity, and
timestamps in the ordinary durable steer history under
`fields.verification_rejection.submission`; `reason` and `feedback` sit alongside
that snapshot. The audit records the rejection and SSE emits `task.rejected`
without exposing the result body. This closes the *review-exact-submission*
portion of the task-outputs-and-review vision without introducing a second
conversation store.

State recovery, feedback, and an exact-session wake are committed in one
transaction. The existing coordinator wake outbox delivers the reason and asks
the owner to `steer take <id> --all`; structured feedback and submission evidence
are read there rather than embedded in the nudge. Delivery failures retry with
the same operation ID and remain visible through `wakes <id>`. A matching retry
of the same inspected submission while its recovered incarnation is unchanged
adds neither another steer nor another wake.

Generation, submitting owner/session, `submitted` status, and `updated_at`
fence the decision. Missing exact owner/session identity, other held work under
that owner or session, an operator hold, a latest reservation that is not
`spawned` (including a stopped `cold` body), or already-begun session retirement
fails explicitly and leaves the submission pending. There is no replacement
task, owner reassignment, new conversation, or unsafe repair of a retirement
already in flight. The supervisor preserves verification-gated submitted
conversations until their evaluator accepts or abandons them.

Upgrade the coordinator and supervisor runtime before enabling a consumer
evaluator that emits `reject`; older runtimes reject the new decision rather
than implementing recovery. No registration or database migration is needed.
For a staged rollout, activate supervisor retention first, then the coordinator,
and only then enable consumer rejection decisions. Existing installer-driven
coordinator cutover and supervisor singleton handoff remain the activation seams;
rejection does not introduce another resident process or change their drain
protocols. A retirement begun by an older supervisor remains a surfaced recovery
blocker, not permission to resurrect its session.
Domain evidence and feedback remain the evaluator's responsibility: dispatch
does not infer stale verdicts, PR freshness, or terminal domain state from queue
rounds or head snapshots. For a review that lasts until merge/abandonment, a
posted verdict is progress followed by **SUSPEND**, never a progress **SUBMIT**.

## Recipes (loop archetypes)

A **recipe** is a packaged *shape* of long-running agentic work -- a charter
template plus the suspend/resume rhythm and the resolution it drives toward. Four
archetypes ship in-box: **reviewer** (review under an explicit `land=self|author`
model),
**conflict-resolution** (take the last mile of a stalled change), and
**goal-driven** (drive an arbitrary goal through PRs), and **worktree-audit**
(produce a bounded private report without candidate mutations). A recipe is a *first-class,
directly-invokable* capability: you can kick a one-off from the CLI with only a
coordinator + a worker body -- no standing service, emitter, or evaluator is
required (the "recipes run ad-hoc" path). The audit recipe always requires
independent report verification; its driver never executes resolve/unwind.

```bash
agent-dispatch recipes list                       # the available recipes + their params
agent-dispatch recipes describe reviewer          # full descriptor (templates, suspend-on, resolution)

# render a recipe's fields without creating anything (inspect / dry-read):
agent-dispatch recipes render reviewer --param repo=owner/name --param pr=42 --param land=author

# carve an ad-hoc task from a recipe (and, with --spawn, embody a worker to drive it):
agent-dispatch recipes kick reviewer --param repo=owner/name --param pr=42 --repo owner/name --spawn
agent-dispatch recipes kick reviewer --param repo=owner/name --param pr=42 --dry-run   # preview the create call
```

`kick` reuses the ordinary `create` path, so it inherits lane resolution, dedup,
and the `--spawn`/`--spawn-backend` embodiment (default `embody`: a CLI autopilot
in a fresh worktree with a full checkout -- the right body for a recipe). A
**reserved-work `dedup_key`** is derived from the recipe target. For reviewers,
the identity is the repository + pull-request reference only, so landing-policy,
base-branch, or guidance drift cannot fork a live review. Once that generation
is terminal, the queue releases the key and permits a later review generation
(override with `--dedup-key`). The source-work recipes' rendered charters reaffirm the two safety
invariants -- *drive the worktree to a clean resolved state on abandon* and *report
what you did* -- so a worker carries them even on the ad-hoc, no-service path. See
[`visions/plugins/agent-dispatch`](../../visions/plugins/agent-dispatch/README.md)
(§Concepts/*The recipe*, §Features/*loop-recipes* + *recipes-run-ad-hoc*).

### Report-only worktree conclusion audit

Use the `auditing-worktree-conclusions` skill for the approval and private
workspace flow. `worktree-audit` requires four explicit parameters: `scope`
(registered local project), `candidates` (1-5 exact IDs, comma-list or JSON),
`report_dir` (approved absolute private directory), and `budget_minutes`
(1-30). `render` and `kick --dry-run` perform no queue or lifecycle writes.
Installing this capability never creates a worker or schedule.

After explicit pilot approval, `kick` creates a goal task with report-only
policy, coordinator-local project spawn exclusivity, stable normalized-roster
dedup and `require_verification=true`. CLI, local MCP and HTTP MCP preserve
those execution controls. The CLI rejects `--no-require-verification` for
this recipe. The charter also lives at `charter show worktree-audit`.

The worker may write only its own task progress/result and approved private
report artifacts. Questions are proposed steering in the report, not posted
candidate cards; unknown/incomplete evidence and unreviewed budget remainders
remain explicit holds. No candidate edits, source work, claim releases,
finalization, removal or recurring producer is authorized.

`recipes check-report --report <path>` with the original four parameters
checks the `worktree-conclusion-audit/v1` report's exact roster, empty
`actions_taken`, bounds, evidence references and retained-work reasons.
Before reading, it resolves the approved directory and report path, rejects
reports outside that directory (including traversal/symlink escapes), and
requires an existing approved directory.
It does not prove evidence truth or that no mutations occurred. A human or
separately authorized trusted evaluator corroborates those before confirming
the submitted report. This is an advisory charter, not an OS-level read-only
sandbox or a removal safety primitive.

The reviewer defaults to backward-compatible `land=self`: the reviewer owns
landing and is not done at a verdict. With `land=author`, the reviewer posts and
records its verdict, then suspends without holding worker capacity while the
author owns updates and landing. It resumes on change, supersession/closure, or
an explicit expiry/abandon decision. Tasks carry distinct `landing:*` and
`resolution:reviewer-*` labels so evaluators cannot apply self-land completion
rules to an author-land review.

### Registered emitter side-load

`recipes kick` is deliberately self-tracked (`source=recipe`). To send a single
change through a standing producer, declare an emitter `side_load.command` with
a `{change_ref}` placeholder and use its registered handle:

```json
{
  "id": "repository-reviews",
  "command": ["review-source", "discover"],
  "interval_seconds": 300,
  "task_output": "json",
  "evaluator_ref": "repository-review-lifecycle",
  "side_load": {
    "command": ["review-source", "side-load", "{change_ref}"]
  }
}
```

```bash
agent-dispatch emitter side-load <registration-id> owner/name#42
```

With `task_output=json`, discovery and side-load commands emit one task object
or a list of task objects on stdout. Each object contains `title` plus ordinary
create fields (`repo`, `prompt`, `labels`, `dedup_key`, and so on).
agent-dispatch authors the tasks and forcibly stamps `source=emitter` by
default,
`origin_ref=<emitter id>`, and the declaration's `evaluator_ref`; command output
cannot spoof that provenance. A command emitter may declare a non-empty
`source` to use a dedicated producer identity; existing declarations that omit
it retain `source=emitter`. The same operation is exposed as
`dispatch_emitter_side_load` by local and coordinator-hosted MCP.

An evaluator registration may declare the same `evaluator_ref`. Its service
consumes only terminal tasks stamped by that producer association; supervised
pools continue to select ordinary task attributes and never own evaluator
judgment.

The repository declaration names an acting identity and commands, never
credentials. Tokens remain in the existing runtime/auth boundary. Change
content is untrusted data: side-load/discovery commands must not execute target
branch code by default, and any sandboxed test or `land=self` permission is an
explicit repository policy. An identity that cannot approve or land records a
visible blocked/terminal outcome instead of retrying indefinitely.

### Emitter command receipts (`agent-dispatch emitter receipts`)

For optional authoritative source checks over these receipts, see
[emitter relevance](docs/emitter-relevance.md).

A `task_output=json` command-emitter authors tasks on every tick, but the
resulting ids are otherwise visible for exactly that tick and then gone. A
durable **receipts** log records each created task's id keyed by the same
`dedup_key` the command emitted, readable on a **later** invocation -- so a
domain producer (one with its own backing state: a carved reservation, a
tracked work item) can learn which dispatch task its own emitted description
became, and close its own transaction (link the id, stop re-offering the
same work) without inventing a per-domain polling reconciliation.

```bash
agent-dispatch emitter receipts <emitter-id> [--since <cursor>]
```

Returns `{"receipts": [...], "cursor": N}` -- each receipt is
`{"seq", "ts", "tick_id", "dedup_key", "task_id", "status"}`. Pass the
returned `cursor` back as `--since` on the next call to read only new
receipts; `since` defaults to 0 (everything recorded so far). The log is
bounded (oldest records trimmed once it exceeds a cap) and `seq` is stable
across a trim -- it is never reused or shifted, so a cursor from before a
trim still reads correctly after one.

The declared command's own subprocess also receives the receipts path
directly via the `AGENT_DISPATCH_EMITTER_RECEIPTS_PATH` environment
variable, so it can read its own prior tick's receipts with no CLI round
trip. Both the `tick`/`serve` path and the on-demand `side-load` path write
to the identical sink, keyed by the emitter's declared `id` (not by its spec
file path -- a side-loaded emitter's spec lives only in a coordinator
registration, with no local file to sit beside).

### Driving a recipe loop (`agent-dispatch recipes drive`)

A recipe declares the *shape* of a loop; the **driver** is the small state machine
that turns it into a rhythm. `drive` maps a recipe + a `--signal` (what just
happened) to the next action:

- **work** -- do a pass (`start`, or a `suspend_on` event like `change-updated`
  means the world moved and there's something to react to). The agent performs it.
- **suspend** -- nothing to do until the world moves (`work-done` / `idle`): hand
  the wait to *hibernate-the-wait* until a `suspend_on` event fires.
- **resolve** -- a terminal signal (`merged`/`landed`/`goal-met` -> landed;
  `abandoned`/`closed` -> abandoned): *drive the worktree to resolution* and finish.

```bash
agent-dispatch recipes drive reviewer --signal start        # -> work
agent-dispatch recipes drive reviewer --signal work-done    # -> suspend (wait on suspend_on)
agent-dispatch recipes drive reviewer --signal merged       # -> resolve (landed)

# --execute performs the non-work legs on the substrate:
agent-dispatch recipes drive reviewer --signal work-done --execute \
  --resume <machine/worktree> -- agent-worktrees pr-watch 42   # spawn the detached waiter
agent-dispatch recipes drive reviewer --signal abandoned --execute --base main   # run the unwind
```

The decision is pure; `--execute` runs the **suspend** leg (spawn the detached
hibernation waiter -- needs `--resume` + a `--` wait command) and the **resolve**
leg (the drive-to-resolution unwind). **work** stays the agent's to perform. This
is the executable seam that composes recipes + `run` + `resolve` into a loop. See
[`visions/plugins/agent-dispatch`](../../visions/plugins/agent-dispatch/README.md)
(§Concepts/*The recipe*, §Behaviors/*a-loop-runs-with-or-without-a-service*).

## Drive the worktree to resolution (`agent-dispatch resolve`)

Finishing a loop -- whether the work **landed** or the worker is **abandoning** it
-- must leave the worktree in a *clean, resolved final state*, never an orphan
branch half-done. `resolve` packages that mandate as an inspectable, executable
plan a worker runs on **its own** worktree:

```bash
# preview the plan (default -- runs nothing):
agent-dispatch resolve --outcome landed
agent-dispatch resolve --outcome abandoned --base main --source owner/name#42

# perform it (the abandon path's unwind is destructive):
agent-dispatch resolve --outcome abandoned --base main --execute
```

- **landed** -> a single *verify-clean* check (the merge already resolved it).
- **abandoned** -> *unwind to base* (`git reset --hard` to the tracked upstream, or
  `origin/<base>`), *drop untracked* cruft, then a *reconcile-source* instruction
  (notify the producing effort/issue/PR so nothing downstream believes the work
  landed). The reconcile step is **advisory**: agent-dispatch coordinates it, it
  doesn't post on your behalf.

Planning is pure; execution only runs with `--execute`, and a failed destructive
unwind stops rather than pressing on. `agent-dispatch abandon --resolve` surfaces
this same plan alongside the abandon so the required unwind is an explicit
expectation, not a silent one. See
[`visions/plugins/agent-dispatch`](../../visions/plugins/agent-dispatch/README.md)
(§Behaviors/*drive-the-worktree-to-resolution*).

## Hibernate the wait (`agent-dispatch run`)

A worker that can only wait on a slow external condition (a review, a build, a PR
becoming mergeable) shouldn't sit on a live session and its token budget. It hands
the wait to the layer: `run` executes the blocking command and, when it resolves,
resumes the worktree-affinitied worker via an agent-bridge nudge. A wait command
exiting `124` (timed out, nothing changed) re-arms in place rather than waking the
worker -- but only up to a bounded number of times (`MAX_TIMEOUT_REATTEMPTS`,
default 3); past that, `run` gives up and resumes anyway with a `gave_up` report
and an explicit "never resolved" message, rather than hibernating indefinitely.

```bash
# foreground: run the wait, then nudge the worker to resume:
agent-dispatch run --resume <machine/worktree> --task <id> -- agent-worktrees pr-watch 42

# detached: the wait runs in a process that outlives this one, so the worker can
# be torn down (costing nothing) while it waits -- true hibernation:
agent-dispatch run --detach --resume <machine/worktree> --task <id> -- agent-worktrees pr-watch 42
```

For a terminal PR wait, explicit `--pr-watch-repo <owner/repo>
--pr-watch-number <number>` opts into negotiated, optional delegation to
`agent-pull-requests`' acknowledged shared watch owner. Keep the real command
after `--`: it remains the process fallback when either owner's capability or
the caller's reproducible credential context is unavailable. No optional plugin
is installed or auto-started just to enable this optimization. See
[`Delegated PR waits`](docs/delegated-pr-waits.md) for transition syntax, safe
fallback decisions, generation-fenced at-least-once completion, and recovery.

An explicitly configured embedding can instead compose the optional
[`service replay consumer`](docs/delegated-service-replay.md). Its finite cycles
retain original request/deadline intent in the same waiter rows and settle
generation-fenced effects before ACK. A trusted coordinator embedding can
schedule one shared cycle through its existing waiter-maintenance cadence and
drain gate, with bounded backoff and owned shutdown. This does not change CLI defaults or
install/activate a fleet service.

Everything after `--` is the blocking wait command (its own flags are never parsed
as `run` options). With `--detach` the wait is re-exec'd as a fully detached,
cheap OS-level waiter (no agent, no tokens); the expensive worker session is spun
down and re-woken with its context intact when the wait returns. The resume is a
best-effort bridge nudge -- a genuinely-gone worker is handled by liveness
recovery, not the nudge.

Always pass `--task` with `--detach`: the coordinator transactionally prepares a
new detached-waiter generation (suspending the task in the same durable step),
the child process must then **arm** that generation with its PID/host/start-token
identity fence before it owns the wait, and any pre-arm failure aborts or
recovers that prepared generation instead of leaving an unrecoverable suspended
task behind. A `task`-kind agent-worktrees claim is journaled on the current
worktree as part of the detach flow, blocking finalize/managed-GC from
reclaiming it out from under the still-open task; durable wake delivery retires
that claim only while the same waiter generation still owns completion. These
guardrails are best-effort and non-fatal -- they backstop hibernation rather
than blocking the detach itself. See
[`visions/plugins/agent-dispatch`](../../visions/plugins/agent-dispatch/README.md)
(§Features/*hibernate-the-wait*).

### Diagnosing a stuck hibernation (`agent-dispatch doctor`)

A hibernating task's session is *supposed* to be gone -- that's the whole
point -- so ordinary liveness classification can't tell "still legitimately
waiting" from "the detached waiter died, or its worktree was reclaimed out
from under it, and this will never self-resume". `doctor` checks the one
signal strong enough to know for certain: whether the task's worktree is
still a live, resumable checkout.

```bash
# report-only: never mutates anything
agent-dispatch doctor --repo <lane>

# diagnose exactly one task (any status), instead of sweeping --repo/--label
agent-dispatch doctor --task <task-id>

# also walk that task's full spawn-reservation history and probe every
# attempt's actual embody-session liveness by session id (opt-in: one
# extra bridge probe per recorded attempt) -- catches an earlier attempt
# that's still alive but shadowed by a later dead/unknown one
agent-dispatch doctor --task <task-id> --check-live-sessions

# unbind + re-queue every task whose worktree is confirmed gone
# (fails its stale reservation, then releases/yields the task back to queued)
agent-dispatch doctor --repo <lane> --repair
```

Each examined `claimed`/`started`/`suspended` task gets one of these
verdicts: `orphaned_worktree_gone` (its worktree is
`finalized`/`orphaned`/untracked -- the only verdict `--repair` acts on),
`stale_lease` (a `started` task's lease long expired with no reported
activity, but the worktree itself couldn't be confirmed gone -- advisory
only, never auto-repaired), `unknown` (no reservation/worktree on record to
check), or `healthy`. `--repair` never re-creates a worker and never guesses
from an indeterminate agent-worktrees lookup -- see [ThomasMichon/copilot-extensions#2577](https://github.com/ThomasMichon/copilot-extensions/issues/2577)
for the full design rationale. Distinct from `agent-dispatch reviewer-loop
doctor` (a single declared reviewer-loop's health across its emitter/
evaluator/supervised-lane units, never mutating) -- this `doctor` is
task-scoped and repo-wide, with an explicit opt-in mutation.

`--check-live-sessions` adds two more possible verdicts, reported instead of
(never alongside) the ones above: `earlier_attempt_live` -- an earlier
spawn attempt's embody session is confirmed live but shadowed by a later
dead/unknown one (the task's own `owner`/latest reservation always reflects
only the *latest* attempt, which can hide this); the diagnosis names the
live `live_attempt`, `live_session_id`, and (for a fleet body) `live_host` so
an operator can `agent-bridge resume` it -- and
`reservation_history_truncated` -- the task's reservation history page came
back at the request limit, so the check was skipped rather than risk
analyzing an incomplete page. Neither verdict is ever auto-repaired -- see
[ThomasMichon/copilot-extensions#2884](https://github.com/ThomasMichon/copilot-extensions/issues/2884).

Every run also adds an advisory `deploy_lag` block comparing four versions:
the running coordinator (`/health`), this host's selected runtime (the
`current-version` marker), this host's installed plugin payload
(`plugin.json` under `AGENT_DISPATCH_PAYLOAD_ROOT`, else
`COPILOT_PLUGIN_ROOT`) and, when a release-channel reader is available, the
channel's latest version. `restart_pending: behind` means the coordinator is
older than the runtime (checked only when `/health` identifies a process on
this host that this installation's routing table records; a shared, failover
or other-installation coordinator reports `unknown`);
`install_pending: behind` means a payload update awaits runtime installation;
`update_pending: behind` means a newer channel release exists. Versions are
ordered with PEP 440 rules; an unreadable version, or two builds of one
release with different source identities, is `unknown`, never `current`.
Doctor takes no restart or update action itself.

### Recovering a shadowed live session (`agent-dispatch reattach`)

`doctor --check-live-sessions` can *find* an `earlier_attempt_live` session
-- a still-alive, fully resumable embody session that a task's tracked
reservation no longer points at -- but finding it isn't recovering it.
`reattach` is that missing act-on-it step: it re-mints the source task's
work under a fresh task id, claimed by the live session, so it can pick the
work straight back up.

```bash
# task-id must be TERMINAL (abandoned/completed) and carry a
# dedup_key -- see below for why. session-id must be confirmed live right now.
agent-dispatch reattach <task-id> <session-id>

# the session lives on a fleet pool host, not locally
agent-dispatch reattach <task-id> <session-id> --host <pool-host>

# claim/start/bind only -- skip delivering the agent-bridge resume prompt
# (deliver it by hand instead, e.g. after inspecting the new task first)
agent-dispatch reattach <task-id> <session-id> --no-resume
```

A task's `dedup_key` releases from logical create-dedup selection when it leaves
proposed, queued, claimed, started, suspended, or verification-required submitted.
`reattach` requires a dedup-releasing **concluded** source task,
typically one just `abandon`ed for this purpose. A verification-pending
submission is refused before liveness probes, reservation retirement, or
task creation; explicit confirmation or abandonment must settle it first.
Legacy unverified submissions retain their existing reattach behavior.
It refuses (non-zero exit,
no mutation) unless `session-id` is
itself confirmed live, the source task is terminal, it carries a
`dedup_key`, and it is **not** producer-managed (a `producer_fence` can't be
safely replayed -- recover it through its owning producer instead). If the
source task carries an `exclusive_key`, its own (never auto-released)
reservation is retired first, since `reserve_spawn` fences that key across
every task sharing it. On success it re-mints a fresh task under that
`dedup_key`, pinned to an unclaimable synthetic `target_worktree` (the
recovery handle itself -- no ordinary worker advertises it, closing the race
window between creating the row and this command's own claim), carrying
forward the source task's full metadata (payload, capability requires/
excludes/affinity, `exclusive_key`, source/origin/evaluator refs) plus its
progress log and any answered steer folded into the new task's own prompt
(neither transfers automatically -- they're keyed to the *old* task id);
reserves and records a real spawn reservation (so the new task is genuinely
liveness-tracked, not just owned by a bare string) whose `session_handle` is
the `local-body:<session>` / `fleet-body:<host>:<session>` recovery-handle
identity (a `--host` alias is normalized before it's baked into that handle
or used to deliver the resume prompt); claims, starts, and binds the exact
session id for liveness tracking; and delivers a resume prompt via
agent-bridge so the live session picks the new task straight back up --
explicitly told to pass that recovery-handle worker id on every owner-gated
command going forward, since it won't resolve from the resumed session's own
CWD identity.

Local and fleet resume prompts use the same published startup-bound Bridge
continuation form, with hosting enforcement and the prompt on stdin. Fleet
delivery keeps one SSH command and its existing wall timeout. It uses the
pre-existing startup timeout options supported by prior Bridge CLIs, not the
new `--legacy-selector` flag or an effectful fallback after ordinary send fails.
The same continuation producer supplies startup sends after worktree resume
and reclaim; their caller cursor identities remain unchanged. Synchronous
ordinary/acquisition observations retain the prior wait contract through
child-scoped `AGENT_BRIDGE_LEGACY_OBSERVATION=1`. Their existing arguments,
output, cursor and wall timeout are unchanged, including on an older CLI that
ignores this configuration. No worker project is inferred from the controller.

**Known limitation:** `abandon --override-live` (see below) leaves the
source task's own reservation active; supervisor reconciliation may treat a
terminal task's still-active reservation as cleanup and end its body before
an operator reattaches. `reattach` orders its liveness check as late as
reasonably possible (right before the mutating create/reserve/claim
sequence) to minimize -- no server-side atomic fence eliminates it entirely
-- that window; reattach promptly after an override-live abandon.

### Guarding against discarding a live session (`abandon --override-live`)

`abandon` now refuses (non-zero exit) when the task's *current* reservation
session is confirmed live -- abandoning it would discard the only tracking
link to a still-good session, with no path back (`abandoned` is terminal).
Pass `--override-live` to abandon it anyway once you've confirmed that's
really what you want (e.g. you've already captured the session id
separately and plan to `reattach` once the abandon completes). An unknown or
confirmed-gone session never blocks -- only a *confirmed*-live one does.

```bash
agent-dispatch abandon <task-id> --permit --override-live
```

## Steer a blocked worker (`agent-dispatch card` / `steer`)

*Hibernate-the-wait* handles a wait on a **machine** condition; **steering**
handles a wait on a **human** decision. When a goal-loop worker needs operator
input it can't make itself (screen a draft before it posts, choose between
options, confirm a risky step), it **posts a card** describing what it needs and
suspends; the operator answers later through any surface, and the coordinator
**wakes the worker** with the answer.

```bash
# The worker posts a card describing what it needs and suspends. A --request-input
# form marks the task "awaiting-steer" (blocked on the operator):
agent-dispatch card set <id> \
  --title "Confirm rollout plan" --status "Ready for operator direction" \
  --link "<url to the rich artifact>" --body @card.md \
  --request-input "decision:choice[Proceed,Revise],notes:textarea?decision=Revise"

# Anyone can see what's blocked on them and read a card + its steer inbox:
agent-dispatch list --status started        # awaiting_steer=true rows are "needs you"
agent-dispatch card show <id>

# Answer the exact card/owner snapshot returned by card show:
agent-dispatch steer submit <id> --field decision=Proceed \
  --expected-revision <steering_revision> --idempotency-key <request-id>

# Inspect this request's acceptance, consumption and original wake independently:
agent-dispatch steer receipt <id> <request-id>

# Freeze the full original request before attempting delivery. Retain this JSON:
agent-dispatch steer prepare <id> --field decision=Proceed \
  --expected-status <status> --expected-revision <steering_revision> \
  --scope-json '<draft_scope JSON>' --request-id <request-id>
# Later, even from another process/CWD or after the board row has vanished:
agent-dispatch steer submit <id> --prepared-json '<prepared request JSON>'
agent-dispatch steer receipt <id> --prepared-json '<prepared request JSON>'

# Save or clear only the card and shared draft that were actually viewed:
agent-dispatch card draft save <id> --field notes="Unsent notes" \
  --expected-revision <steering_revision> \
  --expected-draft-revision <card_draft_revision> --expected-queue-id <draft_scope.queue>
agent-dispatch card draft clear <id> --expected-revision <steering_revision> \
  --expected-draft-revision <card_draft_revision> --expected-queue-id <draft_scope.queue>

# The resumed worker drains all answers and continues toward its goal:
agent-dispatch steer take <id> --all        # -> {"steers": [{"fields": {...}, "sender": ...}]}
```

- **`card`** is a latest-only object on the task (`title`/`status`/`link`/`body`/
  `request_input`); the rich artifact lives elsewhere (a doc/PR the `link` points
  at) -- the card is only the glanceable brief + the form. `--request-input` is a
  compact field spec (`name[:text|textarea|choice[a,b,...]]`, comma-separated).
  Append `?choice_field=value` to gate a follow-up field on a single-select
  answer (for example, `reason:textarea?feedback=Reject`). Choice fields select
  their first option by default, so a producer can put its recommendation first
  while still offering the alternatives. Conditions are one level deep: their
  source must be an unconditional choice, and the expected value must be one of
  that choice's declared options. The owner stamps an opaque card `revision`
  on every post, including byte-identical replacements at the same timestamp.
  Task reads and `card show` expose a separate opaque `steering_revision`
  covering the card and owner/session/incarnation/status/awaiting-input basis;
  routine heartbeat and saved-draft updates do not invalidate it.
- **Atomic card acceptance.** Pass that exact `steering_revision` as
  `--expected-revision`. Both native Tasks and Maintenance form actions forward
  the owner-reported value. The coordinator compares it inside the same SQLite
  transaction that inserts the answer, clears the draft, changes task state and
  queues the wake. A changed card or owner is a conflict before any of those
  effects. A fresh read followed by an unguarded write is not equivalent.
  SDK callers use `DispatchClient.steer(expected_revision=...)`; the SDK requires
  `/health` capability `steering_acceptance: 1` and writes only to the guarded
  endpoint. An old owner, or downgrade after the probe, fails explicitly without
  falling back to a legacy write. Direct/manual unguarded steering retains its
  existing advanced-guidance semantics.
- **Guarded shared drafts.** Task reads and `card show` expose
  `card_draft_revision`: an opaque revision, or the explicit `absent` token
  when no draft exists. Save and Clear accept both `--expected-revision` and
  `--expected-draft-revision`, or neither for legacy unguarded compatibility.
  A guarded operation compares both inside the existing draft transaction,
  before any mutation. A replaced card/owner or another client's Save/Reset
  conflicts without changing drafts, task state, answers or wakes.
  Every save has a fresh draft nonce, even for identical values/timestamps.
  Guarded drafts additionally retain their original `steering_revision`;
  legacy drafts remain readable but do not acquire invented card provenance.
  SDK callers pass `expected_revision` and `expected_draft_revision` to
  `save_card_draft`/`clear_card_draft`. Guarded calls require health capability
  `card_draft_cas: 1` and use dedicated guarded routes; an old or downgraded
  owner never receives a fallback unguarded write. An ambiguous response
  requires a fresh read, not automatic Save/Clear replay or an assumption
  that persistence failed.
  Task reads, board rows and `card show` also expose `draft_scope`: the existing
  durable queue identity, a hash of the installation root and the owning host.
  `--expected-queue-id` (SDK `expected_queue_id`) adds a queue check before the
  existing CAS. It requires `card_draft_scope: 1` and dedicated scoped routes,
  so an older owner cannot silently ignore it. No identity store is added.
  Native Tasks and Maintenance declare these scoped Save/Reset commands through
  Manager's generic form contract. Shared drafts restore only for their original
  card version; local recovery additionally binds provider, installation/queue,
  machine, task, action/schema, card and observed draft revision. Reset clears
  fields/local recovery only after acknowledgement; a conflict retains both.
  Local shared-operation copies use immutable per-write records. A delayed
  acknowledgement retires only its own copies; cleanup failures stay visible.
  Unconfirmed copies never automatically override the owner draft: Restore
  local explicitly copies the latest matching response without submitting.
  Neither Save nor Reset submits answers or wakes a worker. Exact-original-request
  restart/vanished-row recovery remains separate from draft persistence.
- **`steer submit`** appends the operator's answer to the task's append-only steer
  inbox and clears `awaiting_steer`; it is **not** worker-owned (the operator, or a
  surface acting for them, answers). After persistence, the coordinator asks
  agent-bridge to resume the owner immediately (and queues the prompt if that
  owner is busy), regardless of which surface submitted the answer. Bridge
  failure never loses the durable steer. `steer take --all` is the owner-gated
  wake-side read that atomically drains every pending answer for the resumed
  worker; plain `steer take` remains the one-at-a-time inspection form.
- **Original-request recovery.** `steer prepare` is read-only: it freezes the
  full wire fields, resolved sender, canonical wake message, wake consent,
  status/card basis, request ID and owner-reported `draft_scope` as versioned
  JSON data. Preserve that exact result before delivery. Preparation does not
  save a draft, submit an answer or wake a worker, and is not a reservation:
  a subsequent card/owner change still refuses a first submission. SDK callers
  use `prepare_steer`, `steer_prepared` and `prepared_steer_receipt`.
  Prepared submit/receipt require `steering_request_context: 1` and dedicated
  scoped endpoints. Queue, installation and machine must all match; older
  owners never receive a fallback unscoped call. A receipt must match the
  original request fingerprint and revision, not just its request ID.
  Prepared replay does not resolve today's sender/default message and rejects
  request overrides. The fingerprint detects inconsistent data, not provenance
  or authorization; clients must still resolve their current trusted provider.
  Failed/missing/unverifiable reads leave acceptance uncertain. Retain the
  original data; do not regenerate an ID, assume failure, or retarget a new card.
  This API adds no task or receipt store. Both native Manager task categories
  declare Prepare, prepared Submit and exact receipt commands. Manager retains
  the original request before submission and exposes **Retained responses**
  without a current board row; `Ctrl+Shift+R` also reaches it after the provider
  pane disappears. Receipt checks are read-only and identical retries ask for
  confirmation. Local observations are not acceptance authority; current
  contribution attribution and the original owner scope are checked again.
- **Safe to retry on an ambiguous timeout.** `submit_steer`'s own write is a
  single fast local transaction, but the full HTTP round trip can still
  exceed a client's request timeout under load even though the write already
  landed and committed (a live-reproduced failure: an operator's answer was
  already recorded while Picker still reported delivery failure). `steer`
  carries a caller-supplied-or-generated `idempotency_key`; the coordinator
  binds that key to the complete canonical answer, sender, expected status/
  revision and wake intent/message. An exact retry is recognized before the
  stale-card check, even after consumption, a new card or an ownership change;
  a different payload or unverifiable pre-upgrade key conflicts instead of
  returning a false acknowledgement. Existing rows migrate without fabricated
  acceptance receipts. Native guarded submissions derive a stable key when
  none is supplied; explicit keys support cross-client recovery.
  The response's task is the current snapshot, while `steer_receipt.acceptance`
  is the immutable original acceptance. The CLI exposes it as `receipt`.
  `consumed_at` independently reports the worker's actual take, and `wake`/
  `wake_status` observe only that request's original wake operation, never a
  later task wake. Pending/delivered/stale delivery is not consumption;
  `resume_requested` for a cold body is not a delivered wake.
  `DispatchClient.steer()` retries only a genuine `httpx.TimeoutException`
  (never any other failure) up to `AGENT_DISPATCH_HTTP_IDEMPOTENT_RETRIES`
  times (default 2), reusing the same key across attempts.
- **General, not domain-specific.** The coordinator stores card/steer objects
  opaquely, so any dispatched agent that must block on operator input uses this --
  the same transport a picker "form" surface or an `ask_user` skill writes through.
- **Never a verdict.** Steering carries operator *guidance*; there is no task
  state/verb/`result_ref` that sets an outcome from it. A card is posted on a
  **held** task and leaves it held (never a terminal transition).

## Development

```bash
cd plugins/agent-dispatch
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
ruff check .
```

## Coordinator + CLI

Run the per-host coordinator (loopback by default), then drive it with the CLI:

```bash
agent-dispatch serve                     # binds loopback on an OS-assigned port
                                         # (AGENT_DISPATCH_PORT pins if needed)

# from any agent/producer (AGENT_DISPATCH_URL points at the coordinator):
agent-dispatch create "Add narration track" --require logger --dedup-key seg42
agent-dispatch worktree-status           # this worktree's inbox: tasks assigned to + owned by it
agent-dispatch inbox                      # machine-scoped, cross-lane pickable tasks (default: proposed)
agent-dispatch inbox --board              # lifecycle groups + independent ACTIVE/STALLED execution badge
agent-dispatch claim                     # lease my assigned/eligible task (identity auto-resolved)
agent-dispatch claim  <task-id>          # claim THAT specific task (positional = task id, like the verbs below)
agent-dispatch claim  <task-id> --worker <owner>   # ...as an explicit owner (rarely needed; default: CWD identity)
agent-dispatch claim  <task-id> --all-repos        # explicit administrative cross-lane claim
agent-dispatch start  <id>  <owner>
agent-dispatch suspend <id> <owner> --reason "waiting for an external result"
agent-dispatch resume <id> <owner>                 # same owner; durable async wake
agent-dispatch release <id> <owner> --reason "use a replacement"
agent-dispatch complete <id> <owner> --result-ref artifact/123
agent-dispatch complete <id> <owner> --result-file result.json
agent-dispatch result <id> [--raw]
agent-dispatch list --status queued
agent-dispatch list --all-repos --status queued         # explicit cross-lane duplicate sweep
agent-dispatch recover                                 # requeue tasks whose owner is gone
agent-dispatch watch                                   # stream task events (SSE) as JSON lines
```

Completion accepts an optional JSON object/array result through
`--result-json` or the cross-platform-friendly `--result-file` (`-` reads
stdin; one leading UTF-8 BOM is accepted on every input path). The client
prechecks the canonical JSON size rather than the source file's formatting, the
coordinator validates strict structured JSON, caps its canonical UTF-8 encoding
at 64 KiB, and commits the result, `result_ref`, terminal status, and stable
completing identity in one SQLite transaction. Invalid input returns HTTP 400,
oversized input returns HTTP 413, and both leave the task non-terminal. JSON
null and scalars are rejected. MCP clients should send a decoded object or array;
the MCP SDK may normalize a JSON-encoded object string before tool invocation.

`show` and exact `lookup` keep the decoded `result`. Bulk `list`/`find`/`sweep`/`inbox` rows omit
the potentially large value and expose `has_result`; retrieve it with
`result <id>`, `GET /tasks/<id>/result`, or MCP `dispatch_result`. SSE events
also expose only `has_result`, never the result body. Initial completion emits
`task.submitted`; a later retry that fills a previously missing result emits
`task.result_recorded`. Repeating the identical recorded result is a no-op and
emits neither event again.

When a structured result is sent, a new client verifies the coordinator returned
the recorded value. A coordinator too old to store it raises an explicit
upgrade-required error instead of reporting silent success. After upgrading, the
same completing owner may retry only to fill a missing result (or repeat the
identical value); a different or conflicting result is never overwritten.
Omitting the result preserves the existing completion behavior.

For MCP `dispatch_complete`, omit the `result` argument when there is no
structured result. Explicit JSON null is rejected consistently with the CLI and
REST surfaces.

Results use a bounded database field rather than the payload blob store because
the filesystem cannot participate in the SQLite completion transaction. The
result remains opaque: agent-dispatch stores and returns JSON values without
interpreting domain-specific fields.

`inbox` complements the two lane-scoped reads: `worktree-status` is *this
worktree's* assigned/owned tasks, and `list` is scoped to the calling repo's
lane by default. `list --all-repos` explicitly reads every lane without CWD
repository discovery; it is mutually exclusive with `--repo` and retains the
normal filters, category and limit. All-repository worker startup seeds use
this form for their contract-net duplicate sweep. Peer browse forwards the
explicit scope, so a peer running an older CLI rejects the new flag visibly;
it never falls back to a narrower listing. No coordinator API change or new
authorization grant is involved.

`inbox` spans **every** lane and returns the tasks *this machine* can
pick up — a matching `target_machine` plus machine-agnostic ones — defaulting to
the `proposed` state. Each entry carries `target_worktree`, `affinity`, `labels`
and `repo_name`, so a consumer (e.g. the worktree picker's task pivot) can group
by worktree and badge handoffs. The machine is resolved from the CWD via
`agent-worktrees`; pass `--machine <name>` to override.

### Worker identity

An agent's identity is the **`machine`/`worktree_id`** pair — the only durable
agent id a multi-machine system has. `claim` and `worktree-status` **resolve it from the
current directory** by delegating to `agent-worktrees` (the same CWD resolution
git uses), so an agent in its worktree just runs `agent-dispatch worktree-status`
/ `agent-dispatch claim` with no arguments. Claiming stamps that pair as the
task's `owner`, and **claim honors targeting**: an agent only leases tasks that
are untargeted or targeted at its own machine/worktree. Pass `--machine` /
`--worktree` to override the resolution (or where `agent-worktrees` is absent).
The resolved repo lane is mandatory at every normal CLI, REST, and MCP claim
surface. A caller outside a repo must pass `--repo`; only an intentional
cross-lane supervisor or administrator passes explicit `--all-repos`.

The coordinator publishes `task.created` / `.proposed` / `.approved` / `.claimed`
/ `.started` / `.suspended` / `.resumed` / `.released` / `.yielded` /
`.completed` / `.abandoned` / `.detached` events on
`GET /events` (Server-Sent Events) — the hook a subscriber (e.g. agent-bridge)
reacts to.

### Spawning a worker (agent-bridge)

`create --spawn` asks **agent-bridge** to spawn a worker agent that claims and
executes the task:

```bash
agent-dispatch create "Summarize PR 42" --require review --spawn            # managed (waits)
agent-dispatch create "Summarize PR 42" --spawn --spawn-agent task-worker --async  # fire-and-forget
agent-dispatch create "Review a change" --spawn --spawn-agent example-harness --spawn-charter reviewer --async
```

The worker is instructed to claim the specific task by id
(`agent-dispatch claim <task> --worker <id>`). If the `agent-bridge` CLI isn't on
PATH, `--spawn` **degrades gracefully** — the task is simply left queued for any
worker to claim, so agent-dispatch stays usable without a bridge.

`--spawn` is guarded against **double-spawn** by an atomic **spawn reservation**
taken from the coordinator before anything is launched: a dedup collision
(`--spawn` on an existing `dedup_key`) or a racing second `--spawn` spawns the
worker **exactly once**; the rest skip. See
[`docs/spawn-supervisor.md`](docs/spawn-supervisor.md) for the reservation model.

Local headless startup uses ordinary Bridge **create without a prompt → durable
created-agent storage → send the assigned task → store returned session info**.
The created-agent facts are visible in the task's `spawn_reservation.agent_info`;
readiness is not execution. A storage failure sends nothing. Interrupted send
retries retain the same handle: reuse an idle agent, or strictly resume a
stopped one, never create a replacement. Dispatch reads and validates the
full `SessionInfo` with `status <session-id> --full` after a strict resume;
the compact resume acknowledgement is not identity or readiness evidence.
Receipt-proven terminal retirement remains binding even if interruption occurred
before the session handle was stored. A different proven, unretired current head
can be resumed, but an explicitly released conversation with unknown identity
cannot authorize a replacement. Ordinary exclusive-lane inheritance retains the
original allocation reservation across distinct task/creation keys, so handleless
predecessor receipts remain in scope without importing unrelated lane history.
Legacy handleless inheritance with an unproven origin refuses before resume.
If a lost create response left the original reservation without a workspace,
a successful replay's stored agent facts can prove that workspace within the
same allocation and creation key; the original origin and retirement history
remain intact.
Both paths recheck the authenticated
reservation/task admission fence immediately before delivery. That coordinator
transaction is a pre-send admission point, not a cross-service transaction:
later holds still gate claim/start. The ordinary send itself requires Bridge
HTTP protocol 33 and the retained native UUID, refusing a dead or replaced
conversation without auto-resume/recreation. Retained or ambiguous reservations
consume supervisor capacity even when startup fails. Bridge-created worktrees remain Bridge-owned rather than being stamped
as Dispatch-created allocations with Dispatch cleanup authority.
The reservation's `ordinary-bridge` driver stays stable across this lifecycle;
created provenance lives in `agent_info`. One-shot `create --spawn` exits
nonzero when startup/publication fails, while preserving the task and any
ambiguous created identity. Inspect that reservation instead of assuming the
task was never created or allocating a replacement after an error.
The first ordinary message includes the assigned task's prompt before the
generic worker lifecycle seed, so task-specific identity/rubric bootstrap
instructions arrive before claim/start. Local headless workers claim through
their managed worktree's CWD identity, just like CLI-backed workers; they do
not substitute a synthetic owner for a concrete worktree.
Acquisition-marked tasks and retained allocations without ordinary metadata
require an explicit authorized migration and are refused, not silently
downgraded. CLI and fleet backends retain their existing transport; no mode is
silently switched. The headless `--no-pair` allocation override is refused
because ordinary Bridge create does not expose it.

Routing-assignment provenance is retired. Until its sunset date, the
coordinator answers the earlier routing-assignment routes as deprecated no-ops
for older clients. See
[Retired routing-assignment provenance](docs/spawn-supervisor.md#retired-routing-assignment-provenance-deprecated).

### Supervising a lane (`agent-dispatch supervise`)

The supervisor turns **queued** tasks into host embody autopilots — **exactly
once each** — over the same reservation primitive. It's generic (no
producer-specific logic) and safety-first: a task is spawned only when a *fresh*
reservation is acquired, so a slow-but-alive embody with an active reservation is
never double-spawned.

```bash
agent-dispatch supervise --once                       # one cycle (this repo's lane)
agent-dispatch supervise --label autopilot            # loop; only spawn opted-in tasks
agent-dispatch supervise --all-repos --max-active-processes 3
agent-dispatch supervise --label sweep --headless-label sweep   # embody 'sweep' headless-ACP
agent-dispatch supervise --label maintenance --script-label maintenance
agent-dispatch supervise --pool host-a,host-b --origin origin --headless --label sweep
agent-dispatch supervise --interval 30                          # fixed reconciliation
agent-dispatch supervise --evaluator eval.json --evaluator-ref repository-review-lifecycle
agent-dispatch reservations list --state spawned      # what's in flight
agent-dispatch reservations fail <key>                # release a confirmed-dead spawn
```

`--max-active-processes` (legacy alias `--max-concurrent`) is a **pool-local**
cap on live or launching worker processes, not on durable tasks. Queued tasks
are unlimited. Suspended tasks and tasks blocked on a card can become cold:
their headless bridge process is stopped while the task, owner, progress, card
and spawn handle remain durable. A managed supervisor waits a grace window
(default 300 seconds, `AGENT_DISPATCH_DORMANT_GRACE_SECONDS`) after it first
sees a task suspended before stopping its body, so a quick wake reuses the live
session; a supervisor restart, a new body incarnation, a new task generation,
or any new suspension (the task's durable `suspended_at`, so even a resume and
re-suspend between two sweeps) restarts that window. Unresolved startup or cooling still occupies
capacity. Steering requests the preserved body's resume where supported;
replacement paths consume the saved guidance. The coordinator-held
[startup/cooling fence](docs/spawn-startup-fencing.md) excludes stale physical
stops from later resumes. Because the cap
is evaluated only over tasks matching this supervisor's repo/label filter,
unrelated pools do not consume one another's process capacity.

Each cycle **reconciles** (settles reservations of terminal tasks), optionally runs
the **evaluator pass**, then **polls** (reserve → embody → record, up to
`--max-concurrent`). It also **heartbeats the lease of every confirmed-alive
worker** so a quiet-but-alive session is not wrongly recovered (disable with
`--no-heartbeat`), **releases and re-queues confirmed-gone bodies** for
re-embodiment, and can **nudge stalled-but-live workers** before recovery. An
`unknown` liveness probe is always left alone. Repeated spawn failures are
treated as a supervisor dead-letter condition (failed reservation history; no
more auto-retry until a human intervenes), not as a second task state change.
The serve loop uses fixed-interval reconciliation. The former two-second
turn-state sampler was retired because remote owners turned each sample into a
new SSH command. Prompt turn-end wakeups will return only through a cursor-based
Agent Bridge event subscription over a shared persistent carrier; until then,
`--no-reactive` and `--reactive-interval` are accepted as compatibility no-ops.

When a Bridge event wake is attached, lane shutdown retains admission and the
original worker/stream objects until native worker retirement and confirmed
stream closure. The wake's `close()` remains bounded; the lane's final cleanup
waits through interruptions or failed close attempts and rethrows the first
error only after settlement. Thread facade state is not retirement proof.
This adds no event replay, cursor change, credential store or production expiry.

The bare `supervise` above runs the loop in the foreground. The
`supervise register|status|list|remove` subcommands instead manage durable
**registrations** — a caller registers a unit (a lane, schedule, emitter, or
evaluator) with the host's singleton supervisor and gets back a handle, and the
call *returns* rather than becoming the loop. `supervise serve` runs the
**singleton daemon** that actually runs those registrations:

```bash
agent-dispatch supervise register --label autopilot   # register this lane; prints the handle
agent-dispatch supervise register --label autopilot --ensure   # + start the daemon if needed
agent-dispatch supervise list                         # what's registered here
agent-dispatch supervise status <id>                  # inspect one registration
agent-dispatch supervise remove <id>                  # drop one (the daemon winds it down)
agent-dispatch supervise serve                        # run the singleton daemon (foreground)
agent-dispatch supervise daemon-status                # is a daemon running here?
```

Exactly **one** daemon per machine-and-environment runs every registration, each
in its own subprocess, reconciling on change (start / restart-on-spec-change /
wind-down-on-remove / crash-revive) and single-instance-guarded by a crash-safe OS
lock (a second daemon stands down; a crashed one's lock is auto-released so a
restart reclaims it). The daemon directly runs the standing **supervised-lane**,
**schedule**, and **emitter** kinds; **registered evaluator rows are
coordinator-owned** and run only on the concrete verification triggers described
below, while the bare `supervise --evaluator` surface remains a one-off local
manual pass. Re-registering the same unit is idempotent (the derived handle
identifies it). See
[`docs/spawn-supervisor.md`](docs/spawn-supervisor.md#the-singleton-daemon-built--one-master-per-unit-subprocesses)
for the registration + daemon model.

An attributed active plugin may also contribute a strict
`kind: plugin-companion` declaration. Its command, stop command, health probe,
and optional configuration provider are plugin-relative argv; plugin root,
version, declaration path, and activation scopes remain attached to the desired
registration. This kind cannot be registered through the CLI/coordinator API or
trusted registrar pointers. The singleton daemon resolves the provider on every
reconcile, retains the last confirmed result only while declaration authority is
unchanged, and launches an active companion inside an OS-owned process tree.
Commands cannot escape the attributed plugin root or traverse symlink/reparse
components, and inherited `AGENT_DISPATCH_*` authority is stripped. A process
receipt fences recovery by PID plus process-start identity; confirmed unhealthy
probes restart the unit, while an unavailable or invalid probe is
indeterminate and leaves a live unit alone. On Windows, kill-on-close Jobs
retire companion trees with the daemon. On POSIX, process groups and receipts
allow a restarted daemon to recover a matching live companion without
duplicating it.

A companion may also declare versioned Python runtime inputs. The singleton
daemon prepares those inputs asynchronously under a supervisor-owned root:
plugin projects are copied into immutable snapshots, installed from disposable
working copies with a supervisor-selected toolchain, import-validated, and
atomically published as content-addressed cells. Root-wide process locks,
complete receipts, full-cell integrity checks, Windows base-Python signature
verification, and POSIX base-runtime identity prevent partial or ambiguous
reuse. Preparation does not inject the interpreter into launch state or restart
a healthy companion; selection and cutover are separate lifecycle increments.


**Evaluator pass — local/manual evaluation (`--evaluator <spec>`).** The bare
`supervise --evaluator <spec>` surface still exists for a one-off local
supervisor pass over lifecycle events, but **registered evaluator rows are
coordinator-owned**, not daemon-launched: the coordinator invokes them only on the
settled verification triggers (`task.submitted`, explicit `verify-submitted`
backfill, or an event-note re-trigger on an already-submitted task). That keeps
verification out of a polling loop and scoped to concrete external events.

Tasks embody as **headless ACP** by default, but the lane can mix bodies by
label: keep **self-contained sweep** labels headless, opt interactive labels to
the mux-wrapped **CLI autopilot** with `--cli-label L`, or opt deterministic
maintenance labels to a **plain script subprocess** with `--script-label L`.
Local headless bodies run in the exact reservation worktree pre-created and
attributed before launch, so failed, yielded, and terminal attempts can be
conservatively reclaimed without guessing ownership. Script bodies use no LLM at
all: they are ordinary subprocesses that drive claim/start/progress/complete/
abandon through the same lifecycle protocol. See the design doc's
"Per-label embody body" section.

Script-embodied tasks carry a JSON `payload_inline` that describes what to
launch:

- `{"path":"C:\\absolute\\worker.py","args":["..."],"env":{"K":"V"}}`
  runs the file with agent-dispatch's own runtime Python.
- `{"argv":["some-exe","arg1","arg2"],"cwd":"C:\\absolute\\dir","env":{"K":"V"}}`
  runs the exact argv directly.

`agent_dispatch.script_worker.ScriptTaskRuntime` is the small helper contract
for those bodies: it reads the supervisor-injected task/coordinator context from
environment variables and wraps claim/start/heartbeat/progress/complete/
abandon. Returning without an explicit terminal call is treated as a protocol
violation: an orderly exit auto-abandons in the helper, and a confirmed-gone
process is abandoned by supervisor recovery.

For a remote host pool, `--pool host-a,host-b [--origin <alias>]` dispatches the
body to the first live pool host. The default body is still CLI/mux embody on
that host; add `--headless` to make **every** fleet body a headless agent-bridge
ACP session there (`ssh <host> agent-bridge create <agent> "<fleet seed>"
--no-wait`). Fleet headless mode uses the same Model-C seed and synthetic owner
as CLI fleet mode, records no worktree handle, and ignores `--headless-label`.
See the design doc's "Headless-fleet body" section.

## MCP tools (`agent-dispatch mcp`)

For agents that prefer **tools over a CLI**, `agent-dispatch mcp` runs a local
**stdio MCP server** — the per-agent interaction layer. It resolves the caller's
`machine`/`worktree` identity and repo lane from the working directory (like the CLI) and
proxies each tool call to the coordinator, so `dispatch_claim` /
`dispatch_worktree_status` are auto-scoped to the agent's worktree with no
per-agent credential wiring. Requires the `mcp` extra
(`pip install 'agent-dispatch[mcp]'`).

Point a Copilot sub-agent (or any MCP client) at it:

```json
{
  "mcpServers": {
    "agent-dispatch": {
      "command": "agent-dispatch",
      "args": ["mcp"]
    }
  }
}
```

It exposes the queue plus producer operations as tools: `dispatch_create` / `dispatch_approve` /
`dispatch_producer_scope_status` / `dispatch_producer_scope_handoff` /
`dispatch_find` / `dispatch_sweep` / `dispatch_recipe_list` /
`dispatch_recipe_render` / `dispatch_recipe_kick` /
`dispatch_emitter_side_load` / `dispatch_list` /
`dispatch_show` / `dispatch_events` / `dispatch_wakes` / `dispatch_payload` /
`dispatch_result` / `dispatch_worktree_status` / `dispatch_claim` / `dispatch_start` /
`dispatch_yield` / `dispatch_suspend` / `dispatch_resume` /
`dispatch_release` / `dispatch_complete` / `dispatch_abandon` /
`dispatch_heartbeat` / `dispatch_detach` / `dispatch_recover`. Wake-bearing
operations return after scheduling delivery; inspect the task audit trail for
the eventual result, or use `agent-dispatch wakes <id>`.
`dispatch_create` takes an inline `payload` the coordinator spills to a blob when
large. `dispatch_complete` accepts the same optional decoded object/array `result` as
the CLI/REST completion path.

### Two MCP surfaces

There are **two** ways to reach the tools — pick by where the client runs:

| Surface | Command / endpoint | Identity | Use when |
|---------|--------------------|----------|----------|
| **Local stdio shim** | `agent-dispatch mcp` | resolved from the caller's **CWD** (like the CLI) | the agent has `agent-dispatch` installed locally in its worktree |
| **Coordinator-hosted HTTP** | mounted at **`/mcp`** on the discovered coordinator endpoint | `X-Agent-Machine` / `X-Agent-Worktree` / `X-Agent-Repo` **request headers** (or explicit tool args) | a remote MCP client (e.g. an `agent-mcp` bridge on another host) that can't resolve local identity |

Both expose the same `dispatch_*` tools and publish the same task and producer
fence events;
they only differ in how identity is supplied. The coordinator mounts `/mcp`
automatically when the `mcp` extra is installed (pass `enable_mcp=False` to
`create_app` to suppress it); if a bearer token is configured it also guards the
`/mcp` mount. A remote client points at, e.g.,
`http://<discovered-coordinator-endpoint>/mcp` and sets the identity headers per
agent.

Configuration (all optional): `AGENT_DISPATCH_HOST`, `AGENT_DISPATCH_PORT`
(server bind pin; omitted means OS-assigned port), `AGENT_DISPATCH_DB`,
`AGENT_DISPATCH_TOKEN` (ordinary bearer auth),
`AGENT_DISPATCH_CONTROL_TOKEN` / `AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`
(superset queue credential with managed-producer transition authority;
required-but-unset also gates evaluator registrations, not just scope
transitions -- see Evaluator below),
`AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND` (preferred on-demand capability
fetch) / `AGENT_DISPATCH_PRODUCER_CAPABILITY` (raw fallback; applied only with
the rest of the fence tuple),
`AGENT_DISPATCH_GC_INTERVAL` (liveness garbage-collection cadence
in seconds; `0` disables), `AGENT_DISPATCH_RUN_DIR` /
`AGENT_DISPATCH_ENDPOINT` (local endpoint discovery), `AGENT_DISPATCH_URL`
(client override), `AGENT_DISPATCH_SHARED_URL` /
`AGENT_DISPATCH_SHARED_TOKEN` / `AGENT_DISPATCH_SHARED_CONTROL_TOKEN` (opt-in
shared coordinator), `AGENT_DISPATCH_NO_AUTOSTART` (disable lazy local
coordinator start), `AGENT_DISPATCH_HTTP_CONNECT_RETRIES` (client-side;
connection-refused/reset retries every `DispatchClient` request absorbs on
its default transport before raising -- default `2`; covers the brief window
between a CLI command's own liveness probe and its next request, e.g. a
self-retire-on-supersession coordinator cutover in between), and
`AGENT_DISPATCH_ENFORCE_REGISTERED_REPOS` (opt-in,
default off: refuse task creation against a repo lane with no registered
`repo`-kind registrar pointer alias -- a repo with no pointer has no
coordinator/supervisor of its own watching it, so a task queued against it
can sit unclaimed indefinitely. Register one with `agent-dispatch registrar
add-pointer <name> <repo-root> --kind repo [--alias <canonical-lane> ...]`
before enabling this on a coordinator that serves more than one lane.
**Migration note:** a pointer registered *before* this flag existed has no
alias at all (`aliases` defaults to empty for a legacy record), and
re-registering it with no `--alias` **preserves that empty set** rather than
auto-deriving one -- enabling enforcement without first adding an explicit
`--alias` to every pre-existing pointer will reject their lanes' tasks).

For a pinned fleet writer, opt into `AGENT_DISPATCH_TASK_AUTHORITY=central`;
use `--local` for explicitly local-only work. These separate targets never
switch databases on an outage, and a retained local coordinator is presence-only
(`peer`/`satellite`), not an eligible replacement central writer. Unset retains
legacy routing; `AGENT_DISPATCH_TASK_AUTHORITY=local` selects strict local
authority. See the [central/local authority deployment contract](../../services/dispatch/README.md#pinned-central-authority-with-optional-local-only-work)
for credentials, references, lifecycle and migration limits.

The stdio MCP client uses the same authority and credential selection as the
CLI. Attention action/page hints, ensured supervisor daemons, their registered
lane/producer children and script workers preserve explicit target overrides.
Reactive webhook producers, interactive worker seeds and detached waiters
retain that selection too; waiter re-exec arguments never contain credentials.
Raw-URL webhook invocations retain their configured coordinator token unless a
CLI token overrides it; named targets still use their separate authority credentials.
The Picker's board reads and live relay honor the same environment default and
use the corresponding local or central bearer, without loading the full CLI.
Strict-local script workers ignore an inherited remote `AGENT_DISPATCH_URL`;
unconfigured legacy script routes retain their existing discovery behavior.

### Federation (`agent-dispatch federation run|status`)

Opt-in cross-machine awareness/claim-plane participation (see the
`agent-dispatch-federation` effort): `AGENT_DISPATCH_FEDERATION_ROLE`
(`peer` / `coordinator` / `standby` / `satellite`; unset = federation
disabled), `AGENT_DISPATCH_FEDERATION_INSTANCE` (directory id override;
defaults to the resolved machine id), `AGENT_DISPATCH_FEDERATION_INTERVAL`
(seconds between ticks; default 15), `AGENT_DISPATCH_FEDERATION_BACKEND`
(`gateway` default / `devtunnels`), `AGENT_DISPATCH_FEDERATION_DEVTUNNEL_BIN`
/ `AGENT_DISPATCH_FEDERATION_DEVTUNNEL_LABEL` (Dev Tunnels backend only).

**`role=satellite`** additionally pushes this machine's own live worktree/
embodiment status (never anything reached over SSH), gated by
`AGENT_DISPATCH_SATELLITE_GATE` -- accepted open values: `open`, `1`, `true`,
`yes`, `on` (case-insensitive); anything else, including unset, is **closed**.
The gate defaults **closed**: a configured `role=satellite` node never
registers, heartbeats, or pushes status until an operator explicitly opens
it, and it withdraws on the very next tick if the gate closes mid-session.

While the gate is open, a satellite also **pulls its own affinitied work**
(the `satellite-agent-exposure` effort's Phase 3 claim-loop --
:mod:`agent_dispatch.satellite_work_intake`): it discovers its own `queued`
tasks on the shared coordinator and locally embodies a bounded number of
them via `agent-worktrees embody` (the spawned session performs the actual
atomic claim itself, under its own worktree identity -- no new claim
transport). Tunable via `AGENT_DISPATCH_SATELLITE_MAX_CONCURRENT`
(concurrency cap, default `1`), `AGENT_DISPATCH_SATELLITE_PROJECT` (an
explicit `--project` override; unset derives one per task from its own repo
lane instead -- set this only when every task this satellite pulls belongs
to the same project), `AGENT_DISPATCH_SATELLITE_SPAWN_TIMEOUT` (seconds
bounding one spawn attempt so a hung `embody` launch can never block this
node's own heartbeats indefinitely; default `30`), and
`AGENT_DISPATCH_SATELLITE_DISCOVERY_TIMEOUT` (seconds bounding the whole
queued-task discovery pagination for one tick, independent of any single
request's own HTTP timeout; default `10`).

The running satellite subscribes outbound to the shared coordinator's existing
`/events` SSE stream. Subscription-ready frames trigger authoritative queue
reconciliation at startup and reconnect; relevant task/capacity events wake
that same intake, filtered by machine (and repository for scoped embedders).
An event never assigns ownership. A bounded dirty bit coalesces bursts, with
at most one reconcile per second; a 60-second poll recovers dropped events
even while disconnected. Presence heartbeats run independently of discovery
and spawn. Direct, one-shot federation ticks retain their synchronous read.

Federation hosted by the local coordinator follows its active routing entry.
Passive, draining and demoted generations admit neither directory mutations
nor new intake. The existing drain gate counts an admitted reconciliation
through its synchronous claim/discovery/spawn boundary; `/drain` stays busy
until that unit finishes. Demoted teardown does not deregister the stable
identity a successor may already own. Installer-driven `install.ps1` /
`install.sh` update activation retains the shared zdd flip/drain/retire flow.

The stream emits comment keepalives every 10 quiet seconds. Intake bounds
reads at 20 seconds, the initial ready barrier at 5 seconds, and reconnect
backoff at 1-30 seconds. Old coordinators without ready/keepalive support
degrade to polling while reconnection is retried. Closing the satellite gate
or changing/removing its shared URL or credential retires the subscription
and waits for an in-flight intake before closing its client; replacement is
deferred rather than racing two intakes. Credential-command resolution runs
only on the owning federation tick, never in the per-event reader predicate.
`FederationRunner.stop()` remains bounded and returns `False` while its tick
thread or assignment intake is retiring. Coordinator hosting retains its daemon
admission until a later bounded stop confirms both have settled; retries do not
repeat directory resignation. Cleanup interruptions/errors propagate only after
local settlement, and a partial federation startup settles its retained work
before falling back to serving without federation. Production gains no expiry.
Route ownership is refreshed on owner ticks and actual reconciliation
admission, not per frame; the reader only checks the cached snapshot.
Actual intake rechecks the live route inside the counted drain boundary;
rotation is observed at that presence cadence. `GET /health` on the local serving
coordinator reports `assignment_intake` connection state, sanitized failure
type and reconciliation count (null when no intake exists). This is delivery
health, not queue replication, offline authority or container enrollment.

`agent-dispatch federation status` prints the discovered coordinator + live
peers, plus a `self` section (`role` / `instance` / `gate_state`) reporting
THIS node's own state. A gate-closed satellite never registers at all, so it
would otherwise be invisible even to its own operator running this command
locally; `self.gate_state` (`open`/`closed`, satellite roles only) makes that
distinguishable from "not yet started." Pass `--role`/`--instance` to report
a role/instance other than the environment default
(`AGENT_DISPATCH_FEDERATION_ROLE`/`AGENT_DISPATCH_FEDERATION_INSTANCE`).

Bearer scheme matching is case-insensitive. Prefer environment or token-command
configuration over token flags where process arguments may be observable.

## Troubleshooting

- `agent-dispatch health` checks the selected coordinator without lazy-starting
  one. Other local client verbs lazy-start a detached coordinator unless
  `AGENT_DISPATCH_NO_AUTOSTART` is set, a remote `--url`/`--shared` is used, or
  the caller is in WSL (the Windows host owns the coordinator).
- `agent-dispatch control-readiness` explicitly probes configured control
  authority against the dedicated read-only `GET /control-readiness` guard
  without starting a coordinator, reading `service.env`, mutating queue state,
  or echoing credentials. It reports redacted source (`direct`, `command`,
  `missing`), presence/authorization, server control availability, and a safe
  diagnostic, exiting `0` only when verified authorized.
- `scripts/install.{sh,ps1} status` reports the deployed version/manifest, the
  coordinator service, and every supervisor profile. `agent-dispatch logs`
  discovers the **local** installation's active, archived and known native/
  fallback diagnostic locations as JSON without starting a service. Paths
  come from the existing installation resolver, including installation-cell
  overrides, not an assumed machine-global root. Application diagnostics are
  UTC JSONL under `logs/diagnostics/{coordinator,supervisor}.jsonl`, with
  record-age retention of 30 elapsed days. See
  [Diagnostic logs](docs/diagnostic-logs.md) for attribution, maintenance,
  compatibility and explicitly uncovered writers.
  Native runtime logs include `serve-service.log` and `reconcile.err.log`.
  `running-version.json` and `current-version` are **state, not logs**.
  The stdio of detached launches
  is appended under `logs/`: `coordinator-generation.log` (a cutover's
  replacement coordinator), `supervisor-daemon.log`,
  `supervisor-successor.log` (a self-update respawn) and `self-deploy.log`.
- Version drift is intentionally fail-loud: the session-start hook compares the
  installed payload version with `deploy-manifest.json` / `current-version` and
  reconciles in the background; a running coordinator writes
  `running-version.json` so the launcher can distinguish the live imported
  version from the on-disk slot.
- On Windows, `reconcile-status.json` records each background install's attempt,
  worker PID and birth time, versions, exit code, and completion. Installer output
  is captured in `reconcile.log`. The hook tracks the worker rather than its
  console wrapper, clears inherited staging flags so the installer watchdog
  remains effective, and retires only a verified stale worker tree. Legacy PID-only
  ownership is reported for manual diagnosis, never used to kill an unverified
  process. Stale retirement allows the installer deadline plus a grace period
  before replacing an attempt, including graceful coordinator cutover.
- Wildcard binds (`0.0.0.0`, `::`) require `AGENT_DISPATCH_TOKEN`; otherwise the
  server refuses to start rather than expose the task-control API on the LAN.


### Passive local owner-session reads

Owner-session capture, CLI-task enrichment and liveness GC use the existing
local Bridge `GET /api/v1/live-sessions/resolve?handle=...` metadata contract
(HTTP generation 1), not a per-owner Bridge CLI/interpreter launch. Discovery,
listener checks and authentication reuse Dispatch's local Bridge client. An
explicit installation context validates the Dispatch owner and same-cell Bridge
receipts/governance before selecting that cell's rendezvous and credentials;
legacy config-directory and explicit loopback-URL overrides remain supported.
Packaged validator code is reused in-process; receipts, source identity and
governance are revalidated on every lookup, without an authority-result cache.
Reads never ensure a service, enumerate providers or read conversations.

Only the resolve endpoint's documented 404 means an absent owner. Discovery,
authentication, protocol, transport and malformed-response failures are diagnosed
as unavailable and remain UNKNOWN for GC. The captured session identity still
determines LIVE/GONE; an uncaptured identity is UNKNOWN. Enrichment deduplicates
equal local owner keys within one bounded wave only, with no cross-wave TTL.
One operation deadline covers health and metadata status lines, headers and
bodies; partial or trickling responses cannot renew that deadline. Invalid
authentication headers also remain unavailable/UNKNOWN.
Remote carrier/SSH/satellite routes and the existing liveness/GC age policy are
unchanged.
