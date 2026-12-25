# Durable installation execution core

`agent-update-driver` (`import update_driver`) is a shared, product-independent
SQLite queue. It realizes the reviewed single-installation-execution-owner
contract in ThomasMichon/copilot-extensions#7758. It does not itself select,
acquire, install, or migrate a product.

## Adapter API

```python
from pathlib import Path
from update_driver import (
    RequestSpec, TrustedRunner, enqueue, ensure_worker, runtime_command, wait,
)

# Construct these inside the trusted adapter, never from an arbitrary --command.
runner_argv, runner_env = runtime_command("product.cli", ["update", "--internal-run"])
worker_argv, worker_env = runtime_command("update_driver", ["worker"])
request = enqueue(
    RequestSpec(
        "product", argv=("--ref", "main"), project="sample",
        cwd=str(Path.cwd()), source="selected-repository:main",
        context=(("installation", "default"), ("source-provenance", "configured")),
    ),
    runner=TrustedRunner(runner_argv, str(Path.cwd()), env=tuple(runner_env.items())),
)
worker = ensure_worker(worker_argv, env=worker_env)
result = wait(request.id, output=output_stream, worker=worker)
if result.state != "completed":
    raise RuntimeError(result.error)
exit_code = result.exit_code
```

Every API accepts an explicit absolute `root` for isolated tests or explicit
execution spaces. The default is `Path.home()/".copilot-extensions"/"update-driver"`;
no environment variable silently replaces that authority. A product worker may
call `drain(root=...)`, or use the finite `python -m update_driver worker`
entrypoint. No command/runner submission CLI exists.

The canonical executor uses procutil's explicit installation-owned process
boundary. Bounded installer descendants remain caller-owned; on Windows only
explicitly durable product daemons can leave its cleanup Job through native
breakaway. A restrictive external Job still refuses escape, and contained tests
retain strict cleanup. Completion confirms the installer scope, not termination
of independently owned service daemons. There is no Task, COM or UAC fallback.

The private executor shim places generated Python bytecode beneath the existing
driver root's `cache/python`, outside the invoking runtime's immutable slot.
It skips `site` initialization: the shim uses only the standard library and
explicitly located participant/procutil modules. The pinned product invocation,
its normal interpreter behavior and installation custody remain unchanged.

New Windows queue directories are created atomically with the actual process
TokenUser as owner and protected, inheritable FullControl for that account,
SYSTEM and Administrators. Elevated execution therefore does not leave a
same-account ordinary caller dependent on administrator or Owner Rights access.
Existing directories and their permissions are not rewritten; this is
creation, not an implicit permission migration or a read-only status side effect.

- `RequestSpec(backend, argv=(), project="", cwd="", source="", context=())`
  carries credential-free identity. Context is sorted unique string pairs;
  cwd is normalized, while argument ordering and spelling remain significant.
  Adapters own semantic option normalization and safe-field projection. Never
  put credentials in argv, source, context, error strings, or runner metadata.
  The optional `repair=False` boolean is the existing wire name for explicit
  manual admission past the automatic-update hold, including ordinary manual
  updates and operator repair. It never adds force/recreate arguments or changes
  construction selection. Public `update` adapters set it unless `--auto` was
  explicitly requested; force options do not exempt automatic requests.
  It is not an environment-variable override or a grant of operator authority.
  Automatic records omit the default field, preserving existing identities;
  legacy records without it retain their automatic inhibition semantics.
  Readers already supporting `repair` need no schema migration to admit a
  manual request. Earlier readers reject that field rather than silently
  claiming support. Older CLI parsers reject `--auto` before installation.
  An explicit `BOOTSTRAP_KILLSWITCH_STATE_FILE` override is captured at enqueue
  as the absolute `killswitch_path`, relative to the request's original cwd
  when needed. It participates in identity; a detached or already-running
  worker never substitutes its own override. The empty default is omitted
  from ordinary records, and legacy records continue to use canonical paths.
  Hold readers normalize the selected parent directory consistently with the
  controllers. A relative `WORKTREE_MANAGER_ROOT` in saved context is resolved
  against the retained absolute request cwd, never the worker directory.
  Automatic work with a relative Manager root but no absolute request cwd is
  visibly refused; explicit updates do not consult that automation policy.
  Borrowed Manager execution freezes that root against the same caller cwd
  before restoring its scoped environment, so its execution-time policy and
  configuration reads agree with queue admission rather than the worker cwd.
- `TrustedRunner(argv, cwd, timeout=7200, env=(), context_keys=())` stores a complete internally
  constructed pinned invocation. Only Python import mapping (`PYTHONPATH`,
  `__PYVENV_LAUNCHER__`) can be persisted as environment metadata. Authentication
  remains inherited at execution time, never serialized.
  `context_keys` declares the adapter-approved, credential-free environment
  projection from `RequestSpec.context`: before product startup, the runner
  clears every declared key and restores only the request's saved values.
  The declaration permits at most 128 names, including absent keys that must
  be cleared; the request still retains at most 64 context values.
  This happens before module import and project routing, not just inside an
  eventual command handler. Absent keys cannot leak from the caller that
  happened to start the shared worker. The declaration participates in request
  equivalence; driver capability and Python import keys cannot be projected.
  Adapters must retain the original invocation directory as the runner cwd
  when their front door changes directory during project resolution.
  Update admission captures a nonempty `AGENT_HOME` as an absolute value
  against the retained runner cwd, not the source anchor in `RequestSpec.cwd`.
  Older records with a relative home use that same execution directory for
  scope comparison, preserving independent caller installations.
- `runtime_command(module, args=()) -> (argv, env)` uses `direct_python` and
  the current runtime's `.runtime-bootstrap/runtime_launcher.py` with
  `-I -S -B -X utf8` when present. It never resolves a newer selected slot.
  Genuine source/dev environments without installed-slot evidence use `-m`.
  A completion marker, managed `versions` slot, or bootstrap directory makes
  a missing retention launcher an explicit failure. Linked/reparse-point
  bootstraps refuse rather than degrading to an unretained launch.
- `runtime_script_command(path, args=()) -> (argv, env)` shares the same retained
  runtime selection and refusal rules for an absolute script path. Installed
  launchers validate completion, retain the generation and verify the interpreter
  before dispatching the script with `runpy.run_path(..., run_name="__main__")`.
  The script receives its absolute path as `sys.argv[0]` and unchanged arguments;
  nonzero exits propagate. Relative paths and non-file targets refuse. This is a
  trusted-adapter primitive, not an arbitrary-command submission interface.
  Older immutable generations with module-only launchers do not gain path
  dispatch retroactively; rebuild through the owning installer rather than
  editing a sealed slot or falling back to an unretained invocation.
- `enqueue(spec, *, runner, root=None, coalesce_running=False) -> Request` commits acceptance using
  SQLite `synchronous=FULL`. Only byte-equivalent normalized **pending**
  requests coalesce; runner and source/provenance participate in identity.
  A trusted adapter whose existing identity binds a fully pinned target may
  explicitly set `coalesce_running=True`: equivalent active arrivals then
  follow the same request, output and outcome, including a nonzero result.
  A moving ref or identical update arguments alone do not establish that target;
  Installed Manager and engine requests retain the default later execution for
  active arrivals. Fresh Manager bootstrap also keeps later active arrivals
  separate: its retained Manager/SDK inputs do not pin every marketplace target
  discovered by the following suite update.
  Update requests (`manager`, `engine`, and software-enabled automatic
  `engine-launch-update`) retain at most one waiting selection per addressed
  installation/project authority. A newer accepted request atomically
  supersedes older never-started waiting updates in that scope, including a
  different retained runner, source or explicit option selection. Manager
  bootstrap and installed-CLI requests share their addressed Manager root and
  logical project, including a bootstrap's retained `--project` arguments.
  The running request is unchanged; component provisioning, bootstrap install
  recipes, standalone bootstrap/staged/reconciliation launch phases,
  reconciliation-only automatic launch work and independent scopes remain
  separate. Automatic requests cannot replace a waiting explicit update and
  are refused before admission in that case.
  Superseded records retain their original invocation and finish as
  `completed`, exit code **125**, with an error naming the successor and
  confirming nothing ran. This is terminal non-success, not installation
  completion or proof that the successor succeeded. Existing readers and
  waiters use the same schema and integer-result contract; an old submitting
  runtime still has its original FIFO policy until updated.
  Completed requests never debounce a new attempt.
  This does not yet resolve a central desired target, order
  versions, or bound worker-launch fan-out. The opt-in changes no journal schema.
  Existing unsettled global fences refuse admission with `InterruptedError`;
  a detached caller cannot receive an apparently healthy receipt behind one.
  Explicit manual requests (`repair=True`) are governed by authoritative
  runtime replacement: once exclusive execution custody confirms no conflicting
  writer holds `execution.lock`, manual admission attempts positive restart
  settlement as an optimization, releases remaining unsettled queue or
  foundation records with `recovery_authority='operator_repair'` without
  replaying them or fabricating cleanup proof, and retains unrecoverable
  corrupt/unsupported unguarded state under `retained-uncertain/` with outcome
  marked unknown before establishing fresh incoming execution in the same
  addressed root. Automatic requests (`repair=False`), active live writers,
  corrupt update-authority-guarded databases and symlinked state files remain
  strictly refused.
- `run_explicit(spec, *, runner, root=None)` takes execution custody without
  waiting and runs only its own newly admitted request. An active custodian or
  ordinary pending work is busy; a running row found under acquired custody is
  unsettled and raises `InterruptedError`. It leaves that row unchanged for
  explicit recovery and never replays another request. Acceptance atomically
  records `running` and the admission boot identity under execution custody,
  before invoking the executor. A lost owner in that interval cannot leave
  replayable pending work, including for prior generic workers using this
  journal schema. `on_admitted(request)` optionally publishes the ordinary
  durable receipt before execution. An exception there records interruption,
  not completion or positive descendant settlement. A hard-killed owner may
  leave `running` until the existing free-custody reconciliation records
  interruption; neither an absent receipt nor an interrupted record authorizes
  replay. Existing explicit recovery retains the original identity.
- `status(request_id=None, *, root=None)` reads one Request or a tuple.
  Missing state is empty; status does not mkdir, initialize, repair, or recover
  a database. Unknown schema and malformed records fail explicitly.
- `resolve_failed_unstarted(request_id, *, reason, authorized=False, root=None)`
  resolves only an exact pending request with a recorded worker-launch failure
  and no execution, boot or outcome timestamps. Explicit operator repair
  authorization and the native installation lock are required. The row,
  invocation and original error remain; the appended reason explains its
  terminal `completed`, exit **125** disposition. This is non-success, not an
  installation result or descendant-cleanup attestation. Other requests,
  daemon records and permanent lock files remain unchanged. An identical
  repeated disposition returns the same result; active or execution-bearing
  requests refuse.
  The finite owner command is
  `python -m update_driver resolve-failed-unstarted --request-id <id>
  --reason <reason> --authorized-repair [--root <absolute-root>]`.
  Its help advertises `update-driver.failed-unstarted-disposition/v1`;
  older commands reject the new action. CLI exit zero means the disposition
  succeeded, while its JSON retains the request's nonzero exit code.
- `ensure_worker(worker_argv, *, root=None, cwd=None, env=None, startup_timeout=15,
  python_bootstrap_root=None)` invokes
  `agent_procutil.spawn_daemon(console_children=True, breakaway=True,
  contained_fallback=False)`. Spawn failure is recorded on pending requests
  and raises `SpawnError`; it never falls back to foreground execution.
  Source-only adapters may pass the retained `agent_procutil` source root as
  `python_bootstrap_root`, so leased admission cannot preload dependencies from
  a disposable acquisition. Omission preserves the caller's package. Both paths
  return the original process handle and keep the same startup/lease policy.
  A bounded startup receipt proves that the entrypoint reached the shared
  queue and validated native boot identity (possibly waiting on its lock),
  not that an update has completed. That immutable boot identity is captured
  once per worker and recorded on every transaction it admits.
  The receipt is published only after its file is flushed and closed, so a
  Windows observer cannot race an open writer when consuming it.
  Import failure, early worker exit, and startup timeout remain explicit.
  Default execution also checks native caller-owned process support before
  claiming a request or acknowledging startup. An unsupported runtime leaves
  a precise pending admission error, not an interrupted installation fence.
  Failed boot admission records a precise pending error before worker exit
  and never acknowledges startup; the accepted request remains durable.
  Existing global fences also refuse worker launch with `InterruptedError`.
- `wait(id, *, root=None, timeout=None, output=None, poll_interval=.05, worker=None)`
  follows the logfile and returns the durable terminal Request. A completed
  request preserves the canonical integer exit status, including nonzero.
  Interrupted/blocked outcomes have **no** successful exit status.
  Waiting opportunistically acquires the same nonblocking kernel lock to
  reconcile a lost owner's durable `running` row. It never executes installers
  and needs no second update invocation, PID test, or age threshold.
  Pass the actual `ensure_worker` return as `worker`, retaining its canonical
  process handle for observation. Durable terminal outcomes take precedence.
  A process that holds scoped participant custody for the same root cannot
  wait for non-terminal work: the serial queue admits nothing until that
  participant settles, so `wait` raises `ParticipantError` instead of hanging.
  An in-process participant runs its sub-operation under its own custody
  rather than submitting it as a new request.
  If that exact handle exits while the request is still pending, the waiter
  reports `SpawnError` only after the same nonblocking lock proves no other
  drainer owns execution. It preserves the pending request and records the
  failure; it never restarts or installs inline. A live other custodian can
  still complete the request normally. Debug/synchronous drains may leave
  `worker=None`; production asynchronous callers should pass the handle.
- `drain(*, root=None, executor=None) -> int` serializes with the existing
  `OperationLock`, holding custody across claim, executor, and durable outcome.
  Contending finite workers wait their turn so the final dequeue/exit race
  cannot lose a concurrent submission. Debug uses this same path, not a bypass.
  An optional trusted `executor(Transaction)->int` must finish all its effects
  and cleanup before returning. Returning an exit code certifies that cleanup
  boundary; custom-executor exceptions remain conservatively interrupted.

### Suite execution authority

The adapter-only `current_authority` and `change_authority` APIs select either
the standalone suite updater or a named project controller. With no explicit
selection, the existing project-controller and standalone routing is unchanged.
Read-only inspection uses one snapshot while a first writer publishes a new
queue. An empty version-zero database remains unconfigured without schema writes;
guarded, foreign or nonempty state still requires normal validation.
An explicit selection is per marketplace cell; receipt paths for different
plugins in the same cell share it. The legacy installation has a separate
per-user selection. The installation owner still validates its own receipts.

The switch waits for installation custody and pending work, refuses unsettled
execution, and records the selection atomically in queue schema 6. This schema
is introduced only on an explicit switch and makes older queue clients refuse
rather than ignore the selection. Existing schema-5 standalone selections stay
readable; a schema-5 project selection requires a capability-verified upgrade,
even when the selected project is unchanged. An already-admitted project
request may read that legacy selection only under its matching live borrowed
custody; new submissions remain blocked. Previously accepted unstamped native
requests may finish under an unchanged schema-5 standalone selection, while
schema 6 continues to reject unstamped late writers. Upgrading affects the
shared queue, so the callback must qualify all clients that will continue to
use it.

Capable adapters tag requests with the chosen authority; a legacy submission
that raced the switch cannot execute under it. The capable queue also fences
its native Worktrees, plugin and Manager installation/provisioning writers in
project mode, and stamps their standalone admission while holding the same
authority lock. For native cell roots it resolves the physical installation
and rechecks the cell receipt; shared legacy writers must satisfy both global
and any supplied cell selection. Unrelated request backends and independent
cell roots remain independent. The exported
`QUEUED_NATIVE_WRITER_CAPABILITY` describes this queue boundary only: it is
not proof that an unqueued writer, old Picker, scheduler or shared legacy
installation is covered.

`change_authority` requires a trusted `verify_capabilities(deadline)` callback.
It must check the actual selected Worktrees, Manager and worker providers and
prove that every direct writer, retained old Picker and automatic scheduler
which can bypass the queue is either capable or settled. It must also coordinate
global authority when a cell-managed portfolio shares a legacy runtime. A
version, downloaded payload, queue capability, or unconditional success is not
that proof. The callback owns bounded
probe cleanup and must honor the monotonic deadline; a late result cannot
publish a mode. Schema 6 alone cannot fence a process that bypasses the queue.
No public mode-switch command is supplied by this primitive.

An interrupted first switch leaves a guard that makes capable clients refuse
until the switch is retried under the same checks. If an already-prevalidated
legacy writer committed a never-started suite request after that guard, a
capability-verified retry terminally refuses that request instead of letting it
strand the queue. A pending row with any execution evidence remains an
unresolved fence, is never replayed or terminally refused, and uses the
existing restart-confirmed or explicitly authorized repair recovery. Waiters
on that row or queued behind it receive the fence without needing a worker
handle or timeout. Unrelated pending work remains pending and must settle
before the initial schema upgrade.
A missing guard or database, malformed selection, or uncertain execution refuses
rather than restoring legacy mode. Neither inspection nor switching starts an
update or a service.

### Automatic-update KillSwitch and explicit/manual admission

Before each pending request becomes running, the existing owner re-reads the
addressed Manager's existing `[maintenance] automatic` preference and the
shared bootstrap KillSwitch, including its legacy-path fallback and existing
`BOOTSTRAP_KILLSWITCH_STATE_FILE` selection. An active switch completes automatic
jobs with exit 3 and error `automatic-update KillSwitch active; nothing ran`.
Their start time stays absent, no product runner or installer starts, and the
pending position is released. Status and wait retain this non-success outcome;
the worker continues to later jobs. Clearing the switch permits new automatic
requests, but does not replay jobs already retired.

The Manager preference is evaluated only for an explicitly automatic update.
An explicit `WORKTREE_MANAGER_ROOT` uses that request's addressed installation;
unrelated cells without a Manager binding do not inherit a default Manager's
veto. Manager adapters retain that existing context key when submitting or
forwarding a request. Missing preferences preserve the existing enabled default.
Invalid/unreadable maintenance policy refuses automatic work with its actual
diagnostic; it cannot block a manual update. Python 3.11+ uses `tomllib`;
an older interpreter can use its already-available `tomli`, otherwise configured
automatic policy reports unsupported rather than being silently ignored.
No parser is downloaded at admission.

Explicit/manual `repair=True` requests (without `--auto`) bypass this
automatic-update inhibition under the operator authority of the submitting
driver. They retain the same execution lock and native process containment,
while performing bounded manual continuation through stale, unsettled, or
unrecoverable queue/foundation fences without replaying prior uncertain work
(leaving authority-guarded corrupt queues and active live writers fail-closed).
Switch activation does not kill a running job. Ordinary jobs require no
additional per-job provenance approval: their trusted adapter and normal
installation admission remain responsible for source and execution integrity.

As with the bootstrap guard, missing state means inactive; malformed or
unreadable state warns and retains the existing fail-open policy. The shared
default-installation hold does not cross into independently namespaced cells:
`COPILOT_EXTENSIONS_CONTEXT` retains its existing scope exemption, not a grant
of manual authority or an invented per-cell hold policy. Manual/automatic
admission above applies where that hold is applicable.
Manual and automatic requests have different persisted identities even when
their installer argv is identical, and therefore cannot coalesce.
No database migration, direct queue edit, new scheduler or flag removal is
needed. Older pending jobs are handled by the next capable worker; updating
source alone does not upgrade a selected or already-running worker.
The Manager's [Installation & Updates controls](../../worktree-manager/docs/configuration.md#automatic-update-controls)
expose the existing switches, not a new policy store or recurring-controller
enrollment. A retained old worker must be upgraded before claiming enforcement
of a newly supported Manager-policy veto.

### Queued automatic ownership

`QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY = "queued-automatic-ownership/v1"`
identifies executing-driver support for the optional version-1
`automatic-updates.json` ownership policy. Raw automatic `engine` and
software-enabled `engine-launch-update` requests re-read it before becoming
running, under the queue's existing execution lock. An absent policy preserves
standalone behavior; an enrolled Manager/external owner, explicit disable or
invalid/unreadable policy yields a durable exit `3` without a product runner.
Explicit/manual updates and independent cells retain their existing scope.
Manager requests retain their origin-specific admission and nested handoff;
an engine participating in that same request does not submit another request.

The shared `update_driver.automatic_updates` module owns this policy's strict
reader and model. Manager policy publication uses its `enrollment_custody()`
barrier: the same canonical queue `execution.lock`, not a lock held by the
submitting/waiting CLI. A live worker therefore excludes ownership changes even
after that CLI exits. Enrollment refuses a busy execution owner without changing
policy; it neither drains pending work nor creates a queue database. Existing
Manager foreground/policy locks remain in place, without another executor,
participant protocol or installation journal.

Qualify the actual selected driver and enrollment writer before relying on
this boundary: older workers do not enforce it, and older enrollment writers
do not take the queue lock. Updating a payload alone upgrades neither one.
Caller migration, legacy scheduler retirement, enrollment and native
Windows caller-Job survival remain separate qualification gates. The fixture
process regression covers waiter exit and retained worker custody, not host
enrollment or production Windows Job escape.

## Execution and borrowed custody

The default executor reads each persisted trusted runner over a subprocess
boundary; one product never imports another. The original worker runtime owns
`agent_procutil.owned_process.run_caller_owned`, a finite strict native Job on
Windows or a Linux/macOS caller-death guardian/group. The private shim changes cwd,
sets only safe import mapping and the ephemeral witness, directs stdout/stderr
straight to `<request-id>.log`, and executes the exact pinned product invocation.
On Windows it waits for the product inside the owned Job rather than using
CRT exec, which would retire the root before its replacement settles.
Python output is unbuffered; other programs must themselves flush output.
No multi-minute captured-output buffering is introduced.

`Transaction` exposes `request`, `root`, `log_path`, `assert_owned()`, and
`participant_env()`. The latter creates an ephemeral mutually authenticated
named pipe (Windows) or Unix-domain socket (POSIX), **not** a network service
or scheduler. The capability is passed only in the live subprocess environment
and is never written to SQLite/logs. A nested engine uses:

```python
from update_driver import borrowed_custody

custody = borrowed_custody()
if custody is not None:
    with custody:
        with custody.execution_scope():
            execute_canonical_update()
else:
    enqueue_ordinary_request()
```

`execution_scope()` registers a cleanup obligation with the existing owner
before product execution. Only an ordinary return certifies completion and
releases it; an exception makes the participant unusable for further mutation.
If that participant exits or converts the exception into an integer status,
the owner still records interruption and refuses later queued work until the
existing positive-settlement policy permits recovery. Nothing creates a second
queue, lock or journal completer. New scope messages require an explicit owner
acknowledgement; a downlevel owner refuses before the body can mutate rather
than silently ignoring the obligation. Legacy ownership assertions, including
the native foundation builder, keep their existing wire contract.

Short Unix endpoints retain their existing location under the execution root.
If that pathname exceeds the native byte limit, the same witness instead owns
a short-lived, user-private temporary directory and removes it when the witness
closes. Clients verify that directory's owner and private permissions; the
authenticated execution root and request identity remain unchanged. No queue
is relocated, second owner created, or capability written to a file. A
temporary-folder configuration that cannot provide a short endpoint refuses
explicitly rather than weakening authentication or selecting another queue.

`borrowed_custody(root=None, environ=None)` returns None only for an absent
witness; missing-required, malformed, forged, wrong-space, or stale evidence
raises `ParticipantError`. `participant(root=None, request_id=None,
witness=None)` requires evidence explicitly. Participants challenge the live
authenticated owner and should reassert before each consequential stage.
Entering a verified custody consumes its matching ambient transport (and the
matching entry in an explicit mutable test-environment mapping), without
restoring it on exit. A differing ambient token is not removed. The live
capability is held in the current context-local scope, not in the installer's
ambient subprocess environment. Exiting resets that scope and closes the
connection; an unrelated child cannot gain authority from ambient inheritance.

For a deliberate, trusted nested **update** operation only, use the new export
`participant_environment() -> dict[str, str]`:

```python
import os
from update_driver import participant_environment

update_env = dict(os.environ)
update_env.update(participant_environment())
invoke_known_update_suboperation(env=update_env)
```

The helper reasserts the currently scoped custody before returning its ephemeral
witness, and returns `{}` outside custody. Nested scopes restore the outer
scope, never ambient transport. Independent thread/context scopes and inherited
foreign-process state do not export the capability. Do not inject this mapping
into ordinary installer/service/daemon launches: only explicitly trusted update
handoff seams should carry it. The private runner still supplies bootstrap
transport to its direct product invocation, which consumes it on entry.
The transaction owner remains the sole journal completer. An environment flag,
PID, `--no-manager`, or a timestamp alone never proves custody. This is a
same-user cooperative capability, not a sandbox against code with access to
the owner's process memory.

## Failure and recovery boundary

Worker death initially leaves `running` durable. A waiter, submitter, or later
worker must acquire the same kernel lock before recording that row as
`interrupted`; this becomes a global fence. Read-only `status` remains a
journal-only view. No age/TTL reclaim, silent replay, unknown-process killing,
automatic fence clearing, or success-shaped fallback exists. A custom executor
must use a caller-owned tree or retain an equivalent conservative fence.

The canonical subprocess owner cleans native descendants before returning.
Unsupported native custody fails closed. POSIX targets must remain in their
inherited native group; deliberate group escape, cross-kernel commands, and
privilege transitions require their own supported owner. An interrupted fence
is not cleared merely because cleanup probably completed or the lock is free.

### Native-confirmed same-boot failure

The default executor receives an explicit `run_caller_owned(on_settled=...)`
notification only at a known pre-launch refusal or after the entire strict
Windows Job / POSIX group has been positively settled. If execution then fails
and all borrowed participants close cleanly, the owner records `interrupted`
with **no exit status**, the original exception type, `settlement_kind` of
`native_scope`, `settled_at`, and the unchanged admission boot in
`settled_boot_id`. This is a failed request, not a fabricated canonical result.
The waiter still reports failure, but later requests may execute on the same
boot without clearing history or replaying the interrupted work.

Cleanup failure, lost custody, unclosed/abandoned participants, arbitrary custom
executor exceptions and owner death do not produce that proof. Their fences
remain. Native foundation progress keeps its independent interruption checks;
a settled queue request cannot clear an uncertain foundation operation.

Schema **4** retains schema 3's explicit settlement kind and adds separate
`recovery_authority` and `released_at` fields. Read-only status and enqueue
also accept schemas 2 and 3 without migrating them. A drainer migrates a valid older
queue only while holding the existing installation lock and an immediate
SQLite transaction: requests and pending identities are preserved, existing
changed-boot settlement becomes `kernel_restart`, and old interrupted records
remain unsettled. Migration never invents native cleanup evidence for them.
Downlevel code that does not support schema 4 refuses the upgraded database rather
than silently interpreting authorization as cleanup proof. Schema 1 remains unsupported.

### Explicit positive settlement after kernel restart

`Request.boot_id` is recorded at transaction admission, under the
installation lock, before invoking the executor. `kernel_boot_identity()`
reads Linux's kernel boot UUID, macOS `sysctlbyname("kern.bootsessionuuid")`,
or Windows `NtQuerySystemInformation(SystemBootEnvironmentInformation=90)` BootIdentifier.
It never derives identity from uptime, timestamps, PIDs, or a user-set flag.
Unsupported/missing native evidence fails admission explicitly.

```python
from update_driver import recovery_status, recover_after_restart

availability = recovery_status()  # advisory, read-only; does not create state
settled_requests = recover_after_restart()  # explicit mutation, same OperationLock
# No executor ran. A separate explicit normal update may now be requested.
```

- `recovery_status(*, root=None) -> RecoveryStatus` reports
  `current_boot_id`, `eligible_ids`, `refused`, and `error`. Each
  `RecoveryRefusal` contains `request_id` and a precise `reason` code.
- `recover_after_restart(*, root=None) -> tuple[Request, ...]` acquires the same
  `OperationLock` nonblockingly. A live owner, missing/malformed identity,
  platform mismatch, or same kernel boot refuses with `RecoveryError`.
  One unprovable fence refuses the whole reconciliation, not a partial reset.
  Recovery opens an existing database with SQLite `mode=rw`, never creates or
  initializes one, and checks its file identity across reconciliation.
  Missing/disappeared/replaced state refuses explicitly, including a database
  removed between the initial observation and the mutation boundary.
- For interruptions without native scope proof, this existing recovery path
  requires a different native boot UUID on the same platform. Settlement adds
  `settlement_kind=kernel_restart`, `settled_boot_id` and `settled_at`, preserving the interrupted state, failure
  text, absent exit status, and original admission identity. A crashed
  `running` record becomes `interrupted`, never successful or replayed.
- In this restart-evidence path, only positively settled fences stop blocking later work. Existing
  pending work stays pending until an explicit normal worker/update runs.
  Repeating settlement is idempotent. There is no force/TTL/PID reset, manual
  database-edit/delete recipe, root rotation escape, or reboot command.

Schema 1 predates admission boot evidence and is explicitly unsupported rather
than silently upgraded into fabricated recovery authority. Malformed state
also refuses. Neither this proof nor the distinct authorization path below
authorizes manual journal surgery, a reboot, or an unrequested live repair.

### Execution-domain boot observations

The additive `update_driver.boot.native_execution_domain_boot_evidence()`
returns a frozen `ExecutionDomainBootEvidence` observation with exactly
`version`, `platform`, `source`, `domain` and `boot`. Version **1** has one
implemented source: Windows `windows-vm-generation-counter`, paired with the
existing native Windows boot UUID. `domain` is the lower-case hexadecimal
encoding of the device's 16 output bytes, not a UUID or a machine/profile ID.
`parse_execution_domain_boot_evidence(record)` strictly decodes this exact
record shape and source; decoding stored or caller-created bytes does not
attest that they came from the native provider.

The provider opens the fixed `\\.\VmGenerationCounter` device, performs only
zero-input `IOCTL_VMGENCOUNTER_READ` operations, and closes each handle. It
samples the counter twice inside two equal native boot observations and
refuses any observed change. No event-driven wait, subprocess, inventory,
state-file creation, elevation, installation or service operation is involved.
Device absence, access denial, native errors, invalid lengths or sentinel
identities raise `ExecutionDomainEvidenceError`; there is no fallback.
The [Windows API](https://learn.microsoft.com/en-us/windows/win32/hyperv_v2/virtual-machine-generation-identifier)
requires administrator/SYSTEM access. This API never requests those rights.

The [VM Generation ID contract](https://uapi-group.org/specifications/specs/vmgenid/)
keeps the generation unchanged across ordinary guest reboot and live migration,
but changes it for cloning, snapshot restoration and backup recovery. Thus a
copied home/state root on another conforming VM cannot reuse its domain
observation. A restore/import that changes the generation conservatively loses
continuity even if it is administratively considered the same VM. A hypervisor
that duplicates or fails to refresh the generation is outside this provider's
supported contract. The value identifies the guest execution generation, not
its physical host or installation.

Linux (including WSL), macOS, physical Windows hosts without the device and
Windows containers without access to their execution kernel's device are
unsupported or unavailable. Sharing a device/kernel does not make a container
restart a kernel boot. No machine-id, SMBIOS UUID, mounted-home stamp or
environment override substitutes for the missing native source.

This source is **not yet native-qualified for state migration**. Actor-free
tests cover the actual ctypes call construction and record boundary, not a
real device, clone or reboot. Actual provider/venue qualification and a
same-domain real-boot-crossing lane remain required before migration admission.
The observation is unwired: it changes neither existing queue recovery nor
watch journals, authority selection or ordinary startup. The existing
`kernel_boot_identity()` / `valid_boot_identity()` APIs and all their callers
retain their original behavior. A later consumer must retain original evidence,
freshly sample through this owner at its guarded boundary and refuse unsupported
providers; a parsed record or package version never grants recovery authority.

### Explicit operator-authorized queue release

`recover_for_repair(*, authorized=False, root=None) -> tuple[Request, ...]`
requires literal `authorized=True` from an explicitly authorized repair adapter.
It releases valid running/interrupted/blocked queue records without requiring
historical cleanup, pre-launch, boot or old-owner evidence. This is **authorization,
not positive settlement**: `recovery_authority=operator_repair` and `released_at`
record the release, while `settlement_kind`, `settled_at` and `settled_boot_id`
remain absent. Failed outcomes, error text, admission identity and pending work
are preserved. A crashed running record becomes interrupted, never successful.

The operation acquires the existing installation lock nonblockingly and upgrades
valid schema-2/3 records under one immediate SQLite transaction. Missing/replaced/
malformed state or a current lock owner refuses without partial release. Repeated
calls are idempotent; ordinary admission never chooses this policy implicitly.
Restart assessment, queue admission, worker startup, pending waiters and foundation
queue admission all distinguish this authority from native cleanup proof.

Manager and Worktrees expose `update --recover-for-repair [--json]` without
requiring a project or starting an installer. That command authorizes
only queue release; it runs no installer and replays nothing. A subsequent
explicit ordinary update uses the same canonical queue and executor.
This bounded API is not a complete force-reinstall operation: active-installer
retirement, corrupt-journal reconstruction and independent native-foundation
repair remain separate work. An unsettled foundation record is never cleared by
queue release. Optional audited pre-launch recovery is also separate, never a
historical-proof prerequisite for operator-authorized repair.

### Native foundation progress and interruption

The earlier Python-free construction boundary has a separate, narrowly scoped
progress record, **not another request queue or installation owner**:
`<execution-root>/foundation-operation.json`. It uses
`copilot-extensions.installation-foundation-operation`, version `1`, and the
same `<execution-root>/execution.lock`. Its native progress remains version 1,
independent of the schema-4 queue; no request history is deleted or moved to
another execution root.

`foundation_status(root=...) -> FoundationOperation | None` reads that bounded,
plain-file record without creating anything. It records only operation/source
digest identity, native admission boot, state, timestamps, canonical exit status,
bounded failure reason codes and explicit old-boot settlement. No submitted
commands, credentials or participant capabilities belong there. A recorded
`running` state is journal evidence, not proof that its owner remains live.
Missing progress alongside existing `foundation/` artifacts is a readiness
error, never permission to fall back to a legacy installer.
Python and Linux native readers retry at most three times when an ordinary
file's path/descriptor identity changes during atomic replacement. Each attempt
reopens and validates the complete snapshot; persistent replacement, nonplain
inputs and malformed data remain explicit errors, not stale/default results.

Trusted producers use `foundation_state.begin`/`finish` only while holding the
actual canonical `OperationLock` for this execution root, or a live authenticated
`BorrowedCustody` for that same root. Acceptance is
published before mutable foundation staging; writes flush data and use
write-through replacement on Windows or directory fsync on POSIX. An integer
outcome certifies the producer's complete cleanup boundary. Unknown settlement
has no exit status and remains interrupted. A second begin cannot overwrite
its active or interrupted operation, and completion must match the exact
admitted record.

Admission also reads any existing SQLite queue without creating one. Unsettled
running, interrupted or blocked plugin work refuses foundation construction.
Only the exact currently executing transaction under the same live lock may
enclose foundation work; an abandoned running row is not that authority.
Orphaned SQLite sidecars without their database also refuse, rather than
creating an apparently empty replacement. Windows readers share deletion; write-through publication retries bounded
reader-sharing conflicts under custody. A persistent conflict fails explicitly
without reporting completion or discarding the prior progress.

Pending plugin requests may be accepted behind a **live** foundation owner,
but only the kernel custodian can execute. A later free-lock observation changes
unfinished native progress to `interrupted`, never success or automatic replay.
Enqueue, worker launch, wait, drain and pending-worker failure observation all
retain that global fence. An executor that leaves native construction uncertain
cannot commit its own request as successful.

`recover_foundation_after_restart(root=...)` explicitly settles only a
different, positively observed native boot on the same platform. It preserves
the interrupted outcome, source identity, absent exit status and original
admission identity; it never rebuilds or executes pending work. A live custodian,
same boot, malformed or lost state, platform mismatch or changed observation
refuses. Ordinary queue recovery reports `native_foundation_recovery_required`
instead of pretending the execution space is clear; settle that native record
first, then separately apply the existing queue recovery when required.
Deleting control files or rotating roots is not recovery.

On Windows, the packaged `update_driver/foundation.ps1` provides the same
progress protocol without Python. Load the canonical native operation lock
first. `Start-NativeFoundationProgress -Custody <held-object> -Root <execution-root>
-Plugin <absolute-update-driver-source>` hashes the fixed four-sibling
non-generated inventory and publishes running progress under that exact lock.
`Get-NativeFoundationProgress -Root <execution-root>` is read-only; it returns
the validated JSON record or no record. It rejects duplicate/unknown fields,
nonprimitive or invalid types, inconsistent outcomes, linked paths, invalid
UTF-8, trailing content and records over 32 KiB. Native boot evidence comes
directly from the same Windows kernel query as the Python implementation.

`Complete-NativeFoundationProgress` takes the same custody, root and plugin,
the exact admitted JSON as `-Operation`, an optional `-ExitCode` and a bounded
`-Reason`. Zero requires unchanged source bytes; a nonzero code requires a
reason; an absent exit status requires an uncertainty reason and leaves the
interrupted fence. Only a trusted producer that has settled its entire owned
child tree may certify an integer outcome. Persistence uses a flushed,
write-through temporary and bounded atomic replacement; it never edits the
queue or deletes foundation artifacts.

This native entry is deliberately **cold-only**: any existing SQLite queue or
WAL/SHM/journal sidecar requires the established queue-aware Python authority.
It does not interpret SQLite, assume a free lock settles an old request, or
rotate the execution root to evade queued/uncertain work. The Python
`foundation_state.begin` remains the upgrade/enclosing-transaction path.
Native inventory hashing binds bytes, not TOML semantics; the fixed builder
still validates package names, dependencies and local references before staging.
No acquisition or mutable construction is performed by these progress helpers.

These progress helpers are not ordinary plugin entry points. The finite producer
below owns prerequisite acquisition and construction; first-use adapters remain
separate work.

On Linux, `update_driver/foundation.sh` supplies the corresponding cold progress
and fixed-source helpers in Bash 4.4+, using GNU coreutils/findutils, `flock`,
`iconv` and the existing strict `json-query.awk`. The parser is a declared
standalone asset of `tools/sync-installation-context.py`, not another JSON
implementation or Python runtime dependency. Load the canonical
`single_instance_lease/operation.sh` and acquire the actual root's FD 9 first:

```bash
source "<single-instance-lease-source>/src/single_instance_lease/operation.sh"
source "<update-driver-source>/src/update_driver/foundation.sh"
enter_native_operation_lock "$root/execution.lock"
start_native_foundation_progress "$root" "$plugin"
operation="$__foundation_document"
freeze_native_foundation_source "$root" "$plugin" "$root/frozen" \
    "${__foundation_value[source_hash]}"
# Only a trusted producer's positively settled child tree permits an integer.
complete_native_foundation_progress "$root" "$operation" "$plugin" null cleanup_unproved
leave_native_operation_lock "$root/execution.lock"
```

`read_native_foundation_progress "$root"` never acquires custody or creates
state. It sets `__foundation_present` to `0` or `1`; for a present record,
`__foundation_document` retains the bounded snapshot and
`_native_foundation_encode` prints its validated canonical representation.
Readers reject NUL, invalid UTF-8, malformed/duplicate/unknown fields and
non-finite or inconsistent values. Timestamp tokens and signed 64-bit integer
outcomes retain their exact JSON spelling rather than round-tripping through
awk's floating-point arithmetic.

All mutators reassert the same kernel-proved FD 9. Encoded writes, including
their trailing newline, must fit the reader's 32 KiB limit before any temporary
is created; refusal preserves the prior readable recovery evidence. Writes use a private
temporary, filesystem sync and atomic replacement. `reconcile_native_foundation_progress`
records a lost owner as interrupted without certifying descendant settlement;
`recover_native_foundation_after_restart` requires a different actual Linux
kernel boot and retains the original interrupted identity/outcome. Neither
operation edits or initializes a queue. The same cold-only queue/sidecar refusal
applies before native admission.

`native_foundation_source_digest` and `freeze_native_foundation_source` use the
same UTF-8, byte-sorted four-package inventory as Python and PowerShell,
including both canonical installer-engine variants. Freezing requires a new
destination inside the execution root, which cannot be inside a source package.
Both the root and destination must remain outside all four source packages,
including when the execution root is an ancestor of the selected sources.
It rechecks the original and frozen inventories under custody. These Linux
helpers do **not** launch a producer, acquire prerequisites, settle child groups,
or implement Linux genesis/upgrade; those remain separate integration work.

### Linux foundation producer

`scripts/foundation-submit.sh <execution-root> <full-source-sha256>` launches
the fixed `foundation-produce.sh` through the canonical native process helper.
Its `launched:<pid>` acknowledgement is not durable installation acceptance
or completion: observe `foundation-operation.json` for the admitted operation
and outcome. This is an internal foundation-construction front door, not a
plugin provisioning request or an arbitrary-argv installer.

The producer holds the same FD 9 flock before staging, freezes the fixed
four-package source closure, and acquires pinned uv/private managed Python
through the existing installer-engine helper. It does not require Python or
uv on PATH. The native acquisition guardian keeps its direct session child
alive through Bash's deliberate exec of that private interpreter.
`NativeChildCustody` must retire the entire pinned group before the producer
accepts its integer prerequisite result. The same process consumes the
inherited flock, issues the existing participant witness only to the fixed
builder, and completes native progress after construction and source rechecks.
Failure before private Python or positive group settlement preserves an
interrupted fence, never a success-shaped or settled integer result.
The canonical constructor still requires native `ps` process observation;
the producer refuses a missing observer before creating execution state.

An existing selector or queue/sidecar requires the selected immutable
foundation's own retained `foundation_linux` module and canonical queue
admission. Missing/legacy capability refuses; no queue is initialized, cleared
or reinterpreted by the native shell. Pending requests survive an upgrade,
and the existing immutable-generation/retention contract preserves the old
slot. A matching healthy selection returns without another acquisition.

The explicit manual `foundation` portfolio includes real Linux cold downloads,
caller process-group destruction, a contained-launch control, native
acquisition parent loss, immutable upgrade, pending-request preservation and
source removal. These are separate from fresh clean-room OS qualification,
macOS support, publication-wrapper migration and authorized host rollout.

### Fixed foundation construction participant

On Windows, `update_driver/participant.ps1` supplies the native owner side of
the existing version-1 participant protocol without Python. After loading the
canonical `single_instance_lease/operation.ps1`, call
`New-NativeParticipantWitness -Custody <held-object> -Root <execution-root>
-RequestId <operation-id>`. It requires that actual native object to hold the
root's `execution.lock`; a PID, boolean, environment flag or other lock path
is not custody. Owner-thread issuance creates a retained read-only assertion;
each authenticated exchange rechecks the original handle, path and identity.
Release or owner death invalidates joined and future participants.

`Environment()` returns the ephemeral `UPDATE_DRIVER_WITNESS` value for only
the fixed trusted construction child. Do not persist or log it, or expose it
to prerequisite downloads or arbitrary subprocesses. The unchanged Python
participant consumes the inherited capability before package children.
Close the witness with `Dispose()` before releasing the operation lock, in
`finally`. Same-user named-pipe ACLs, bounded pickle-free JSON/HMAC exchanges,
and independent joined clients preserve the Python protocol. Invalid clients
lose their connection, not the genuine owner's custody; listener failure is
reported by export/close rather than granting alternate authority. This is
cooperative same-user custody, not a sandbox against process-memory access.
The bridge does not launch construction, publish progress, acquire prerequisites
or enable a cold producer.

At most 16 clients may be joined concurrently. Excess connections are refused
without revoking already joined participants; capacity returns after disconnect
observation. Stalled handshakes expire independently. Async I/O retains its
task-owned wait handle through completion/cancellation even after a deadline.

`scripts/foundation-build.py` constructs only this library plus the canonical
`agent-procutil`, `single-instance-lease` and `zdd` sibling packages. The fixed
manifests, local references and complete non-generated source inventory must
match admission. This raw-source closure is identical in shape on development
and materialized payloads. Existing installer-engine/versioned-runtime sync
owners supply its byte-identical construction helpers; Manager and plugin
runtimes are not dependencies.

The Windows dependency metadata declares `agent-zdd` only on Windows; the
fixed source inventory includes its stdlib-only transport on every platform
so native and Python admission hash the same complete construction inputs.

The internal participant requires a live borrowed execution witness and
matching running foundation progress **before staging**. It consumes the
witness before package children, freezes the admitted source, and uses canonical
`numbered_candidate` construction, non-editable dependency governance, installed
health and process retention. It reasserts custody and source identity before
link-free activation. Native admission remains the sole progress completer.
There is no arbitrary command/package recipe or unlocked construction mode.
Invoke its interpreter with `-I -B -X utf8`; the entrypoint supplies only its
fixed package/helper import paths.

The canonical runtime root is `<execution-root>/foundation`. Slots are named
`foundation-<full-input-sha256>`; that is a content-addressed foundation name,
not a Git commit or a rewritten distribution version. Ordinary canonical
completion and current/last-known-good selectors own publication. Exact input
hashes distinguish same-package-version changes, and failed/unhealthy
construction never selects an incomplete slot. Foundation discovery must bind
the expected complete slot and protocol, never choose another source by age or
lexicographic fallback. Existing retained workers and queue state remain under
the same execution root; bootstrap interpreter files must outlive any dependent
venv and are not removed by this participant.

The construction participant itself does not acquire a bootstrap interpreter,
write admission/completion records or modify a plugin publisher. The separate
Windows producer below owns those earlier construction stages.

### Driver-owned Windows broker adoption

After Windows foundation selection settles, the same construction participant
calls `update_driver.windows_broker.adopt(runtime_root, slot, root=execution_root)`.
It requires an authenticated inherited or already-scoped witness for the exact
execution root and registers its execution obligation with that same owner.
Both native PowerShell and Python witnesses support nested begin/end scopes;
disconnecting with an open scope prevents successful witness disposal and
later admission. No independent mutation lock, installer queue or forced
recovery is introduced.

An installer running the selected installed interpreter can invoke the same
adapter across its existing process boundary:

```text
python -I -m update_driver.windows_broker --runtime-root <installation-root> --slot <immutable-slot> --execution-root <driver-root>
```

All three paths are explicit. The entry point accepts no command recipe,
requires the same live inherited witness, and reports `{"adopted": true}` only
after reconciliation completes. Missing custody, contained execution and an
invalid installation refuse without provisioning another execution owner.
This entry point is for owning installers, never an ordinary spawn fallback.

Adoption validates the fixed immutable action paths, recovers pending broker
publication, loads the prior owned registration and reconciles under that
custody. It runs outside the runtime publication lease. A retained, qualified
candidate may be adopted before application selector publication so the first
activation callback already has its launch prerequisite. The broker's durable
runtime ownership is independent of application selection or rollback.
A crash after selection
but before adoption does not discard a prior action: its durable runtime
reference remains until explicit adoption/recovery settles. Missing first
adoption is an explicit launch prerequisite, not a foreground-worker fallback.
Contained construction never adopts an OS registration, and direct contained
adoption refuses before reading installation state.

Foundation construction adopts after its own selection. The Windows Manager
installer adopts before its first publication callback through the fixed
installed entry above. Its explicit cold bootstrap and `self-install --apply`
drive the existing finite native executor, while inherited/scoped callers
join their owner. Ordinary `ensure_worker` failure still never falls back to
foreground execution. Other consumer installers and the normal daemon-launch
default remain separate migration and qualification gates.

The Windows Worktrees installer similarly adopts a retained numbered candidate
before helper publication, recovery or monitor activation. Its explicit native
entry takes driver custody before legacy or namespaced publication leases; a
cold caller submits only the fixed installation recipe to the same finite
executor. A reentry marker selects a live-witness check, never authorizes
mutation by itself. Scoped installer children re-export the current witness;
source-only fixtures reconstruct their own import graph after the Manager
intentionally strips parent Python overrides. Mutable development slots are
not broker actions. Full construction, live maintenance and desktop consumers
remain distinct qualification obligations.

Bridge and Codespaces use the canonical payload-local `installer_driver.py`
adapter and shared native entry helper for their fixed Windows
install/update/provision recipes. The adapter
binds source, installation root and native options, joins raw or scoped custody,
and requires a live witness on native reentry before self-staging. Its attached
construction owner retains the canonical helper/launcher bundle before
completion; a reused slot is verified without writes. Installed broker adoption
then precedes selection and service callbacks; Bridge keeps its existing rollback
boundary. Codespaces retains the previous numbered broker action during explicit
development-generation use and restores it through the deployed release helper.
This adapter is not a generic command runner, and neither it nor
`ensure_worker` provisions a missing broker during ordinary launch.
Its uninstall path calls `windows_broker.remove` under the same live owner,
retains the adopted action through native removal, and refuses pending
publication or uncertain cleanup before runtime deletion. Dry-run is read-only
with respect to both the driver and application installation.

`tests/test_native_participant.py` exercises the real stock-PowerShell owner
against unchanged Python participants: simultaneous joins, consumed environment,
kernel-lock contention, forged/mismatched and malformed/oversized messages,
owner release/death, same-path replacement, closed witnesses and absent custody.
`libs/single-instance-lease/tests/test_native_operation.py` independently proves
that an IPC thread may only invoke the issued read-only assertion, not assert
or release ownership. These are native interoperability controls, not a cold
foundation installation or non-Windows native bootstrap claim.

### Finite Windows foundation producer

`Start-NativeFoundationProducer -Root <execution-root>
-Plugin <absolute-update-driver-source> [-ExpectedSourceHash <sha256>]`
starts only `scripts/foundation-produce.ps1`, through the canonical native
outside-Job admission helper. It requires stock Windows PowerShell 5.1 and
returns the actual process handle, **not a completed installation receipt**.
Waiting callers observe that process plus the matching durable foundation
record; they never run acquisition or installers themselves. A launch refusal
does not select a foreground alternative. The direct script is the supervised
debug path and acquires the same kernel authority.

The optional `-NativeBootstrap` selection is used by Dispatch's explicitly
admitted cold first-use owner. It chooses the shared
[finite native bootstrap launcher](../agent-procutil/docs/native-bootstrap.md#explicit-cold-launch),
not the prepared-Python daemon adapter. The first-use owner and foundation
producer have separate instance records, with an 840-second operation ceiling
and no extension of an active parent's original deadline. The producer uses
the canonical packaged bootstrap capture owner for bounded acquisition and
construction children. After validating the acquired interpreter, it transfers
the same process/instance into prepared custody before builder work. Retained
foundation and queue-aware admission paths make the same transition before
their first Python operation. A later rebuild retains that original prepared
guard and interpreter rather than transferring custody again to the newly
acquired construction interpreter. The producer imports the receiver in its
own script scope; an entrypoint's import does not initialize target-script
transport state. Other callers keep their existing default.

`tests/test_foundation_upgrade_process.py` drives this native selection through
both source upgrade and failed retained-health rebuild, with controlled inner
acquisition/construction helpers. It preserves the pending queue and original
selection while requiring a completed prepared instance. These orchestration
controls are not substitutes for the original cold installation portfolio.

The finite worker holds the exact installation lock across source admission,
prerequisite acquisition, construction, activation and outcome persistence.
Only real kernel lock contention waits; malformed paths, absent capability
and unsupported state refuse. Execution roots inside the source closure are
rejected before control-directory creation. New control roots use the same
TokenUser-owned protected inheritable ACL as the Python queue, and existing
permissions are never migrated.

After publishing progress, native source freezing copies only the fixed four
packages into the operation's private bootstrap tree. Both the copy and the
original must match the admitted inventory before any acquisition helper runs.
The fixed owned acquisition child loads that frozen canonical
`installer-engine.ps1`; the existing sync owner supplies that native helper,
rather than another downloader. `Ensure-Uv` retains its pinned
archive/hash and existing-tool policy. `New-SignedVenv` prefers a compatible
signed base and otherwise uses its canonical managed-Python fallback.
Foundation bootstrap requests Python 3.12 and a 3.11 minimum signed base for
stdlib TOML support; other adopters retain their 3.10 defaults.

The logical UV returned by canonical acquisition is handed to the construction
SDK's existing physical-executable selector before strict path resolution.
Working WinGet links/junctions are not confused with forbidden linked source
or bootstrap-interpreter inputs; no different UV is substituted from PATH.

Each operation retains its bootstrap venv, downloaded base interpreter and
private cache under `<execution-root>/bootstrap/<operation-id>`. These files
are not removed while completed foundations can depend on them. Prerequisite
and builder trees run under strict native Jobs with bounded deadlines.
Prerequisites and package children never inherit the participant capability;
only the fixed builder receives it, consumes it and checks live custody.
The builder uses the frozen source and rechecks the separately admitted
original before staging and activation. Only verified full-tree settlement
permits an integer outcome. Uncertain cleanup retains an interrupted fence.
A later native caller that obtains free custody records a lost running owner
as interrupted without needing Python, but does not replay its construction.
`Repair-NativeFoundationAfterRestart -Custody <held-object> -Root <root>` is
explicit positive settlement only: it requires a genuinely different native
boot on the same platform and preserves the interrupted outcome. It neither
rebuilds nor executes queued work, and ordinary startup never calls it.

A second caller can reuse only a completed matching operation, its exact
source-qualified current slot and successful retained installed health.
It neither starts another bootstrap nor edits pending request history.
Without that healthy exact selection, any existing queue artifact or selected
foundation requires queue-aware admission. The native owner invokes only
`update_driver.foundation_admission` from the exact retained selected slot,
through its retention launcher, in a strict bounded owned child. This fixed
module consumes a fresh same-root witness, checks installed execution health
and calls the existing `foundation_state.begin` queue reader. It neither
executes a submitted recipe nor implements another SQLite reader. The native
owner retains the original kernel lock across admission, acquisition,
construction, selection and outcome persistence.

A live transaction therefore finishes before native upgrade admission can
acquire custody. Unsettled abandoned work still refuses; a free lock alone
does not settle it. Pending requests and already-started workers remain at the
same execution root, with their pinned old runtime retained, and execute only
after the producer releases custody. An installed foundation lacking this
admission module is an explicit readiness/repair failure, even when its queue
is empty; empty history does not prove that an unaware legacy executor is fenced.
Missing/corrupt selectors and incompatible queues refuse before bootstrap
staging or prerequisites, preserving queue bytes and the healthy selection.
No native branch reads, edits or deletes SQLite.

For an existing queue that predates the first retained foundation, the same
front door additionally accepts `-AdmissionRuntimeRoot <owning-product-runtime-root>`.
The caller supplies its explicitly resolved installed runtime, never an ambient
interpreter or command. This bridge is available only when foundation progress
and artifacts are both absent; it does not repair or bypass an existing broken
foundation. The canonical read-only runtime resolver must select the exact
complete `current-version` slot. Last-known-good/newest fallback, linked paths,
missing retention assets and incomplete slots refuse before acquisition.
The selected runtime runs only the existing fixed `foundation_admission` module,
with the same fresh witness and strict bounded child as a retained foundation.
Installed health, actual witness interoperability and strict progress parsing
are the compatibility boundary, not equality of independently released package
versions. Unsupported installed modules or protocols refuse explicitly.
Admission only reads queue history; pending requests are neither drained nor
replayed, and unsettled effects remain fenced. The product selector is checked
again after admission. Neither this option nor source availability authorizes a
live repair or a later ordinary queue worker.

The producer does not enroll maintenance or enable ordinary first-use
publishers. Native macOS genesis and the remaining first-use integrations
stay explicit, separate boundaries. The single foundation progress snapshot
is not durable ordinary-request history; ordinary publication adapters need
canonical queued request receipts.

### Fixed first-use recipes and command adoption

The additive Python receiver `update_driver.first_use foreground` requires
`--execution-contract copilot-extensions.first-use-execution/1/foreground-finite-v1`.
It runs one fixed owning provision operation through the canonical admission,
input freezer, participant installer and caller-owned process tree, without
starting a detached queue worker. Its pre-admission source-inspection child
also uses the existing caller-owned process API; cancellation there stops
inspection without manufacturing a queue receipt. Stdout retains the ordinary
`{"request_id": "...", "state": "running"}` receipt, stderr retains the completed
request log, and the command returns the actual executor exit status. Busy,
interrupted and uncertain outcomes are not successful installation.

Foreground requests retain the existing `owning-plugin-provision` writer
classification for project/cell authority fencing and native participant
authorization. Their explicit execution-contract arguments distinguish their
lifetime identity from queued provision requests without broadening either
authorization boundary.

Run deadline-sensitive Linux process controls from a Linux-native source
snapshot, retaining its immutable source identity and the canonical runner's
normal limits. A Windows-linked checkout viewed through WSL is not a native
Linux filesystem performance qualification; keep failures from that venue
distinct rather than extending deadlines or classifying them as accepted flakes.

The exact imported receiving generation exposes `first_use.execution_contract()`
with identity `copilot-extensions.first-use-execution`, revision `1`, capability
`foreground-finite-v1`, and scope **`python-provision-only`**. This is a
preexisting-runtime operation, not Python-free construction support. Resolve
and reuse this declaration from the immutable generation selected to execute;
a newer payload or matching package version is not evidence of support. No
per-call discovery subprocess or universal handshake is required.

This provider expansion does **not** change native `first-use.ps1 -Wait`,
`first-use.sh --wait` or legacy Python `submit --wait`: those still use their
documented queued/detached lifetime pending conditional caller migration.
Revision-1 providers retain that legacy form throughout the expansion and
provider-rollback window; no removal is scheduled here. Old providers lacking
the new declaration cannot establish the foreground requirement. Select a
capable provider before invoking the new form, or report the contract gap
before effects; never probe it effectfully and replay `submit` as a fallback.
Required-contract values and unknown CLI options are parsed strictly.

Foreground identity is distinct from legacy background provisioning. Its
request-local owner never joins or drains a peer. A busy peer can finish through
its existing queue owner before a new explicit attempt; this initial receiver
does not implement bounded caller continuation or authoritative replacement.
It adds no service-start acceptance, service rollback, Job escape or
independence claim. Native chain ownership, caller migration, full mixed-version
qualification and the parent installation/replacement gates remain open.

The additive `scripts/first-use.ps1` and `scripts/first-use.sh` front doors
support the owning Agent Vault, Agent Pull Requests, Agent SSH, Agent CodeSpaces,
Agent Logger, Agent Bridge, Agent MCP and Agent Dispatch payloads' existing legacy
**direct `provision`** and **`stamp`** actions. Namespaced installation recipes refuse before
queue or plugin mutation until separately qualified. Vault's cold payload command
and generated primary command use this recipe; the latter delegates to its
selected owning source's runtime gate before taking a provisioning lock
(the existing snapshot pointer for installed payloads).
Vault's legacy session bootstrap also uses the fixed stamp/provision actions.
Explicit installer entry points remain separate, unadopted callers.
Other plugin identities and snapshot-specific recipes remain unsupported rather than being inferred
from an arbitrary command line.

The Linux native client advertises `budget-admission-deadline-v1` for the
optional `--admission-deadline` argument. It forwards the caller's absolute
Linux uptime deadline to native daemon admission without renewing it across
publication/source checks. This bounds the launch handshake, not the
independently owned installation operation; a timeout is not permission to
retire or replay that operation. Budget's hook requires this capability before
using the additive argument. Existing callers retain the default admission
behavior.

Windows Vault provision explicitly hands its verified participant witness and
native re-entry marker to the frozen installer, including client-only recipes.
The installer authenticates that existing owner instead of submitting another
request behind its own execution lock. Stamp and non-Windows recipes do not
receive this native handoff.

MCP's fixed `stamp`/`provision` recipe admits its canonical installed payload
and default legacy root, retaining its actual `init` front rather than assuming
`install`. Admission requires its direct command/module, native runtime gates,
installer lifecycle/CMD catalog and materialized helpers. The existing queue
retains the exact source/project and own context before running frozen inputs;
it supplies no service or force override. Unsupported actions, selected
snapshots, cells/custom roots, managed deployment, no-self/pinned and nested
inputs refuse rather than fall back to another installer.
Provision first invokes the frozen payload's canonical `Ensure-Uv`/`ensure_uv`
helper under the same queue custody, then supplies its selected tool on PATH
to the actual initializer. Acquisition failure stops before init; deferred
stamp does not acquire UV. This avoids the legacy initializer's unavailable-UV
fallthrough without adding another downloader or changing its constructor.
The Windows adapter uses a fixed native command body with path values encoded
as data, preserving plain-text initializer output instead of serializing
PowerShell host/warning records into the queue's forwarded streams.
Windows provision explicitly re-exports its scoped participant witness and
native re-entry marker. The native installer receiver takes its execution-root
address from that bounded witness frame, then authenticates the existing IPC
owner before admission. Missing or invalid custody never becomes a new request
or an ambient execution-root override.
MCP's Windows native lifetime admission retains the setup-owned Python prerequisite;
absence is not permission to download another interpreter or reuse a compiled
fallback. The manual `mcp-recipes` portfolio separates admission, materialized
stamp, cold construction, installed consumers and failed-candidate preservation.
Its contained caller-process-loss case is not production caller-Job escape
proof. MCP's legacy bootstrap now submits these fixed actions and validates
the packaged `mcp-recipes-v1` contract before invocation. Its Windows receiver
batches read-only publication and source queries through the same SDK under
one existing caller-owned adapter; it does not duplicate that lifetime
handshake for each query. Effect-side recipe, source and publication checks
remain intact. This is admission, not a second installer executor or a new
queue. The actual hook retains its 15-second deadline and distinguishes launch
from ordinary acceptance/completion. MCP commands and explicit initializers
are separate adoption boundaries; #10499's production Job-lifetime and
other-plugin migration gates remain open.

CodeSpaces' fixed `stamp`/`provision` prerequisite admits only its canonical
installed payload and default legacy root. It retains its snapshot-default
declaration and bespoke native gates, projects its own context and preserves
the canonical config-derived Connection Owner behavior; no Vault service flags
are supplied. Windows stamping retains its snapshot layout; POSIX legacy
stamping retains its original installed-payload pointer. Its ordinary commands,
bootstrap and explicit installers are not migrated by adding recipe support.
Snapshots, compound actions, cells and custom roots refuse before acquisition
or queue/plugin mutation. The manual `codespaces-recipes` portfolio qualifies
actual materialized installation and installed CLI origin with isolated
disabled config, native enabled/disabled/unknown registration adapters and
caller loss. Adapter observations do not establish live host registration or
serving readiness; no real CodeSpace or connection is needed.

Dispatch's fixed `stamp`/`provision` prerequisite admits only its canonical
installed payload and default legacy root, exact direct command/module and CMD
catalog declarations, native installer lifecycle, and complete canonical
Python/native helpers, including the native installer driver and Windows
scheduling source, UV bootstrap adapters and installer Python-version request.
A declared `action-controls.json` also requires the read-only
action-control helper before acquisition or writes. No service override is added:
`provision` performs the existing full native install on both Windows and Linux,
including coordinator and label-gated supervisor reconciliation. `stamp` defers
construction and native services. Its existing staging owner freezes the complete accepted
source before executing; source/root/project/action and the ordinary result
remain bound to the same request. Foreign execution/routing hints cannot select
another operation, runtime, coordinator or configuration. Snapshot/copy sources,
cells/custom roots, compound actions and nested submissions refuse before
acquisition or queue/plugin writes.
Explicit `AGENT_DISPATCH_INSTALLATION_CONFIG` selectors are outside this fixed
default-root recipe and refuse in every admission front. Accepted requests
clear an unrelated worker's selector; the default installation policy remains
owned by the addressed installation. Supervisor machine routing and the Windows
base-Python override retain the submitter's values, clearing unrelated worker
values when absent on submission. Windows provisioning passes the original
live custody witness through the real native installer driver rather than
submitting a second request.
The Windows first-use owner forwards its completed foundation operation's
recorded UV directory and private managed-Python store. PATH and UV-store/cache values
remain bound to the queued submitter rather than a later worker.
When the addressed installation SDK admits the explicit cold Dispatch contract,
Windows first use also selects the finite native launch path above. It neither
injects a prepared test interpreter nor imports the legacy compiled daemon
adapter. The first-use owner validates the completed foundation's selector,
interpreter and completion marker, then transfers its original instance into
prepared custody before submitting ordinary installation work. The native
launch acknowledgement remains distinct from that ordinary durable receipt.
Installer smoke controls are unsupported by this fixed production recipe:
all admission fronts refuse them, and accepted requests clear unrelated worker
smoke controls before execution rather than reporting a smoke-only success.
The manual [`dispatch-recipes` portfolio](docs/dispatch-recipes.md) qualifies real cold construction and
installed module/distribution/help consumers, original caller Job/group loss,
and synthetic isolated task/unit effects. Windows original-caller survival uses
the existing explicit native-lifetime owner and its daemon lease, cleanup and
negative controls, not an ordinary contained caller Job. The Windows source-only health/deploy
protocol is adapted before acceptance, never after immutable completion;
it does not prove live coordinator serving. Ordinary command/bootstrap
publishers, selected snapshots, explicit installers, scoped publication,
serving, deployment and rollout remain separate, unadopted surfaces.

Bridge's fixed `stamp`/`provision`/`install` recipes admit its canonical
installed payload and default legacy root, required direct command/module
declaration and native runtime gates. Its canonical Python engine helpers
provide the existing complete-input freezer. Both materialized native engine
files are also required before acquisition or queue writes. Bridge's native
installers still own construction, immutable completion/activation, publication and service
lifecycle. Linux admission also requires the owning installer's `xargs` content
fingerprinting and `seq` service-loop tools before acquisition or queue writes.
The queue supplies no service override: Windows cold provision
performs the full native install, whereas prepared-runtime provision only
reconciles the task (including its explicit never-ran S4U repair). POSIX
provision preserves its install path and healthy immutable reuse. An unattended
Windows repair that needs elevation refuses before UAC or task mutation;
interactive explicit repair retains its existing elevation flow.
The fixed `install` action preserves the owning installer's content-qualified
construction/publication/start path, including its healthy no-rebuild/no-restart
return and immutable same-version content-mismatch refusal. It is distinct from
`provision` in request identity/coalescing, including on POSIX where both map
to the same native action. Windows prepared provision remains task-only;
bootstrap drift still requires separate publisher adoption of `install`.
The manual `bridge-recipes` portfolio exercises actual materialized payloads,
Python-free callers, caller Job/group loss, coalescing and installed safe CLI
consumers. Registration/start effects use isolated adapters, whose synthetic
health replies prove adapter control flow, not actual serving or deployment.
Only `provision` additionally admits the exact source-qualified selected legacy
snapshot. Its canonical provenance must describe the current `payload-dir` and
`stamped-version`; its full immutable runtime-source identity and assembly are
validated before durable queue acceptance and rechecked around complete-input
freezing. Source-qualified native stamp captures that canonical provenance with
the shared legacy snapshot publisher before publishing selection redirects;
ordinary unreceipted stamping is unchanged.
The native Python-free admission checks the ordinary source declaration
and canonical selection before acquisition; launch acknowledgement is not
durable request acceptance. A changed accepted snapshot records an explicit,
settled nonzero refusal before any installer starts, without switching sources.
`stamp`, `install` and bootstrap publication remain canonical-installed-only.
Unreceipted copies, cells, custom roots and compound actions still refuse.
The manual `bridge-snapshots` portfolio exercises canonical source preparation,
actual stamp/selected-source provision, caller loss, same-package source
generations, installed consumers and failed-candidate preservation on Windows
and Linux. Its registration/start adapters are synthetic, not serving proof.
Bridge's ordinary legacy primary and payload commands submit the fixed single
`provision` action through the packaged native first-use client and wait as
observers. The `bridge-first-use-v1` dispatcher and `bridge-command-v1` client
markers distinguish support independently of package versions. Generated
primary commands retain exact source-qualified snapshot selection; ordinary
unreceipted compatibility retains its exact publisher instead, without
discovering another payload. Missing or older dispatchers cannot execute an
old direct-installer path. A qualified read-only resolver may still serve a
healthy source-independent runtime.

Healthy dispatch precedes publication admission and cold-only controls.
Managed, no-self-provision, pinned, nested, unavailable/skewed support and
unsupported cold cell/custom-root requests refuse before acquisition, queue
or plugin writes. Cold commands own no outer provision lock, reaper, private
status or direct installer fallback. Historical records are left untouched.
The documented `::agent-provisioning::` stderr cue references the canonical
execution root, without promising an installation ETA. Native acknowledgement
and driver progress remain distinct from an ordinary committed receipt/result;
successful completion is followed by source-aware runtime resolution.

The explicit `bridge-commands` native portfolio qualifies actual command
publication and installed consumers separately from synthetic transport
probes. Construction uses isolated registration/start/health adapters, never
live host registrations or a Bridge session. Explicit installers, cold
cells/custom roots, compound actions, macOS, rollout and remote sessions remain
outside this adoption; canonical-installed-only bootstrap `install` is unchanged.

Logger's fixed prerequisite admits its canonical installed payload at the
default legacy root. It preserves the six declared command/module pairs,
required context and native runtime gates without a top-level command/module
or provision-mode declaration. The fixed adapter supplies no service flags:
native `provision` constructs the package/runtime and deployment manifest,
whereas Logger's additional fixed `install` action retains its native sync/prune
task or timer reconciliation. Only Logger and Bridge admit fixed `install`,
each retaining its own native semantics; other plugins refuse it. The action
is distinct from `provision` in request identity/coalescing. No new service
option, queue or execution owner is introduced. Fatal native registration
errors remain nonzero durable results; Windows' existing access-denied warning
retains its successful process exit and unchanged task, not a claim of
successful registration.
Logger's fixed adapter holds its existing native command lifecycle against the
admitted canonical source while executing frozen inputs. Lifecycle helpers are
required; a per-request staging path never becomes the source reservation's
identity. Stamp retains deferred-runtime admission.
The manual `logger-recipes` portfolio exercises native stamp/construction,
safe installed help consumers, source independence, failed-candidate selection,
Python-free caller loss/concurrency and no-write controls. It also executes
the actual materialized `install` action behind isolated ScheduledTasks and
`systemctl` adapters, inspecting registration/reuse/reconciliation and fatal
or tolerated registration outcomes without starting a periodic worker. No
personal sessions are processed. Adding these recipes does not migrate Logger's
command or explicit installer publishers, admit cells/custom roots, enroll a
periodic worker or authorize host rollout.

Logger additionally admits its exact selected legacy snapshot for **provision
only**. The existing provenance/publication/staged-origin readers require the
canonical receipt, selected `payload-dir` and `stamped-version`, exact source
identity, default legacy root and complete retained input graph. Admission is
rechecked before execution and after freezing. An unavailable, reselected or
changed accepted Logger snapshot records a logged, settled nonzero result
before starting an installer; no source is substituted and queue history is
retained. Canonical package inspection validates metadata table shapes for
every local dependency, so malformed source metadata is a typed refusal rather
than an accidental field-access failure. Uncertain execution/custody failures
still interrupt normally.
The fixed native lifecycle is reserved against the queued snapshot, not its
frozen staging path. Repeated provision retains the healthy generation and
canonical command owner. The explicit manual `logger-recipes` portfolio covers
actual stamp-to-snapshot provision, installed six-command help/version consumers,
failed-candidate preservation, Python-free concurrency/caller loss and early
refusals. Snapshot `stamp`, `install` and bootstrap remain unsupported; their
canonical-installed-source boundary is unchanged.

Logger's legacy primary and five auxiliary compatibility commands now
delegate cold invocation to their exact selected snapshot's qualified payload
dispatcher. Its six payload command targets submit the existing single
service-less `provision` request through the packaged native client and wait
as observers; command arguments are never installer argv. The
`logger-first-use-v1` dispatcher and `logger-command-v1` client markers expose
actual support independently of package versions. Missing/older support refuses
explicitly, with no foreground installer, arbitrary installed-payload fallback,
outer provisioning lock or status writer. An older selected dispatcher can
still serve a verified healthy auxiliary invocation without gaining cold
publication authority.

Healthy runtime dispatch remains before publication and retains selected
installation context and module argument/exit forwarding. Cold custom roots/
cells, pinned/no-self/nested requests and managed publication retain explicit
refusal before acquisition/queue/plugin writes. The manual `logger-commands`
portfolio exercises actual primary, Windows `.cmd`, payload and auxiliary
commands, caller loss/concurrency, selected-source independence, safe installed
consumers and isolated service effects. This command adoption neither widens
bootstrap `install` nor adopts explicit installer entry points, compound
actions, live periodic workers, cold custom roots/cells, macOS or rollout.

Logger's legacy session bootstrap now submits `stamp` for a missing deployment
manifest and `install` for runtime drift through its canonically packaged
foundation. Both paths admit without Python on the caller PATH. The native
`logger-install-v1` capability marker distinguishes this contract from the
older stamp-only helpers. It preserves the originating project and the same
canonical lifecycle source while the Driver executes frozen inputs. The hook
has no second lock, PID/age reaper or direct installer fallback. Its bounded
launch acknowledgement is not durable request acceptance; inspect the ordinary
receipt/result for installation completion. The independent cold-store provider
and exact-session guidance hooks keep their own deadlines and payload identity.
The manual `logger-bootstrap` portfolio exercises actual native hooks, caller
loss/concurrency, drift registration behind isolated adapters, failed candidates
and source-independent commands. It does not qualify a live periodic worker,
selected-snapshot recipes, explicit publishers, cells/custom roots or rollout.

Pull Requests' legacy cold payload and generated primary commands use the same
fixed recipe before outer provisioning locks or cold resolver writes. The
primary delegates to its exact selected snapshot's versioned dispatcher;
missing/older dispatchers and custom roots refuse without a foreground fallback.
Healthy commands retain their existing runtime path without touching the queue.
Cold namespaced commands refuse before activation or provisioning until that
recipe is qualified. Its legacy session bootstrap uses the same fixed
stamp/provision actions; explicit installer publishers remain separate.
The recipe uses the
same canonical queue and frozen-input owner, projects its own context instead of
Vault's, and clears legacy shell action/force/root hints before invoking the
fixed native action. Its no-self-provision control retains presence semantics.
Its installer has no service-selection option: client-only requests refuse
before queue or plugin writes rather than passing Vault's `NoService` flag.
The canonical installer-engine sync owner supplies its input freezer; the
existing native installer remains the executor and publication authority.
This recipe requires the default legacy root and either its canonical installed
payload or its exact selected legacy snapshot. Snapshot admission uses the
existing snapshot-provenance reader, including the ordinary receipt, snapshot
identity, `payload-dir`, `stamped-version` and canonical source fingerprint.
It revalidates live publication policy and selection before queue acceptance
and again under execution custody; changing selection never silently replaces
the accepted snapshot with a newer installed payload.
Native restamping omits the old legacy snapshot sidecar from its private
candidate and publishes fresh provenance for the new selection through the
existing publisher. Version-2 source receipts therefore remain valid inputs
without being mistaken for the candidate's version-1 receipt; the selected
source's bytes are not rewritten.
It freezes beneath that installation's existing `.install-stage` layout under
the same outer queue custody. Arbitrary copied/out-of-layout directory payloads or custom-root
recipes refuse before acquisition or queue/plugin writes. The native mode
reader retains its canonical installed/selected-snapshot origin and staging-location checks,
then verifies the copied source bytes. A canonical frozen tree may omit
generated artifacts and empty directories, but may not omit or alter an
admitted file or add a cached/extraneous file. Complete legacy staging retains
its existing whole-tree check; ordinary payloads cannot borrow an installed
source's identity by setting staging hints.
The Windows reader invokes its native helper with
typed in-process parameters, preserving JSON probe bytes rather than passing
them through another PowerShell command-line parser.

SSH's fixed service-less `stamp`/`provision` recipe retains
SSH's existing snapshot-default manifest and bespoke `runtime-gate` dispatchers;
it does not rewrite that declaration into Pull Requests' direct-dispatch model.
Admission requires SSH's exact module, legacy root, payload-root environment and
native dispatcher declaration and default legacy installation. The source is
its canonical installed payload or exact selected legacy snapshot. Snapshot
admission uses the existing provenance reader, selected payload/version markers
and staged-origin validation; it never replaces unavailable retained source
with today's installed payload. Missing, malformed, unselected or substituted
receipts and ordinary copied sources refuse before acquisition or queue writes.
Legacy restamping omits the old receipt from its private candidate and writes
the candidate's own canonical snapshot identity without modifying the source.
Cells and custom roots remain unsupported here. The bootstrap independently
retains its canonical-installed-source publication boundary. Network-backed
retained-source qualification under #5379 remains separate.
The recipe projects SSH's own context, keeps value-based no-self-provision
semantics (an empty value does not disable it), refuses pinned and client-only
requests, and removes ambient action/dry-run/payload/validated hints before
invoking the fixed native action. Frozen inputs use SSH's existing
`.install-stage/<request-id>-<live-executor-pid>/agent-ssh` location, preserving
the native installer's staging reaper and transaction lock. It does not pass
Vault service flags, force an update, create a profile or perform remote SSH work.

SSH's generated legacy primary and payload cold commands use the fixed
`stamp-provision` selection under the `ssh-command-v1` native contract. One
ordinary request retains custody across the canonical stamp, exact selected
snapshot validation/freezing and canonical provision. The accepted source graph
must match that snapshot, except the three canonical top-level snapshot sidecars
and intentionally omitted top-level tests; the observer never submits the second half, so caller
loss during foundation construction or stamping cannot strand a stamp-only
operation. This finite SSH-only composition is not an arbitrary installer action
or a new queue/executor. A primary delegates to its own selected snapshot's
tagged dispatcher, never an unrelated installed payload. Healthy dispatch keeps
its arguments and exit status. Cold refusal precedes trace/status/root/outer-lock
writes; no-self-provision, pinned, nested, managed, missing/skewed support and
unsupported custom-root/cell publication never fall back to foreground execution.
Explicit installers and the network-backed #5379 acceptance remain separate.

Both native clients take the execution root, owning payload, addressed runtime
root and originating project. Before creating driver state, they honor the
plugin's no-self-provision/pinned-read controls, validate normalized absolute
unlinked paths including the execution root, check the complete fixed recipe
(with `install` retained as the omitted-installer default),
and ask its existing native installation helper for publication permission
and source provenance. They neither create an installation cell nor adopt
management purpose. Managed, malformed, mismatched and unsupported evidence
refuses before prerequisite acquisition or plugin writes.
An existing installation participant cannot submit another first-use request,
even to another root. Both native and Python admission refuse nested evidence
before state creation rather than queuing behind the caller's own custody.
This is an explicit unsupported outcome, not a second owner or inline retry.
The optional Windows `-ServiceMode client-only`, Linux `--client-only` and
Python `client_only=True` select only Vault's canonical installer's existing
`-NoService`/`--no-service` option. This boolean participates in durable request
and runner identity; ordinary service-enabled behavior is still the default.
No arbitrary installer options are accepted.
Windows `-InstallerAction stamp`, Linux `--installer-action stamp` and Python
`installer_action="stamp"` select only the owning plugin's existing canonical stamping
action. This selection is distinct durable request identity; equivalent pending
stamps coalesce without absorbing a provision request. The default provision
identity is unchanged. A stamp retains source/publication and no-self-provision/
pinned-read admission, but does not build or select a plugin venv or register a
service; constructing the independent driver foundation is separate. Combining
stamp with client-only selection refuses before state creation. The recipe does
not authorize arbitrary lifecycle actions or adopt explicit installer callers.
The optional Windows `-Wait` and Linux `--wait` keep the launching client as an
observer of its independently launched finite supervisor and relay its diagnostics
and exit status. Waiting emits the same positive supervisor acknowledgement on
stderr, so diagnostics can identify and observe that exact owner even if the
caller disappears; this still does not certify ordinary queue acceptance.
They do not move installation into the caller. Launch-only
acknowledgement remains the default for existing native clients.
On Windows, acknowledgement `log` remains the receipt stream;
`diagnostic_log` names a separate root-owned stdout/stderr file. Native
bootstrap failures use inherited stderr rather than reopening that writable
handle. `-Wait` relays both logs without changing ordinary receipt semantics.

Vault's bootstrap first reads its existing deployment/version/selected-runtime
markers. A healthy runtime, selected cell or active bootstrap killswitch stays
read-only without requiring driver support. No-self-provision and pinned reads
return an explicit deferred no-op; nested ownership refuses. Otherwise the hook
normalizes runtime routing through the same helper as command dispatch, checks
the packaged `vault-stamp-v1` lifecycle contract and launches the fixed action
through the native client. A stale `reconcile.lock` is neither modified nor
used to kill another process. Its stdout remains only `{}`; stderr carries the
launch acknowledgement and root-owned diagnostic location, never a durable
acceptance claim. First stamping and drift retain their session-bound triggers;
no recurring worker or schedule is added. Global command availability follows
queued stamp completion, while the payload-local command can be used directly.
The POSIX hook preserves its existing metadata-Python/no-Python no-op boundary;
only actual native first-use commands claim Python-free genesis. Stock legacy
Bash/macOS cold bootstrap explicitly refuses. Other session hook behavior and
the independent guidance writer remain unchanged.

Pull Requests' legacy session bootstrap follows that same launch-only and
read-only/no-op contract, without Vault's runtime-routing normalization or
service options. Both first stamping and drift provisioning retain the exact
originating project, default legacy root and admitted source under the same
foundation and ordinary queue. It preserves no-self-provision presence
semantics, validates the existing lifecycle capability and never retains the
old age/PID reconcile owner. Global command availability follows the queued
stamp rather than hook return. Its native admission wrapper still owns the
single empty JSON response, and the guidance hook remains independent.

Vault declares this library through the existing canonical `uv` source and
release materializer. Its self-contained payload carries the fixed four-sibling
foundation closure under `libs/`, including the canonical acquisition helpers.
No installed sibling plugin, Manager, PATH Python or alternate downloader is
required. Commands use the default per-user execution root, not a plugin-specific
queue. Healthy runtime dispatch bypasses foundation work. Missing packaged
support, pinned/no-self-provision calls, nested ownership and unsupported cold
namespaced/platform paths never fall back to foreground installation.

The canonical native daemon helper launches one finite, caller-independent
supervisor. **Its launch acknowledgement and diagnostic log are not request
acceptance.** The supervisor repeats the admission, constructs or reuses the
foundation through its existing producer, and invokes only the selected
foundation's exact Python and retention launcher. There is no PATH Python,
sibling runtime, Manager dependency, foreground installation fallback, second
queue or resident scheduler. A missing/incompatible selected module refuses
explicitly. The supervisor never performs plugin installation itself.

`update_driver.first_use` then checks the fixed manifest recipe, complete
materialized package closure and the owning payload's canonical source and
installation/publication readers. Raw development inputs with external local
dependencies refuse; the existing materialization owner must supply the
self-contained payload. Its canonical full-input fingerprint, source identity,
runtime root, originating project and selected installation generations become
the existing `RequestSpec` identity. This fully fingerprinted adapter opts into
sharing equivalent pending or running requests, including their canonical
nonzero result. A changed input fingerprint, context, installation or action
remains a separate request.
The trusted runner is reconstructed internally as that foundation's retained
module, never a caller-supplied executable, installer name or argument recipe.
Windows admission is already in stock PowerShell 5.1 and invokes the same
canonical read-only installation helper in-process, with explicit named source,
root and project arguments. This avoids redundant interpreter startups while
preserving both publication and provenance checks within the hook deadline.

The `budget-install-v1` capability adds Budget's existing **V1** single-command
declaration without changing its command ABI or pretending it has a V2 runtime
gate. Its fixed `stamp`, `provision` and `install` actions require the canonical
installed payload, default legacy root, UV launcher, complete self-contained
inputs and the same publication/provenance checks. Mixed V2 declarations,
custom roots and compound stamp/provision requests refuse before foundation
acquisition. Accepted work retains the request's credential-free UV storage
and offline/cache selection rather than inheriting another worker starter's
settings. The existing queue, full-input copier and native installer own
execution; no Budget-specific daemon or arbitrary installer command is added.
This is provider support for consumer migration, not a claim that Budget's
session bootstrap already uses it.

After `enqueue` commits, the existing queue's ID/state JSON is the **durable
ordinary-request receipt**. It appears in the supervisor log even if worker
launch subsequently fails. The finite worker and waiter are the existing
`ensure_worker`/`wait` path. Waiting only observes the queue, streams its log and
returns its canonical integer outcome; it does not install or retry inline.
Loss before receipt is not falsely reported as accepted work; native foundation
progress and the finite supervisor's diagnostics retain their separate meanings.

The queue-owned execution consumes a fresh same-root participant and execution
scope, rechecks the complete accepted source and selected installation, and uses
the canonical engine's complete-input copier under that custody. It verifies
the frozen hash and original admission again before invoking only the frozen
owning native installer's accepted fixed provision or stamp action and addressed root.
The trusted adapter sets the existing staging-origin fields only after this
authenticated copy; unrelated ambient staging hints are discarded. Frozen inputs
remain under `<execution-root>/provision-inputs/<request-id>` because published
runtime/source metadata may retain those paths. No new source-selection policy
or package construction mechanism is introduced.
The owned native installer receives the executing retained interpreter's
directory on its process-local PATH. It can therefore use its existing Python
and prerequisite selectors even when the original caller had no Python. No
user PATH, registry, source or alternate runtime is enrolled by that handoff.
The existing canonical process owner encloses that
entire native tree, including staging, construction and integration. Installer
staging, dependency policy, per-generation ownership and publication safeguards
are not replaced. Native descendants do not inherit the queue witness or a
foreign lifecycle ticket. Saved credential-free routing context is restored
before product startup, including clearing keys absent on acceptance.
Downgrade permission (`AGENT_VAULT_ALLOW_DOWNGRADE`) belongs to that saved
request context, never to whichever caller happens to launch the shared worker.
Source or policy changes during queue delay refuse before installer entry and
leave the existing conservative interrupted fence, not a success-shaped result.

The manual `foundation` portfolio additionally runs a Python-free cold handoff
on Windows and Linux, destroys the original caller's cleanup boundary during
foundation acquisition, then proves the actual queued native invocation,
ordinary request receipt and nonzero final status. That controlled native
product fixture qualifies the handoff, **not** a real Vault deployment,
production publisher adoption, maintenance enrollment, macOS or host rollout.
The same opt-in portfolio exercises the actual canonically materialized Vault
payload, native installer, installed CLI and completion marker in explicit
canonical client-only mode with all user/configuration/cache roots private. It checks
source-independent healthy dispatch without another queue request; it is not a
service deployment or production publisher adoption test. Vault carries the
canonical Python installer helpers for admitted-input inspection/freezing,
through the existing installer-engine sync owner, not a bespoke copier.
Before building Vault, that same actual-installer case submits a cold stamp
through the native supervisor, requires a successful ordinary queue result and
the canonical primary/payload pointer, and proves no Vault venv, current-runtime
selection or service artifact was created. Subsequent provisioning stays a
separate request under the same authority.
Pull Requests' corresponding actual-installer case uses its service-less
canonical contract: cold stamp, provision from that exact retained snapshot
with the installed payload unavailable, failed candidate preserving the
healthy selection, and installed CLI/module origin after both source trees
are removed. The caller-loss fixture runs with each fixed identity.
The manual `ssh-recipes` portfolio separately exercises SSH's actual materialized
stamp and selected-snapshot service-less installation with the installed payload
unavailable, failed-snapshot candidate selection preservation and
installed CLI/module origins after source removal on Windows and Linux. Its
Python-free caller-loss fixture verifies native custody and the ordinary
nonzero result. These are recipe prerequisites, not ordinary SSH command publisher,
network-backed #5379, namespaced, macOS or operator-host rollout acceptance.
The hosted-only actual bootstrap case additionally enforces the declared hook
deadline and output shape, closes its caller Job/group during cold construction,
and verifies the same stamp operation/result survives. It then qualifies real
drift provisioning with default service effects, normalized foreign routing,
exact originating project and healthy hooks that submit no new work. Canonical
uninstall and owned-supervisor settlement enclose that disposable service lane;
it does not authorize operator-host enrollment.

The manual `pull-requests-bootstrap` portfolio qualifies the actual materialized
Pull Requests admission wrapper and legacy hook on Windows and Linux. It
enforces the declared 15-second hook deadline and `{}` response, pins and joins
the launch-acknowledged supervisor across caller Job/group loss, and requires
complete ordinary receipts before observing the strict queue. Cold stamp,
initial provisioning and real version drift retain exact source/root/project
and separate request results. Actual managed/no-self/pinned/nested/skew refusals
preserve installation and source bytes without creating a queue. Healthy
hook/CLI re-entry adds no requests or completion changes. This isolated native
qualification is not host rollout or adoption of explicit installers/cells.

The manual `ssh-bootstrap` portfolio qualifies SSH's actual direct session hook
against its unchanged 15-second deadline on native Windows and Linux. The
packaged foundation comes through the existing source materializer. First
stamp is Python-free; drift retains the hook's metadata-reader prerequisite
and exact deployment-manifest source rather than choosing today's payload.
The bootstrap refuses snapshot/copy publishers even though the fixed recipe
supports selected snapshots. Native admission also refuses publication
policy, nested custody and helper skew before creating the execution root.
Caller Job/group loss does not cancel the ordinary queued action. Complete
receipts/results, installed CLI/distribution/module origin and healthy reentry
are verified separately from the output-free hook launch acknowledgement.
Initial runtime preparation uses the already-qualified fixed recipe, not SSH's
unadopted primary command. Explicit installers, command publishers, custom roots,
cells and retained-source #5379 remain separate.

Worker queue-startup acknowledgement is not an execution/completion claim.
A worker failing before queue startup records a visible pending launch error;
accepted requests are retained for a later supported launch, not silently
dropped. A worker killed after startup but before claiming work can leave
pending requests; callers passing the returned worker handle to `wait` receive
an explicit failure after free-custody confirmation, even with no wait timeout.
Other diagnostic observers can use a bounded timeout and inspect `worker.log`.
There is no resident monitor to invent an execution outcome.

CodeSpaces' legacy session bootstrap also uses the fixed canonical-installed
`stamp`/`provision` actions above. Its foundation is packaged through the
existing canonical dependency materializer, not discovered in Manager or a
sibling plugin. The 15-second hook emits only `{}` and identifies the bounded
native supervisor in diagnostics; ordinary request receipts and durable final
results remain distinct. First stamp can start without Python, while POSIX
drift detection retains its metadata-reader prerequisite. Drift selects the
hook's own installed payload, not SSH's manifest-source behavior. Native
publication/context controls and own config-derived service semantics remain
unchanged; there is no outer age/PID owner or foreground fallback.
The manual `codespaces-bootstrap` portfolio exercises real materialized cold
stamp, overlapping cold supervisors, caller Job/group loss, version drift,
failed-candidate selection preservation, healthy no-op and source-independent
installed consumers on Windows/Linux. Isolated adopted disabled-Owner
configuration and native registration adapters do not qualify live host
registration or serving behavior. Independent provider/guidance hooks remain
available after bootstrap refusal. Command publishers, selected snapshots,
explicit installers, cells/custom roots and #6909 qualification remain separate.

Ordinary contained-test suppression in `agent_procutil` remains unchanged. Core
synthetic/native-process fixtures never run a real updater or touch live homes.
They demonstrate the shared queue, not a complete installation migration or
authorized live rollout.

## Validation

From the repository root, the bounded native runner selects this library:

```text
python tools/run-plugin-tests.py update-driver --test-file tests/test_core.py --test-file tests/test_process.py --test-file tests/test_recovery.py --test-file tests/test_participant_transport.py
python -m ruff check --select F,E9 libs/update-driver
```

The fixture products have no installer/network behavior. Separate processes
exercise concurrent enqueue, serialized real transaction effects, output
before completion, canonical failure status, caller exit, worker death, and
the last-empty-scan/lock-release wakeup race. Recovery tests read the actual
native boot UUID repeatedly for stability and use synthetic old/new admission
identities for settlement/refusal; **the host was not rebooted**.

The opt-in Windows production-lifetime lane is separately bounded:

```powershell
$env:UPDATE_DRIVER_NATIVE_LIFETIME='1'
python tools\run-plugin-tests.py update-driver --test-file tests\test_native_lifetime.py --test-timeout 90 --timeout 240
```

Only that lane's isolated submitter removes contained-test suppression for its
production branch. It uses a real windowless caller in a strict kill-on-close
Job, forces canonical broker escape, pins the returned actual worker handle
before Job closure, and retains bounded caller-owned cleanup. Two production
transactions survive actual submitting-Job closure and produce durable
canonical exit status 7 afterward; two contained-worker controls and ordinary
bounded children die with that Job. The canonical procutil window observer
asserts zero new visible consoles or foreground transitions across the cycles.
No scheduler, service, live installer, or home-state update is involved.
Linux guardian behavior is reused; macOS uses the canonical helper's native
kqueue parent-death observation, unreaped-child custody and libproc group census.
Synthetic ABI and dispatch tests cover its construction and refusal paths;
macOS-only native lifetime tests remain separately runnable. This change's
recorded production-lifetime execution is Windows, not a Linux/macOS native
lifetime or real-reboot qualification claim.

Real foundation construction is a separate opt-in lane:

```powershell
$env:UPDATE_DRIVER_FOUNDATION_BUILD='1'
python tools\run-plugin-tests.py update-driver --test-file tests/test_foundation_build_process.py --test-timeout 300 --timeout 360
```

It requires uv and an available seasoned build backend, uses a fresh isolated
cache/root, constructs twice to check unchanged completion bytes, rejects an
unhealthy changed-source candidate without selecting it, removes the input
source and exercises installed health and the retained finite worker.
It never installs the host foundation or provisions a plugin. A preinstalled
test interpreter is not Python-free genesis evidence. The manual `foundation`
portfolio of `installation-context-full.yml` runs this bounded lane on fresh
Windows and Ubuntu runners without adding native/network work to required
unit-only PR CI.

Python-free Windows genesis has its own explicit opt-in:

```powershell
$env:UPDATE_DRIVER_NATIVE_FOUNDATION_GENESIS='1'
python tools\run-plugin-tests.py update-driver --test-file tests/test_foundation_genesis_process.py --test-timeout 600 --timeout 780
```

This lane performs real network acquisition and immutable construction in a
fresh private root, with no Python/py/uv command available to the native
submitter. It forces a private managed interpreter/cache instead of borrowing
the orchestrator's registry-installed Python. The originating caller and its
Job are closed during admitted construction; a second cold caller converges
on the same operation. Assertions cover one bootstrap, exact selected source,
installed health, retained source-independent queued execution and no visible
console/focus transitions. Only this isolated opt-in removes contained-test
suppression for its native producer; all returned native handles retain bounded
cleanup. The manual Windows foundation portfolio runs it; ordinary scheduled
and required unit-only CI do not.

`test_foundation_producer_process.py` instead replaces only the inner helpers
in a copied fixture source. It qualifies native orchestration, pre-acquisition
progress, exact status and owned-builder death without downloads; it is not
evidence of actual cold construction.
