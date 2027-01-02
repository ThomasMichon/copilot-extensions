# agent-procutil

Shared **Windows-headless / detached / bounded-owned** process primitives for
Copilot CLI plugins. One vendored helper keeps launch flags and finite child
containment consistent instead of reimplementing them in each consumer.

`managed_python.resolve_runtime_python(expected_python, uv=...)` is the
Python-language counterpart of the native prepared-runtime UV selectors.
The application selects its completed generation first; one caller-owned,
ten-second offline UV lookup must return that exact environment. Omit `uv`
to discover UV on PATH, or supply an absolute executable without fallback.
Interpreter/project overrides are isolated from the lookup, while configured
UV storage is retained. Missing preparation, a failed lookup or a different
environment refuses before the application starts; this helper never installs,
downloads, activates or repairs anything. Timeout/cleanup errors retain the
existing finite process owner's custody and are not retried. The caller still
owns application argv, windowless mapping, stdio and lifetime.

`command_pipe.CommandPipe` adds a continuous binary stdin owner for the optional
consumer-telemetry command route. It reuses atomic Windows caller-owned Job
creation or the Linux private-session guardian and parent-lifetime pipe.
Its producer-facing owner is an existing telemetry buffer, not a per-record
process or a pipe-writer thread. Nonblocking writes have one aggregate record
deadline; close retains exact custody until whole-tree settlement is confirmed.
Unsupported pipe/custody primitives refuse optional export before writing data.
Windows callers can omit child scope-name environment publication while keeping
the native Job and inherited-handle restrictions. Existing launches retain their
default publication and behavior.

`spawn_sync_in_kill_on_close_job(..., require_job=True, allow_breakaway=False,
on_suspended=callback)` optionally calls an in-process creation owner with the
original Windows `Popen`, after required Job assignment and before resume.
The finite callback returns `None`; it may use the retained creation handle
but must not resume, replace or launch a child. This is separate from scoped
observer admission. Refusal confirms owned Job/child settlement before raising;
uncertain cleanup retains both on `OwnedCleanupError`. Unsupported custody
refuses before creation. Omission preserves existing behavior and does not
enable caller enrollment or an additional supervisor.

`run_caller_owned` may borrow native `stdin_stream` and, with `capture=False`,
`stdout_stream` file objects. Supply unbuffered binary streams
(`open(..., buffering=0)`) or explicit native-descriptor adapters. Python
buffered and text streams are refused before launch: duplicating their file
descriptor cannot transfer unread input or pending output from their buffers.
The primitive does not read or flush those buffers in the caller.
The target's input reads and output writes then
remain inside the same finite Job/process-group lifetime, including blocked
pipes. The caller retains its streams; the primitive closes only its duplicated
descriptors. Supplied text/byte input cannot be combined with borrowed stdin.
Borrowed stdout has no captured result or capture-byte quota: the trusted
producer must enforce its own response/encoding bound before writing. Its
physical write still shares the absolute execution/cleanup budget.
On Windows, an explicitly borrowed console stream keeps the caller's existing
attached console; it does not allocate or hide a new console. File and pipe
streams retain the no-window creation path. Both paths acquire the same
creation-time Job and finite cleanup owner.
The POSIX guardian keeps these descriptors separate from its private framing
and lifetime pipe; neither is application input. Ordinary captured calls and
their stream limits are unchanged.
On POSIX, the private request carries either the supplied environment (which
may be empty) or a snapshot of the caller's environment. The native child
receives it instead of inheriting changes made by the guardian's Python startup.

On Linux, `spawn_daemon` also separates a durable resident from its launching
systemd unit's cleanup cgroup. It uses an independently named transient user
scope, without a new restart policy or persistent service definition.
Scope admission precedes execution and retains the launched PID, cwd, environment,
literal argv and log descriptors. Missing or unsupported native admission does
not fall back to the caller's lifetime; callers still own readiness checks.
`breakaway=False` and contained test mode retain caller ownership.
Non-systemd POSIX launches retain their existing session-based behavior.
Host-visible cgroup ancestors of the current PID namespace's PID 1 are not
caller-local units; units nested below that boundary still require admission.
This changes future launches, not existing residents' native ownership.

Daemon-launch exceptions keep their original types. Definitely-before-creation
failures, including validation and log acquisition, carry `process_created=False`,
`cleanup_confirmed=True` and `admission_sent=False`. Positively refused native
creation receives the same attribution. Once creation may have happened,
absence of these fields is unknown, never proof that no child exists; existing
`DaemonSpawnError` custody and cleanup evidence still apply. A caller may settle
its own launch intent from explicit producer evidence, not from an exception's
class or message.

For a source-only caller that will remove its acquisition checkout,
`spawn_daemon(..., python_bootstrap_root=<retained-src>)` binds leased Python
admission to that retained `agent_procutil` package before loading the daemon
entrypoint. The caller must retain the complete source closure for the worker's
lifetime. Omission keeps the launcher's package; this option changes neither
native containment nor leases and does not add a production admission wrapper.

An explicit `stdio_fds=(stdin_fd, stdout_fd, stderr_fd)` retains an existing
caller-owned stdio channel while using the same native daemon admission,
Job-escape verification and instance lease. All three must be open, nonnegative
file descriptors; pipe-creation sentinels and a simultaneous `stderr_log_path`
are refused. The descriptors remain borrowed: the caller keeps its copies and
their inheritance flags, while native process creation supplies the child's
standard handles. `log_path` still receives separate startup diagnostics, never
protocol output. Omission retains DEVNULL stdin and the existing log routing.
This option neither creates a relay nor establishes an originating-session
lifetime; the application must own that boundary explicitly.

The explicit Linux user-systemd fixture is
`tests/systemd_daemon_fixture.py qualify <fresh-private-directory>`.
It uses finite caller units and a renewable test-instance lease to prove
resident survival after caller retirement, bounded-control termination and exact
fixture cleanup. It refuses contained mode; ordinary isolated unit tests never
escape their runner to exercise this native lane.

`agent_procutil.streaming.SyncProcessOutput` drains synchronous stdout/stderr
in byte chunks, including output without newlines. Its optional inactivity
window renews only on newly read bytes, acknowledged native relay writes or
an explicitly supplied `activity_observer` reporting new completed work;
an explicitly supplied absolute cap
remains absolute. Optional `startup_timeout` applies only before the first
captured byte or positive activity observation; it never lengthens subsequent
quiet windows. The optional observer must return a strict Boolean and its
failures propagate through the same caller-owned retirement boundary.
`agent_procutil.job_activity.JobWriteActivity` samples completed write bytes
from an already-held Windows Job, including exited members. Only strict growth
renews inactivity; reads, CPU time and unchanged counts do not. Missing or closed
custody, native query errors, malformed accounting and decreasing counters fail
explicitly. It creates no process, thread, Job or filesystem watcher. Activity is
not content validation, publication evidence or a service-health result.
The caller still owns launch, cancellation and tree retirement,
and must retire writers before `finish()` after an error. Relay-only callers
can disable retained capture. `output_fds` uses finite, strictly contained
byte relays, bounded queues and cancellable input writers; an undrained borrowed
pipe never blocks the supervising thread. Its descriptor flags are unchanged.
Successful drain and failure/cancellation both settle the relays and their
reader/writer threads. A failed retirement must be retried and confirmed before
capture can be marked finished. Delivery has a quiet allowance, not a total-output cap.
Selecting regular-file `archive_fds`, or explicitly setting
`presentation_best_effort=True` for an already-captured outer boundary, makes
presentation optional. Readers retain archive and captured bytes independently
of full presentation queues; `presentation_incomplete` reports abandoned
delivery. `finish()` gives these relays at most 50 ms within its existing cleanup
budget before retiring them. Safely refused or verifiably retired relay startup
also marks presentation incomplete and continues capture without restarting the
producer. Ambiguous creation, thread startup or retirement still raises with
custody retained; strict presentation callers retain the original startup error.
Callers that
select neither option retain the delivery contract above.
Legacy `on_output` callbacks share captured storage and run only through
`deliver()` after `finish()` and producer settlement; they are no longer live
stdio adapters. This helper does not create keepalive output
or change the existing generic owned-process timeout policy.

`SyncProcessOutput.wait(..., soft_timeout=<seconds>, deadline=<monotonic cap>)`
optionally reports a quiet child without terminating it. Each new captured
stdout/stderr byte resets this warning window, including partial lines.
Warnings and activity observations do not count as child output. A warning is
emitted once per quiet period; continued silence never renews the absolute cap.
`owned_process.run_owned(..., timeout=<hard seconds>, soft_timeout=<soft seconds>)`
exposes the same opt-in policy through its existing Windows Job or POSIX
process-group owner. It requires captured output and a finite hard timeout.
Existing terminating inactivity timeouts remain unchanged.
Soft-only captured commands retain descendant output until EOF, bounded by the
same hard deadline; root exit alone does not complete their capture. UTF-8
decoding stays strict unless the caller explicitly selects an `errors` policy.
Git selects replacement decoding for compatibility with its existing wrapper.
After retiring its writers, a caller may use `finish(stop_at_idle=True)`
to drain available bytes without waiting for EOF from an escaped daemon that
retained an otherwise idle pipe. Windows readers use native pipe availability
before bounded reads, so idle retirement joins the reader without changing
descriptor flags or waiting for unrelated write handles to close. An idle pipe
is never process-tree settlement evidence; the Windows installer first confirms
its strict Job empty. This never authorizes killing an unrelated process.

Importing the synchronous package and portable daemon registry does not load
`ctypes` or a native library. Platform operations load their native bindings
when needed; the Windows Job accounting layout is initialized once on native
attribute access. Source-only bundles must retain `_windows_job_types.py`
alongside the package, including when they load verified resource bytes into a
private package namespace.

`agent_procutil.process_retirement.PinnedProcess` is a finite external-process
primitive for application-owned incumbent retirement on Windows and Linux.
It validates the original birth against a retained process handle/pidfd,
can pause that identity while the application closes its owned descendant
scope, and confirms exit on that same kernel object. Context exit resumes
a still-live process paused by the transaction; unconfirmed resume retains
the pin on the raised error's `process` attribute for the caller's cleanup.
It never discovers targets, authorizes an update, signals a group, or replaces
the caller's lifecycle/critical-connectivity policy. Other platforms refuse
external pinning rather than falling back to numeric PID kills.
Linux pause confirmation requires every thread in a stable task-group snapshot
to be stopped; a stopped leader alone does not freeze a multithreaded parent.

For an installer that can be killed while its incumbents are paused, use
`agent_procutil.retirement_custody.RetirementCustody(root)` from the
`retirement-custody` extra, and obtain context-managed pins with
`custody.pin(pid, birth)`. One attributed finite worker owns the actual pins
outside the production caller's Windows Jobs or Linux process group. Windows
uses the attributed native launch and authenticated private pipe; Linux
inherits one anonymous socketpair and the original caller's pidfd. The worker
never discovers targets or adds update authority. Caller death, a closed
lifeline, or the idle deadline (210 seconds on Windows, unchanged 30 seconds on
POSIX) resumes all remaining originals before
worker exit. Normal close confirms kernel exit and settles the instance record.
The idle grace includes a finite 180-second Windows ownership census between
control requests. Peer-death checks remain active during that wait; per-request
control and native termination budgets are unchanged.
An ambiguous native resume retains the live pin without blindly repeating
Windows suspend-count changes; the worker waits for that original's exit and
the caller reports unsettled custody. No hard-kill cleanup is permitted while
live paused pins remain. Contained tests do not escape their enclosing cleanup
boundary; they are not evidence of production Job-death survival.

`agent_procutil.diagnostics` also supplies the pure, bounded subprocess
diagnostic parser/redactor originally owned by Bridge's resolver. Bridge retains
its compatibility exports and retry policy; Dispatch can use
`safe_diagnostic_text` and `structured_diagnostic_fields` without importing a
sibling plugin. Error/message/stage/code/reason strings are selected, not opaque
launch envelopes. Redaction handles known credential forms and supplied known
values after control normalization; it is best-effort, not a guarantee about
arbitrary third-party output.

`agent_procutil.daemon_instances.prune_finished_instances(...)` provides
bounded, fail-safe auto-pruning of finished production/finite-worker records,
expired disposable test records, and aged orphaned `<id>.lock` sidecars
(enforcing both `finished_ttl_seconds` and `max_retained_finished` in bounded
`batch_limit` / `max_seconds` passes while strictly preserving live PIDs,
running records, protected records, and active locks, and skipping individual
corrupt records without aborting).

## Managed Python bytecode cache

This is the legacy compatibility API. New launchers use the complete
[platform-cache policy vector](#platform-cache-provider-contract) instead.

`agent_procutil.python_cache_args(root, runtime=target)` returns `["-X",
"pycache_prefix=<root>/cache/python/<installation-scope>"]` for an absolute,
caller-owned durable runtime state root. `target` is the interpreter or runtime
slot being launched; omission selects the caller's own `sys.prefix`, never
another runtime. Put these interpreter arguments before `-m`, `-c`, or the
script path. Bytecode remains enabled and isolated-mode Python honors the
explicit prefix; `-B` read-only probes and bootstrap admission still suppress
writes. The helper normalizes paths lexically (including standard extended
drive/UNC paths on Windows), without creating directories, resolving links,
changing global environment or interpreter settings, or choosing another state
owner. It rejects relative roots and remains available in standalone bundles.

Warm reuse requires the target's existing completion marker and installed
distribution RECORD contents. Their combined digest selects the namespace;
a changed installation selects another even when source paths, sizes, and
timestamps match. Missing, malformed, redirected, or unrecorded evidence gets
a fresh invocation namespace, not an owner-wide fallback. This reads existing
installation evidence and produces no new deployment receipt or build cache.
Older native launchers using that contract can likewise allocate fresh
invocation scopes, including a systemd service invocation ID.

`cache/python` contains mutable, derived executable bytecode outside immutable
version slots, not protected credentials, configuration, or business data.
Cache reuse neither migrates nor deletes existing caches. Runtime inventory,
retention, and explicit uninstall/all-code-absent accounting still belong to
their existing lifecycle owners; external cache routing does not establish
that those gates have passed or introduce another cleanup policy.

### Platform-cache provider contract

`agent_procutil.python_cache.POLICY_VERSION == 2` advertises the additive
`policy_arguments(root, runtime=target)` provider. Existing `cache_arguments`
and `python_cache_args` callers retain their preceding contract.
`agent_procutil.python_cache_policy_args` exposes the new complete-vector
provider through the package facade, including standalone lifecycle loaders.
Callers supporting an older package select `-B` when that export is absent;
they must not fall back to the legacy prefix allocator. Minimal bundles without
the managed-cache companions also take `-B`. Launcher adoption does not itself
reclaim legacy caches; update-time legacy relief is separate lifecycle work.

The new provider returns `["-X", "pycache_prefix=<private-platform-cache>"]`
only for a completed target slot belonging to the addressed installation.
It returns `["-B"]` for an unsealed target, unsupported ownership, unavailable
cache or invalid metadata, without allocating per-invocation directories.
Forward the complete vector rather than extracting a prefix. A new caller
with an older provider uses its documented no-write fallback.

The base is Windows Local AppData (absolute `LOCALAPPDATA` or its native known
folder), macOS `~/Library/Caches`, or absolute `XDG_CACHE_HOME` with `~/.cache`
as the other POSIX default. Relative overrides never select the working
directory. The owned layout is
`copilot-extensions/python/v1/<installation>/installed-<identity>/bytecode`.
Identity includes the normalized installation/target paths and completed
content; native Python cache tags still separate interpreter bytecode.

Native ownership and permissions must protect executable cache input and its
ancestors from other unprivileged users' writes or substitution. New
directories use private creation; existing foreign/shared-writable paths are
not repaired or trusted. A matching JSON record is not an access boundary.
Windows validates ownership/DACLs and POSIX validates ownership/modes.
Owned POSIX cache directories require private traversal, so a permissively
created `.pyc` cannot become writable input for another user through a
world-traversable cache tree. Windows checks inheritable access rules as well
as rules applying to the directory itself. Because Windows bypass-traverse
access can reach independently granted children below a private directory,
the provider additionally checks existing bytecode descendants' ownership and
DACLs. This metadata-only admission stops at 256 entries or 50 ms between
filesystem/security calls; exhaustion selects `-B` without changing the cache.
Cache roots and metadata retain exact user ownership. Interpreter-created
bytecode descendants may also use the current process's TokenOwner when that
SID is already a trusted privileged writer; this handles elevated Windows
launchers without admitting a foreign owner or relaxing any DACL check.
Large Windows caches therefore currently lose reuse rather than bypass
protection. POSIX private traversal needs no descendant walk.
macOS additionally reads extended
ACLs: deny-only ACLs are safe; extended allow entries are conservatively
unsupported and select the no-write fallback rather than inferring safety
from mode bits. An unresolved user home likewise selects the fallback.

The namespace's bounded `owner.json` lives beside bytecode. Its installation's
private `catalog.sqlite` indexes ownership before the provider enables cache
writes, reserving restart-safe collection progress without a directory census.
The catalog, existing SQLite sidecars and owner record receive native file
protection checks before use. Under SQLite serialization, an empty schema-zero
catalog can finish initialization after an interrupted first allocation;
nonempty or unknown schemas are not reset. Owner records are completely written
and flushed before exclusive hard-link publication, so interruption cannot
expose a partial record. Unsupported atomic publication selects `-B`.
Unknown schemas, conflicting records and failed catalog operations take the
no-write fallback, preserving the existing objects. This provider neither
deletes a cache nor changes runtime selection, retention or service lifetime.
The caller still owns target admission and retention across launch; an owner
record or catalog entry is not a runtime lease or permission to execute it.

### Incremental retirement collection

`python_cache_collect.collect(root, retirement=...)` visits only the addressed
installation's private catalog. The versioned-runtime owner supplies lexical
construction/retention/publication custody, rechecks its existing protection
policy and requires the exact recorded immutable slot to be absent. Existing,
selected, rollback, retained, referenced and busy runtimes keep their caches.
The catalog and owner record identify cache work; neither grants retirement.

The default pass considers at most eight indexed namespaces, 256 directory
entries (including empty-directory probes) and 32 MiB of successful bytecode
removals, with a one-second soft deadline checked between operations. Ownership
records are separately capped at 16 KiB per namespace and continuation state
at 32 KiB and 64 directory levels. Individual native filesystem/security calls
cannot be preempted. A keyset cursor rotates past protected/refused namespaces.
An identity-bound persistent depth-first stack resumes within a large clean
tree; deleted leaves provide progress without rescanning a skipped prefix.
Oversized single files or depth, unknown content, links, replacement identities
and unverified native ownership are retained with a partial/refusal outcome.
Custom budgets require at least two entry probes so finalization can prove the
namespace contains only its owner record. Metadata access failures retain work;
only an explicit not-found result establishes absence. Malformed or excessively
nested JSON is a per-namespace refusal and does not reset fair progress.

Ordinary `.pyc` and interrupted numeric `.pyc.<id>` writes are removed through
anchored no-follow operations. POSIX uses directory descriptors; Windows keeps
non-delete-sharing ancestor handles and deletes the verified leaf by handle.
The final same-object probe also requires a singly linked regular file, including
hard links created after its initial admission.
An earlier committed finalization phase permits recovery after owner-record
removal. Only a now-empty namespace is removed. Successful byte counts are
logical file sizes, not a physical-disk-space estimate.
The deadline follows anchored entries through metadata reads, retirement's
recorded/native process probes and removal. Expiry during protection scanning
retains the namespace without completing the remaining process census.
Expired finalization retains its continuation before the next owner-record or
namespace mutation; mandatory handle and transaction cleanup remains unconditional.
On POSIX, the private bytecode root protects normal interpreter-created
group-writable mirror directories and files; descendants must still be
ordinary current-user-owned objects. Windows retains per-descendant DACL checks.

Normal version-slot `gc` runs this independent maintenance after runtime GC,
including on repeated passes with no newly removed slot. Its existing return
value/JSON remains unchanged; a bounded `gc: python-cache` stderr report carries
counts, retained reasons, sanitized error codes and continuation status.
Unsupported providers and maintenance failures do not veto runtime GC or
successful incoming selection. No service or scheduler is added. This collector
does not itself discover or delete legacy `cache/python` namespaces; the
independent legacy pass below uses the same runtime owner's custody.
Standalone maintenance imports its shipped source archive only after checking
file protection. POSIX additionally validates the resolved archive ancestry
with no-follow directory opens: current-user/root ownership, no shared writes
(apart from sticky intermediate ancestors), and supported macOS ACLs. This
protects the filename reopened by the importer, not merely an earlier descriptor.

### Legacy update relief

Normal runtime GC also calls `python_cache_collect.collect_legacy`. It examines
only the addressed installation's `cache/python`, with a separate
`gc: python-cache-legacy` report. The incoming installation/selection result
and runtime GC return value remain independent of either collector's outcome.
The existing explicit legacy inspection/prune command remains dry-run by
default; its manual age-only option is not used by automatic maintenance.

Only recognized `unsealed-<32 hex>` and `installed-<64 hex>` prefixes are
examined. Within them the pass opens only the addressed runtime root's Python
source mirror and its `versions` directory. The runtime owner must hold the
exact absent slot's cleanup/construction lease and pass its normal protection
checks. Positive custody is reused across consecutive prefixes for the same
slot, but is closed before acquiring another slot: its publication lease is
installation-wide and non-reentrant. Negative results release custody immediately.

An individual ordinary, current-user-owned, non-shared-writable `.pyc` must
affirmatively match that exact retired source path before removal. A bounded,
non-executing marshal-format reader checks known released CPython 3.10--3.13 magic,
header and complete object framing; every nested code object must name the
same absolute source. That source, the bytecode cache tag/name and the source
mirror must agree. Windows drops drive letters from its bytecode mirror, so
the mirrored directory alone is never sufficient ownership evidence. No
`marshal.loads`, code execution or new collector subprocess is used.
The reader validates required bytes/tuple/string fields, name members and
local/argument cardinality without constructing or executing code objects.
The file's admitted magic selects its layout and cache tag, not the updater's
Python version; actual native captures qualify all four formats across hosts.
Unknown interpreter formats, malformed/oversized bytecode, hard links,
reparse/symbolic links, changed paths and unsupported permissions are retained.
Legacy directories may be world-readable, unlike executable new-cache
selection; neither directories nor files may permit other unprivileged writers.
macOS file admission checks file-specific extended ACLs as well as mode bits,
including on an otherwise ordinary 0644 leaf.
These cleanup checks never relax the provider's private-cache defaults.

Only qualified leaves and now-empty retired-source directories are removed.
Sibling base-interpreter, current, rollback, other-runtime and unknown content
is untouched, including non-bytecode evidence inside a retired subtree.
Whole-prefix collection remains explicitly refused as
`legacy-whole-prefix-no-writer-custody`: even a complete process census plus
age cannot exclude delayed/inherited-prefix writers. Maintenance does not
silently promote that manual pruning policy into automatic deletion.

The default legacy pass has independent caps of 128 namespace candidates,
2,048 selected entry probes, 32 MiB each of inspected bytecode and successful
removals, and two seconds checked between native calls. Namespace census and
subtree discovery each have independent 100,000-probe/16-MiB-name budgets;
their counters are reported separately. Each complete subtree-directory
inventory is additionally capped at a quarter of its phase's probe/name budget
(25,000 probes/4 MiB by default, with a two-probe minimum). Skipped and unknown names count.
The bounded complete name census is explicit: incomplete/oversized or changing
inventories refuse rather than claim a fair truncated scan. After a complete
census, a persistent per-installation lexical cursor advances past refused
namespaces. A 32 KiB/64-level identity-bound stack with per-directory lexical
positions resumes within a namespace, including past retained leaves.
These positions are comparison-only strings, not paths to reopen. Windows
basename matching follows native case rules; POSIX matching stays case-sensitive.
The namespace rotation cursor uses a bounded, versioned ASCII JSON envelope,
so POSIX surrogate-escaped filename bytes round-trip through SQLite. The prior
raw cursor is still readable; malformed or oversized envelopes restart safe
discovery rather than blocking rotation.
Temporary aggregate exhaustion preserves the current frame for a fresh pass;
an intrinsically oversized or fresh-pass time-unavailable subtree is retained
and skipped so eligible siblings are not starved.
If a serialized continuation exceeds its limit, it backs out of the refused
subtree to the closest persistable ancestor, retaining the parent's comparison
position. A local serialization refusal is reported without rolling back
namespace rotation or starving other prefixes.
Each file is at most 8 MiB; a file larger than a custom per-pass byte budget
is retained rather than starving later files. Native calls are not preemptible.

Reports distinguish namespace and subtree enumeration names/bytes, inspected bytecode, successful
file removals/logical bytes, removed retired subtrees (`completed`), retained
reasons, sanitized errors and unfinished/budget-limited work. A remaining
prefix is still `pending`, even after its eligible retired leaves are gone;
base/unknown bytecode is not claimed reclaimed. Repeated successful updates
resume eligible work, not a promise to empty every historical prefix.

### Qualified whole-prefix relief

The separate `python_cache_prefixes.collect_prefixes` planner covers old
`unsealed-<32 hex>` and `installed-<64 hex>` trees under one runtime root.
It can reclaim base-interpreter bytecode as part of a complete prefix.
It requires native process-reference proof **and** runtime-owner custody;
it does not weaken the older source-qualified collector's refusal.

The Windows observer binds process owners to creation identities, retains
process handles, and reads interpreter arguments and environments with bounded
native reads. It rechecks references before effects. Unknown owners, opaque
relevant processes, a changed identity or exhausted observation budget hold the
prefix. Observation never signals a process or requests elevation.

The runtime owner holds construction, retention and selector guards for every
associated slot. Selected, rollback, retained, live or still-present slots
refuse reclamation. The content inventory requires ordinary, non-linked,
bytecode-only entries. The seven-day grace period covers native namespace
birth and the newest bytecode-file timestamp, not directory timestamps changed
by cleanup. Automatic Windows leaf maintenance retains empty version-directory
stubs, so it can still reclaim retired leaves under a live shared prefix
without erasing the association needed for later whole-prefix collection.
A private continuation
records native prefix birth, slot association and the original content-age cutoff
after admission, so a partially
removed tree can resume without treating its own changed timestamps as new
content. Fresh bytecode does not inherit that age exception. Each resumed effect obtains fresh reference and runtime proof; the
continuation is not deletion authority.

Normal runtime GC can start a Windows catch-up worker through the selected
runtime's retention launcher and the existing finite-worker owner. A kernel
maintenance guard serializes effects. One worker has a 30-minute aggregate
deadline and 512-GiB removal cap; each pass has 30-second, 512-namespace,
262,144-entry and 4-GiB caps. These are maximum work budgets, not a drain-time
guarantee. A full held cycle stops. Cursor/progress state permits later passes
to continue; a namespace too large for a whole inventory or removal budget
remains held. No permanent reaper service or per-session detached shell is added.

Cached observations distinguish measured, snapshot-eligible, held, removed and
unmeasured bytes/prefixes, with reasons and observation age. An in-progress
observation is not a claim that its worker is still alive. Ordinary diagnostics
read bounded metadata, not the cache tree. Runtime GC reports the exact dry-run
command during updates; maintenance failures do not veto runtime selection.
Neither merge nor a dry run authorizes cleanup or installs a new runtime.

The explicit Windows `tests/test_python_cache_volume.py` fixture records logical
bytes, pass count, elapsed time and logical drain rate in JUnit suite properties.
Run it through the plugin test owner with `--test-timeout 120` and a fresh
`--junit-dir` owned by the task. This longer item budget applies only to the
selected backlog fixture. Its process/runtime proofs are scoped controls; the
rate is not a fleet performance guarantee or a host cleanup authorization.

## Windows bootstrap and shell admission

### Opt-in pre-resume observation admission

The qualification-facing `_windows_caller_owned.spawn` accepts an optional
`before_resume(process, job, execution_deadline, cleanup_deadline)` callback.
The existing owner creates the root suspended and atomically Job-bound, invokes
the callback with its actual held process/thread objects, and resumes only after
successful admission within the original execution deadline. Both deadlines and
non-breakaway containment are required. The callback returns `None`; it does not
replace the process, transfer cleanup ownership or authorize effects.
`require_pre_resume_admission` checks the existing owner's transient creation
context and its original objects/handles/deadlines; a caller-set flag or PID
cannot substitute for that transaction.
The scoped helper checks the selected owner's explicit seam before launch:
an older `**kwargs` provider cannot silently ignore observer admission.
Failure uses the original exact-root/Job cleanup and retained-custody errors.
Calls without the callback retain their existing behavior.
If a callback exhausts its cleanup deadline, the owner still requests termination
of its exact Job without querying accounting, closing the Job or waiting again.
Termination is not an exit proof: this path always retains unconfirmed native
process/Job custody and never invokes the settlement-success callback.

The separate `tests/sdk_scoped_observer.py` qualification helper composes this
seam with process-filtered USER32 hooks and an initial owned-thread window query.
It never calls `EnumWindows` or samples global foreground state. It retains
duplicates of the launch owner's process/thread handles, derives process birth
from the held object, and admits the subscription/message-pump barrier before
resume.
The pinned initial thread must remain live and retain its native identity across
the query. As documented by
[EnumThreadWindows](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-enumthreadwindows),
FALSE with no callbacks is a valid empty result; callback errors, partial
enumeration and changed/expired native thread identity still refuse qualification.
The caller must invoke `finish()` after root exit while its original
Job is still queryable, then settle the original owner's resources normally.
Finishing retains the hooks and pump for a full delivery-ceiling interval after
confirmed root exit, within the original execution budget; insufficient budget,
late callbacks or a failed tail cannot become zero-window evidence.
Keeping the process object alive also prevents
[PID reuse during callback drain](https://devblogs.microsoft.com/oldnewthing/20110107-00/?p=11803);
its duplicate closes only after confirmed unhooking.
Unconfirmed unhooking retains the callback, hook handles and pins rather than
claiming cleanup or releasing their identity protection.

Wrap the **launch itself** in the observer's context, including the path where
`spawn` raises before it returns process/Job values:

```python
with ScopedObserver(api, enrollment) as observer:
    process, job = spawn(
        argv, before_resume=observer.admit,
        command_deadline=work_deadline, cleanup_deadline=cleanup_deadline,
        **original_stdio_and_launch_options,
    )
    try:
        # Existing caller-owned I/O and whole-Job exit, keeping the Job queryable.
        ...
        evidence = observer.finish()
    finally:
        # Existing caller-owned root/Job retirement and handle settlement.
        ...
```

The placeholders are the caller's existing lifecycle operations, not new SDK
functions. The observer never takes over root/Job or stream settlement.
Its context exit closes the pump/hooks/pins even when native resume or a later
launch step fails after successful admission. It propagates the **same original
exception**, preserving any `OwnedCleanupError` process/Job custody and cause,
and attaches `scoped_observer` plus `scoped_observer_evidence`.
Failed startup admission signals stop and returns immediately to the native
owner; it does not join the observer while the root is still suspended. The
outer context performs potentially blocking observer teardown only after the
native owner's failure settlement, within the original cleanup deadline.
Interrupted thread start retains the attempted worker even before its Python
`ident` exists. The existing pipe-worker owner's proven-precreation-refusal rule
is the only discard path. Observer pins remain held until the worker's completion
event and bounded join confirm settlement; unknown startup cannot become closed
or qualified evidence.
Failure logging and evidence capture never wait for the observer lock. If a
stalled callback owns that lock, evidence is explicitly unknown and unqualified,
with no invented empty raw stream; the original error and live observer retain
the exact unresolved custody.
If observer cleanup is also unconfirmed, `scoped_observer_cleanup_error`
retains that independent failure without replacing the original.

Without a body exception, unconfirmed cleanup raises `ScopedCleanupError`,
which retains the observer, evidence and underlying `cleanup_error`.
Retain these references for the existing custody/recovery owner; do not report
the operation closed. Direct `close()` follows the same rule. A repeated close
reports the cached result/error without replaying unknown native closes.
Neither context exit nor explicit close substitutes for `finish()`: closing
without confirmed root/Job exit leaves the observation unqualified.

`sdk_visibility_sources.enroll_scoped_consumer` binds the exact SDK case
`tests/test_caller_owned_native.py::test_scoped_observer_managed_root` and its
declared function and complete SDK source closure. It provides source
integrity and case/epoch binding, not provenance, execution consent or native
qualification. Those remain the admitting native driver's responsibilities.
`verify_scoped_root_packet` accepts only the distinct
`copilot-extensions.scoped-native-observation/v1` root schema. It does not accept
the original SDK self-profile packet or promote root-only evidence into full
consumer coverage.

The SDK native case uses the existing finite owner and one managed root, not an
application command chain. Its fixture accepts only the SDK driver's already
source-admitted `ScopedEnrollment` through pytest configuration
`_agent_procutil_scoped_enrollment`. Missing enrollment skips the opt-in case;
wrong-case or invalid source enrollment refuses before native binding.
This typed input transports earlier admission, not effect consent.
The case's own finally helper also handles late return/interruption: after its
original cleanup deadline it requests exact retained-Job termination only, with
no accounting query, wait, handle close or positive exit claim. Its
`OwnedCleanupError` retains the original process/Job, operation cause and native
termination error independently of observer teardown.
The old self-profile's literal packets are unchanged and do not enroll this case.
Native driver qualification and execution remain separately gated in
[Fixture-Scoped Native Observation](../../efforts/active/fixture-scoped-native-observation/README.md).
Collection or default skip is not native acceptance; no application lifecycle
depends on this SDK objective.

**Coverage is root-only.** Every unadmitted descendant, including one that exits
between samples, makes Job accounting unqualified. This helper does not provide
before-first-effect admission for opaque subprocess trees. Console and Default
Terminal associations are unsupported; `GetConsoleWindow` in a pseudoconsole
does not identify the displayed terminal. No shared-host hook is installed.
Packets always retain `consumer_qualified: false`; a root-scope pass does not
qualify opaque graphs, terminal hosts or full desktop visibility. The existing
whole-desktop SDK self-profile, literal cases and verifier remain separate.

### Compiler-free migration boundary

`daemon_instances.ps1` uses the shared standard-library Python owner. The
compiled `native_daemon.ps1` launcher below remains a separate migration
boundary. `native_owned.ps1` delegates finite process execution to the same
original-shell-owned Python transport.
Setup may supply its existing absolute
`COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON` handoff when the helper starts. The
adapter uses only that executable, with terminal validation/startup failures
and no PATH fallback. The selected interpreter and original helper remain
bound for that helper's lifetime; a different nonempty hint refuses before
sending another request and does not replace or break live custody.
Acquisition stays with setup, not this transport.
Without that handoff, Python remains a legacy harness prerequisite:
a cold plugin runtime does not authorize another Python download or a
helper-owned interpreter installation. The compatibility adapter checks PATH's
`python` applications headlessly and selects the first compatible Python 3.10+.
An unsupported earlier interpreter or WindowsApps alias does not hide a later
compatible interpreter. A confirmed version refusal exits before receiving any
custody packet or importing the helper archive; only that pre-offer outcome
permits trying another candidate. Ambiguous startup is not replayed. The
supported path reuses its one helper process rather than starting an extra
compatibility probe, and retains the existing startup deadline. Selection
changes no PATH or installation state; absent compatible candidates retain the
prerequisite error.

The private `_daemon_instance_records` transactions retain the shared registry,
locks, lease checks and filesystem checks while naming an adapter's original
process rather than the helper that performs the transaction. An identity value
is not authorization: an external adapter must authenticate and retain its
original process object before invoking these operations. The public Python
entrypoints remain current-process-only and accept no caller-identity override.
The shell adapter composes those transactions with its authenticated transport
and lifetime owner; the record functions alone grant neither.

### Compiler-free PowerShell instance custody

`daemon_instances.ps1` lazily uses one original-shell-owned Python helper,
not another daemon or inventory. Its
[PowerShell custody reference](docs/powershell-instances.md) owns the protocol,
guard, native-handle, finite Job and fresh-process compatibility details.
Portable facade/transaction controls and actual Windows process/desktop
qualification remain distinct.

Shell capability queries use `Invoke-DaemonInstanceRequest -Transient` with the
private `run-query` operation. It borrows the existing transport and strict
child-Job/capture owner, not a daemon or new supervisor. A dedicated helper
state closes before the response returns and never replaces the shell's
existing instance guard. Requests supply literal argv, cwd and an explicit
environment, a target deadline of at most 30 seconds (or explicit `null` for
caller-cancellable launch admission without an execution deadline), and
per-stream capture limits of at most 65536 bytes. A null deadline requires
transient custody. Transient requests have independent helper state and monitors;
they cannot block unrelated finite requests behind the shared-helper lock.
Shared-helper requests remain serialized. Actual child-tree settlement is required;
timeout, output overflow and unknown cleanup cannot become successful output.
An unsupported interpreter still has a finite refusal grace: without an
execution deadline, its exit and diagnostic EOF share three seconds.
Unconfirmed diagnostic capture refuses selection rather than waiting forever
or trying another interpreter.
Before qualification, the shell retains the original `Process` instance and
pins its creation handle. Pre-offer cancellation terminates and observes that
original process rather than depending on stdin EOF or rediscovering a PID.
Windows venv candidates are launched through their declared `pyvenv.cfg` base,
with `__PYVENV_LAUNCHER__` preserving the selected venv identity. The pinned
creation process is therefore the interpreter, not a separately surviving
redirector; `selectedExecutable` retains selection while `StartInfo.FileName`
records the actual image. Unusable venv metadata refuses selection rather than
substituting another interpreter.
Unconfirmed cleanup retains the original state in the exception's
`Data['DaemonInstanceState']`; this is live cleanup custody, not a serializable
diagnostic or permission to replay selection.
Transport reads use fixed 4096-character buffers, not unbounded line or
read-to-end tasks. Qualification stdout is capped at 1024 characters; later
protocol lines retain their 524288-character frame bound. Helper stderr has a
separate cumulative 65536-character cap. Protocol and process-exit waits drain
diagnostics concurrently; exceeding either capture cap fails through the same
owned cleanup path without echoing captured content. These transport limits
are separate from the target query's byte budgets.
The original helper's observed exit starts one three-second post-exit pipe
grace, even for no-deadline requests. A still-open inherited pipe refuses the
outcome without replay and retains unconfirmed capture custody for explicit
settlement; it does not authorize signaling an unadmitted descendant by PID.
The caller still owns applicability and capability interpretation. This
operation does not authorize installation or target effects.

The private `_windows_parent_job.transfer_lifetime_to_parent` primitive is
a startup-only building block for a qualified, sacrificial Python helper.
It pins the original direct parent's process handle and creation identity,
creates a strict kill-on-close Job, duplicates a non-inheritable Job handle
into that same parent, assigns the helper itself and closes the helper-local
Job handle before returning. Only the original parent retains continuing
Job custody. Parent exit or closure of that handle therefore retires the
helper and its descendants in the kernel, not through a Python polling
watchdog. No breakaway permission is added, including under test containment.

The returned `ParentJob.parent_handle` belongs to the **parent's handle
table**, not the helper's. The parent must adopt it through its existing
handle owner before accepting application work. A stock .NET
`SafeFileHandle` can own that native handle without compiling interop code.
Application completion still requires the existing atomic target-Job owner,
whole-descendant settlement and observation of the original helper's exit.
A receipt is not a settlement witness. Transfer failure is terminal for the
sacrificial helper; it must never continue application work.

`offer_lifetime_to_pipe_server` is a distinct entry point for a trusted
interpreter launcher between the shell and Python. It retains the same
birth-pinned process handle and strict Job transfer, but requires the kernel's
inherited-pipe server PID to name that original caller. It does not weaken the
direct-parent API or walk/reopen numeric ancestry. It returns a `ParentJobOffer`,
not an immediate transfer that discards its process reference before delivery.
Publish `offer.receipt`, then call `accept()` only after the caller adopts the
handle and acknowledges its actual worker's birth. Only an explicit unadopted
declaration permits `abort()` to reclaim the offer through that retained parent.
On failed/partial publication or unknown adoption, keep awaiting the caller's
decision or call `abandon()` to release only the process reference and report
unknown custody. Never infer non-adoption from an I/O failure. Every decision
is one-shot, including a failed close; the direct-parent primitive is unchanged.

The private `_shell_caller_owned.serve` adapter supplies this startup receipt,
acknowledgement and correlated completion framing for synchronous shell
callbacks. Windows keeps the continuing Job handle exclusively in the original
shell; cancellation or shell death closes it. Before creating a Windows offer,
the worker requires the shell's explicit permission after complete request
delivery. The offer retains the same birth-pinned parent process handle until
adoption or an explicit nonce-bound **unadopted** abort. Only that abort permits
remote-handle reclamation; EOF or a malformed acknowledgement preserves explicit
uncertainty and never closes a numeric handle the shell might already have
disposed or reused. A failed receipt write still consumes that decision.
If the shell sees receipt EOF, it unwinds to send its abort or close input
before waiting for the worker and diagnostics; waiting first would deadlock
a worker that is still awaiting the handoff decision.
Linux/macOS retain the original shell's private stdin lifetime pipe in an
independent forked watcher member, established before releasing the callback.
The watcher's own membership pins the original group even if its leader dies;
pipe loss retires that still-occupied group. Normal callback exit uses the
existing leader-owned group retirement. The callback never inherits an application-input
pipe or a continuing lifetime writer. The shell must reject missing completion
or an unexpected owner-exit status; it closes the Job before awaiting captured
pipe EOF, and its interruptible waits permit cancellation to run that cleanup.
This is a caller-bounded helper, not a daemon, another service or a new registry.
The source-only lifecycle archive packages the same implementation for cold
shell callers; it contains Python source, not a compiled helper.

This primitive does not select or admit an interpreter, authenticate a
command, acquire an operation lock, or switch an existing bootstrap caller.
Interpreter/complete-source admission, bounded shell framing, native desktop
qualification and migration of the compiled implementations remain open in
the [compiler-free amendment](../../efforts/active/lean-runtime-dependencies/compiler-free-execution.md).
The portable controls and separate native parent-exit, explicit-handle-close
and stale-parent-birth controls test this building block, not that complete
bootstrap contract. `test_shell_caller_owned_native.py` separately exercises the
actual PowerShell SDK's callback completion, abrupt exit, original caller death
and runspace cancellation, observing pinned descendants before test cleanup.
Its native offer controls hold preallocated fixture process/I/O resources
constant across a separately gated cold SDK invocation. Raw parent-handle counts
must show exactly the correlated offered Job, if any, and return to the same
baseline after that known Job closes, before fixture disposal. This avoids
attributing subprocess setup or reader-thread resources to the SDK; it does not
permit a tolerance, warmup, garbage-collection workaround or unknown-handle close.
An explicit unadopted abort closes the worker's last kill-on-close Job handle
and may terminate it before Python can raise an error. The fixture therefore
checks the exact offered handle is invalid (`ERROR_INVALID_HANDLE`), no callback
or completion was published, and the same exact handle balance is restored;
it does not infer abort custody from a nonzero process exit. See Windows'
[last-Job-handle termination contract](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects#managing-job-objects).

### Daemon and finite-process entrypoints

Python daemon admission ignores only `ERROR_FILE_NOT_FOUND` when opening a
tracked cleanup Job: a destroyed Job cannot retain a child. It still pins and
checks every existing Job before resume. Malformed scope metadata, access
denial, other native query failures and retained membership remain errors.
This does not clear the caller's scope environment or authorize a launch retry.

The packaged `native_daemon.ps1` retains compiled process creation/control
while its compiler-free replacement remains open. `native_owned.ps1` uses the
existing shared Python atomic Job owner. Both require setup-provided Python
even before a plugin runtime exists. These are internal
process primitives, not an installer, a request queue, an arbitrary-command
installation CLI or a new lifecycle owner. A bootstrap must first validate
its fixed source/recipe, acquire the canonical operation lock, and journal
its own durable progress and outcome. No current plugin publisher switches
to these helpers merely because they are present.

The daemon admission helper requires stock Windows PowerShell 5.1 and refuses
PowerShell Core before compiling its helper or creating a pipe. Its
current-user ACL constructor is a .NET Framework API; no unsupported
`pwsh.exe` fallback is advertised. Select the stock host explicitly when
calling this bootstrap from a Core-based controller.

Dot-source `native_daemon.ps1` from the resolved, attributable payload and use
`Start-NativeDaemon -Script <absolute-ps1> -Arguments <trusted-string-array>
-WorkingDirectory <absolute-directory> -LogPath <absolute-diagnostic-file>`.
Every path must be fully qualified and normalized; drive-relative and
current-drive-rooted Windows paths refuse before activation or log opening.
It uses ordinary native `CREATE_NO_WINDOW` creation with explicit breakaway
and a suspended child. Before resume, the parent verifies absence from every
tracked launcher-owned cleanup Job and closes the temporary query handles.
A current-user-only, bounded named-pipe handshake checks both actual endpoint
PIDs against the retained native child identity. No WMI, COM, Scheduled Task,
UAC or automatic inherited-lifetime fallback participates.
Owned Job-scope environment keys are matched case-insensitively and scope
syntax is checked before instance reservation, so malformed metadata cannot
start the instance helper ahead of native refusal.

The result is a `System.Diagnostics.Process`; keep it for observation and
dispose it afterward. Spawn/admission is not application readiness or
installation completion. `LogPath` records bootstrap failures; the entry point
owns its continuing progress/result log. After the target script returns or
unwinds, the native host terminates only itself with the target's signed exit
status (or `1` for an unhandled exception, `0` for normal completion). This
avoids PowerShell/CLR shutdown changing or delaying the observable status.
Application cleanup must run in the target's own `finally` blocks, not deferred
process-exit handlers; native termination does not run CLR shutdown callbacks. A
`NativeDaemonSpawnException.CleanupConfirmed` value of false preserves
uncertainty, including failed native cleanup or a lost return after
acknowledgement; only an explicit refusal or observed cleanup clears that
uncertainty. `RetainedChild` preserves native custody after unconfirmed cleanup
for an explicit bounded `Stop()` retry followed by `Dispose()`. Callers must
consult their durable operation state rather than retrying installation.
Failed native launches also retain their instance receipt. Only the original,
authenticated launcher can cancel a positively refused creation or settle a
child whose exact retained handle proves exit. `ReservationSettled` reports
that tracking result separately from `CleanupConfirmed`; neither authorizes
replay. After retiring a retained child, call
`Complete-NativeDaemonFailedLaunch -Failure <exception>` before disposing its
handle. A retained child's own receipt also supports `-Child <retained-child>`.
An independent pinned `-ObservedProcess` is accepted only when its PID and
birth match the original child. Generic reconciliation still holds a
reservation with no PID; it never infers refused creation from missing data.
The native type and helper advertise version-one failed-launch support before
reservation, so a newer caller refuses an older helper before creating state.
With `COPILOT_EXTENSIONS_TEST_CONTAINED=1`, the same handshake uses an ordinary
windowless child and deliberately retains the caller's Job.

`Invoke-NativeOwnedProcess -FilePath <absolute-executable> -Arguments
<trusted-string-array> -WorkingDirectory <absolute-directory> -LogPath
<absolute-log> -TimeoutMilliseconds <positive-deadline>` captures stdout and
stderr directly into the append-only log. It atomically assigns the suspended
child to a strict kill-on-close Job using `PROC_THREAD_ATTRIBUTE_JOB_LIST`,
inherits only its two declared stdio handles, and never permits breakaway.
The startup thread handle must close successfully before spawn returns.
A close failure retires the owned target and retains the original native
objects as explicit uncertainty, without automatically retrying that handle.
Return preserves the root's exit status only after every Job writer exits;
root exit alone is not completion. Timeout and failure terminate and observe
the same tree. The original shell's complete environment and argument array
cross its authenticated private pipe; only that shell's Job scope metadata is
extended, never the helper's private scopes. The helper is private to the
original shell, not an independently installed daemon or another inventory.

The compiler-free adapter preserves signed 32-bit native exit status. Failure
uses the standard exception's `Data['CleanupConfirmed']` Boolean instead of
emitting the former `NativeOwnedProcessException` interop type. True requires
actual target-Job retirement; missing or non-Boolean evidence is unconfirmed.
The helper retains exact process/Job objects on uncertain cleanup and fences
later requests. Runspace cancellation retires unfinished request custody in
`finally`, even when the shell bypasses `catch`. A consumer must keep
an interrupted fence on uncertainty or owner death, not infer settlement from
the operation lock becoming free.
An append-log close failure cannot overwrite the original native outcome or
upgrade unconfirmed retirement. Both errors remain explicit and the exact
native references survive. A failed log object is retained and fences later
requests even when target retirement itself was confirmed.
Import is inert and refuses an already-loaded compiled owned-process adapter
before replacing its function. Upgrade or rollback uses a fresh PowerShell
process with a coherent source archive, not live guard migration. Python is
selected from compatible PATH candidates without attestation or acquisition.

The native fixtures exercise actual Windows PowerShell and Core, canonical
Python/native lock contention, caller-Job closure, contained controls,
descendant settlement and owner death. The explicit
`PROCUTIL_NATIVE_DAEMON_LIFETIME=1` lane runs two production and two contained
cycles with setup-provided PATH Python and the canonical
console/foreground observer. This is Windows admission evidence, not a
fresh-host foundation installation or Linux/macOS qualification.
The cleanup controls also force a verified pre-acknowledgement refusal,
an untrusted PID frame, and a still-live launcher: only an authenticated,
successfully handle-pinned worker may be terminated, and both worker and
launcher exit must be observed before cleanup is confirmed.
`PROCUTIL_NATIVE_OWNED_LIFETIME=1` separately selects the finite runner's
two-cycle caller-loss, helper-loss and runspace-cancellation matrix through
normal and test-venv PATH Python. These compiler-free source changes still
require fresh source-bound native and desktop qualification; older compiled
runner or source-archive results are not their acceptance.

Select compatible PATH qualification with
`python tools/run-plugin-tests.py agent-procutil --test-file tests/test_daemon_python_selection.py --allow-explicit-tiers`;
it does not enter the ordinary unit-only portfolio.

```python
import subprocess
import sys
from agent_procutil import (
    detached_kwargs,
    no_window_kwargs,
    windowless_daemon_kwargs,
    windowless_python,
)

# Non-interactive child, output captured, no console window on Windows:
subprocess.run(cmd, capture_output=True, text=True, **no_window_kwargs())

# Fully detached background daemon (no console, survives the parent):
subprocess.Popen(
    [windowless_python(), "-m", "my_daemon"],
    **detached_kwargs(breakaway=True),
)

# Windowless host whose own console-subsystem children must stay invisible:
subprocess.Popen(
    [sys.executable, "-m", "my_host"],
    **windowless_daemon_kwargs(breakaway=True),
)
```

The helpers are no-ops off Windows (`no_window_kwargs()` -> `{}`;
`detached_kwargs()` -> `{"start_new_session": True}`), so call sites stay
platform-agnostic. `windowless_python()` selects the sibling `pythonw.exe` on
Windows because a detached venv `python.exe` launcher can re-exec a base console
interpreter that allocates a new DefTerm console. When
`COPILOT_EXTENSIONS_TEST_CONTAINED=1`, deliberate Windows Job breakaway and
POSIX session detachment are suppressed so the test runner retains descendant
ownership. Runtime code with an additional in-process survival step can use
`contained_test_mode()` to suppress that step under the same policy.
`windowless_daemon_kwargs()` preserves a `CREATE_NO_WINDOW` host on Windows
instead of using `DETACHED_PROCESS`, so console-subsystem grandchildren do not
allocate a visible console.

### Windows inner-base interpreter selection

`windowless_python()` prefers the `pyvenv.cfg` home's physical `pythonw.exe`.
It reads name-surrogate junction/symlink targets component by component with
`lstat` and `readlink`, including ancestors and final executable links, before
inspecting descendants. This avoids traversing aliases blocked by Windows RedirectionGuard;
it does not change runtime-marker selection or disable mitigation.
Pass `windowless_python_env()` into the child environment when using that base
interpreter: `__PYVENV_LAUNCHER__` retains the original selected venv's import
context. It also preserves that identity when a local GUI fallback is a link
to an executable outside the venv. `direct_python()` returns the physical
console interpreter plus that environment mapping; it selects `python.exe`
from the same configured home even
when the GUI executable is itself a link elsewhere.
Outside a venv, an available requested console sibling takes precedence; if a
GUI-file alias has none, its physical target's `python.exe` sibling is used.
Windows callers that cannot accept the ordinary console fallback can request
`windowless_python(require_windowless=True)`. Selection then refuses if neither
GUI entry exists, while accepting a GUI entry whose physical target is renamed
or relocated. Callers must not infer GUI intent from that target's basename.
The default and non-Windows behavior are unchanged.

The selected venv's configured home must also remain traversable by CPython:
`__PYVENV_LAUNCHER__` causes startup to read that same `pyvenv.cfg`. A healthy
physical executable alone does not make a blocked home usable. After the
configuration is read, an explicit home-access check refuses WinError 448 with
a runtime reconstruction diagnostic rather than returning a success-shaped selection.
Runtime construction must record a usable physical home. These helpers never
rewrite an installed configuration, substitute another venv, or override
`PYTHONHOME`/`PYTHONPATH` to disguise an unusable one.

Missing windowless interpreters retain the documented local-sibling/original
fallback. Direct venv launches refuse unavailable base interpreters. Link
cycles and inaccessible link metadata raise instead of being mistaken for
absence, and no helper substitutes an unrelated PATH Python. Non-Windows
selection is unchanged.

`tests/test_interpreter.py` covers non-traversing selection and refusal.
`tests/test_interpreter_windows.py` launches real console and GUI children twice
each through a test-owned inner-home junction, checking venv imports, prefix,
exit status and unchanged mitigation flags. Its enforced parameter requires
inherited RedirectionGuard, proves blocked-home CPython startup failure and
explicit helper refusal twice, then records a physical home only in the
disposable fixture and checks successful launches. It skips explicitly on
ordinary Windows workers rather than claiming enforcement or deployed recovery.

## Bounded owned children

`run_owned()` additionally supports confirmed POSIX group settlement with
`on_settled`, `cwd` and `env`. Its additive `output_fds` seam reuses the ordinary
cancellable raw-byte relays; `inactivity_timeout` renews only on output/progress.
The existing absolute `timeout` and optional aggregate `budget` never renew.
Aggregate settlement also bounds relay aborts, fallback draining and worker
joins with one fixed deadline; steady sink progress cannot extend it.
`timeout=None` is permitted only with an inactivity deadline. The streaming
seam requires an exclusive POSIX group and no input; Windows callers retain
their existing strict Job executor. The original default arguments and behavior
remain unchanged.
An inherited group cannot publish its enclosing owner's settlement callback.

The root is observed without reaping, then the native group is retired and
positively confirmed before root reap and output-worker settlement. Only then
does the callback run, including confirmed-cleanup timeout/cancellation paths.
Unconfirmed cleanup retains exact process/output resources on
`OwnedCleanupError` and withholds notification. This in-process owner does not
add caller-death supervision: a dead caller is not settlement evidence.
Descendants must remain in the inherited POSIX group; deliberate group/session
escape is outside this contract, not a claimed whole-tree guarantee.

`run_caller_owned(..., timeout=None, ...)` also supports foreground admission
without an elapsed execution limit. Per-stream byte limits, caller-death
custody, cancellation and confirmed cleanup remain enforced. An explicit
aggregate `budget` still bounds execution and settlement; `None` does not
override it. This opt-in does not change finite timeouts on existing callers.
Only with explicit `timeout=None`, root exit is observed while pipes drain:
a descendant retaining an inherited pipe cannot extend execution indefinitely.
Windows retires and confirms the
owned Job before joining its pipe workers. An exclusive POSIX owner retains
the unreaped root through group retirement and confirmation, then drains
available bytes. In the caller-owned POSIX supervisor, root exit drains
available output without waiting for descendant EOF; publishing the completion
frame lets the enclosing owner retire and confirm that same group before
returning. Root output, nonzero exit codes and output-limit failures remain
distinct from cleanup confirmation.
Finite requests retain their original EOF-or-execution-deadline behavior,
including descendant-produced output after root exit. For no-deadline requests
with an aggregate budget, observing root exit switches draining and settlement
to that budget's original cleanup deadline; crossing the execution cutoff
during confirmed retirement does not turn a completed execution into a timeout.
The cleanup deadline is never renewed or disabled.
Borrowed parent scopes keep waiting for bounded pipe completion; only the
actual completion-frame supervisor may hand off an idle inherited pipe at root
exit. An exclusive owner reuses its confirmed group witness until root reap,
without repeating the census. Recorded Windows pipe failures stop execution
waiting even if retirement fails; unconfirmed cleanup retains the original
process and Job.

### Aggregate execution and settlement budget

`agent_procutil.owned_budget.OwnedExecutionBudget` is an optional additive
contract for `owned_process.run_caller_owned(..., budget=budget)`. Construct one
with `OwnedExecutionBudget.from_timeout(total_seconds, cleanup_reserve=seconds)`
and reuse it across sequential observations. Its absolute monotonic `deadline`
includes native cleanup and reader settlement; execution stops at
`deadline - cleanup_reserve`, also bounded by each call's existing `timeout`.
Passing an already-expired execution budget refuses before target creation.
The reserve is never renewed by another call, pipe worker or POSIX guardian.
Cwd, environment, raw-byte limits, binary capture and caller-death custody are
unchanged. Omitting `budget` preserves every existing default.

Windows retirement, retirement-lock acquisition, pipe-worker completion/join
and process-exit waits consume the same remaining deadline.
Native startup checks the earlier individual/aggregate execution cutoff
immediately before target creation and before resuming the suspended target.
Slow setup cannot admit execution into the reserve. Known no-target refusal or
confirmed failed-startup retirement may notify settlement; ambiguous creation
and unconfirmed cleanup cannot. Timeout exceptions retain the original command
and individual timeout. POSIX passes that
same clock through its finite guardian and retains unreaped group custody
through native group confirmation and reaping. `OwnedCleanupError` still retains
the exact process/Job when settlement cannot be confirmed; deadline expiry is
not successful cleanup. A pre-creation Job-close failure retains only the Job
(`process is None`) and does not notify settlement. The deadline bounds
supervised waits, not arbitrary
blocking kernel calls or caller-supplied callbacks. Settlement callbacks remain
synchronous bounded bookkeeping, never permission or execution-success proof.
Consumers must reserve response/serialization time outside this budget.
Failed preparation or lifetime-descriptor closure also withholds notification.
`OwnedCleanupError.cleanup_resources` retains exact `(kind, resource)` pairs
alongside any process/Job custody; lifetime descriptors remain registered until
confirmed closed or moved to separate uncertain-close tracking. Uncertain
descriptor numbers never participate in automatic fork cleanup: an error can
follow actual closure and number reuse. A failure is not permission to retry a
possibly closed handle.

Bounded Windows capture failures also retain every attempted pipe worker and
its completion event. When that capture supplies a complete settlement
operation, `OwnedCleanupError.retry_cleanup(deadline=<monotonic instant>)`
retries only those exact process, Job and worker objects, then closes their
streams and process handle. Successful settlement is idempotent. Missing retry
support or additional unknown resources refuses without dropping custody.
Proven stdlib pre-start refusal does not leave an impossible worker join;
started or indeterminate workers remain retained through completion and joining.
Retained errors also preserve the original settlement callback, invoking it
once after confirmed resource settlement. Failed callback delivery remains
unconfirmed and is not automatically repeated.
Consumers must retain the error independently of exception translation and
settle it before launching another attempt; this API never replays the child
command or asserts that an interrupted mutation failed.

`OwnedCleanupError.diagnostics` is an immutable creation-time snapshot.
`error.diagnostics.public_fields()` returns schema `1` and only fixed scalar
fields: `phase`, `native_error_kind` (`errno`, `winerror`, or `unknown`),
`native_error_code` (an already-recorded integer or `null`), process/Job/output
`*_settlement` (`confirmed`, `unconfirmed`, or `unknown`), reference-custody
booleans `process_retained`, `job_retained`, `resources_retained`, and
`cleanup_complete`. `unconfirmed` means an attempted confirmation failed, not
proof that a resource remains live. Reference custody does not assert that a
native handle is open. Missing evidence stays unknown; reading or rendering
the snapshot performs no native query, cleanup, retry or custody transfer.
The snapshot does not change after a subsequent cleanup retry.

Windows bounded capture and failed startup record the failed cleanup phase,
including Job retirement, process wait, pipe completion/join, stream closure
and process-handle closure. Legacy/unannotated producers report `unknown`.
Unknown phase/state values and nonnumeric codes are discarded. No exception
message, chain, command, path, output, environment, resource object or handle
is included. Consumers should render only `public_fields()`, not serialize
the exception or its retained resources. Detect `diagnostics` on the actual
exception to support older providers; absence means unavailable diagnostics,
not confirmed settlement. Provider metadata alone does not establish that a
consumer's error renderer adopted this contract or identify an earlier failure.

POSIX retirement, group-confirmation and process-wait failures also retain a
complete retry over the original unreaped leader and remaining streams/output.
The leader is reaped only after the selected confirmation succeeds. Once this
owner has confirmed and reaped it, retry finishes only the remaining streams;
it never signals a reused numeric PID. A caller-owned guardian failure retains
the public caller's settlement callback through that retry, after its lifetime
descriptors have closed. Unknown descriptor-close custody still refuses rather
than treating a later process exit as proof that every resource settled.
The retained `Popen.returncode` also preserves that completed reap if an
interruption unwinds the retry before its closure records the same stage.

For an explicitly enclosing finite POSIX owner, opt-in
`borrow_parent_scope=True` keeps observations in that owner's native group
instead of creating a separate guardian. Admission requires the caller's actual
parent to be its current session/group leader and a supplied aggregate budget.
The child remains exclusively unreaped until individual retirement; only the
enclosing owner confirms the whole group. Borrowed calls therefore cannot claim
whole-group `on_settled` callbacks. This is an explicit lifetime delegation,
not application authority or a general ambient-containment fallback. Windows
retains its strict owned Job. Ordinary callers keep the existing guardian.
`budget.enclosed_budget()` places a nested owner's settlement deadline before
the enclosing read cutoff, reserving a quarter-second for its bounded completion
frame and retaining cleanup time inside that earlier bound.
The single cleanup reserve is divided between nested and enclosing settlement,
with publication charged to the nested share; it is not subtracted twice from
the target's execution allowance. Publication scales down for smaller reserves. POSIX callers pass
that nested budget to the guardian, also capped by the individual call timeout.
The target keeps its individual execution allowance; guardian read time adds
only cleanup/publication allowance within the aggregate deadline. A short
individual timeout does not subtract the aggregate cleanup reserve from the
target's available execution time.
Consumers align their own nested work with its `execution_deadline`, rather
than merely advancing execution while allowing cleanup past the reader's cutoff. Confirmed-cleanup timeouts retain bounded raw
partial streams; no partial result is treated as successful execution.

Windowless launch guidance lives here rather than in the package initializer:
`no_window_kwargs` selects captured headless children; `detached_kwargs` and
`windowless_daemon_kwargs` serve explicitly owned durable lifetimes.
`windowless_python`/`windowless_python_env` preserve the selected GUI interpreter's
venv, and `direct_python` avoids a Windows venv redirector while preserving
console interpreter context. `spawn_daemon` owns durable cwd/log and launch
identity. Off Windows, captured children inherit the session and detached work
selects a new one. Synchronous package imports remain asyncio-free.
Finite containment helpers remain self-contained in `__init__.py` for minimal
single-file lifecycle consumers; release vendoring remains byte-identical.

`run_caller_owned(..., binary=True)` returns exact captured stdout/stderr bytes,
including invalid UTF-8, NUL and unchanged CR/LF sequences. Its default remains
strict UTF-8 text with the existing newline normalization. Both modes retain the
same raw-byte stream budgets, caller lifetime and confirmed cleanup; binary
output is encoded only inside the private POSIX completion transport.

The internal POSIX Python controller explicitly disables bytecode writes with
`-B`, including when isolated mode ignores inherited Python environment settings.
This does not change the requested command's interpreter arguments or bytecode
policy.

Optional `input_bytes=...` preserves binary stdin through that same bounded
native owner (including the POSIX guardian frame). Byte input requires binary
capture and cannot be combined with `input_text`; stream/frame limits and native
settlement remain unchanged. The default UTF-8 text input path is unchanged.
Inputs whose encoded bytes cannot fit the existing frame limit are refused
before base64 allocation; the final frame check still accounts for JSON overhead.

`run_caller_owned(..., on_settled=callback)` optionally reports positive native
scope settlement, separately from execution success. The callback runs once
after known pre-launch preparation refusal, or after the entire strict Windows
Job / unreaped POSIX group has been retired and confirmed. It also runs when
timeout, output limits or invalid UTF-8 preserve an exception after that boundary.
Unconfirmed cleanup or an ambiguous spawn failure does not notify. Exceptions
retain their existing types and details; notification never manufactures a
completed result. Consumers must separately confirm their own authority and
borrowed obligations before using this proof to release a durable fence.
The callback is synchronous and should perform only bounded bookkeeping.

Optional `cwd` and `env` select the native child context without changing the
caller's working directory or environment. The POSIX guardian inherits that
context through its native spawn; it is not added to the execution protocol or
logged. Windows uses the same strict owned Job. Omitting both retains the
existing inherited-context behavior, stream budgets and caller-death cleanup.

`run_installation_owned()` is the explicit boundary for a trusted canonical
installer or service transition that must start durable product daemons. It
accepts the same optional `cwd` and `env` child context without mutating the
caller. It retains the same output budgets, caller-owned cleanup and settlement
callback, but its Windows Job
permits explicit daemon breakaway. Ordinary descendants remain contained and
are retired before settlement; deliberately detached daemons belong to their
own service lifecycle, not that settlement proof. An external restrictive Job
still prevents escape. Contained tests suppress the exception. Ordinary tools
continue to use strict `run_caller_owned()`; this is not a fallback or permission
to detach bounded helpers, register tasks or elevate. A trusted
daemon-lifecycle protocol call, such as an external runtime driver that
declares `owns_relay`, may pass bounded stdin through the optional
`input_text`; containment of ordinary descendants and contained tests is
unchanged. Captured text output on `run_installation_owned()` defaults to
UTF-8 replacement decoding (`errors="replace"`) so localized non-UTF-8 child
installer output on non-UTF-8 Windows code pages preserves the real exit status
and diagnostics instead of raising `UnicodeDecodeError`; callers parsing strict
structured protocols may pass `errors="strict"`. Ordinary `run_caller_owned()`
keeps `errors="strict"` by default and accepts an explicit decode error handler
from `{"strict", "replace", "ignore", "backslashreplace"}` for captured text
output only (not stdin, timeout evidence, binary capture, or locale
transcoding).

`agent_procutil.startup.StartupClock` separates receipt-time communication
silence from a fixed startup lifetime. `StartupTimeouts` defaults to 30 seconds
of silence, 300 seconds of startup grace and a 60-second expected startup
latency. Every target update can renew contact without understanding its
meaning; local timers and cached metadata cannot. `mark_ready()` ends startup
observation, not a later turn. Expiry returns its clock, elapsed time, silence
and last phase; this pure observer never grants cancellation or replay rights.

`agent_procutil.streaming.communicate_progress()` incrementally forwards
`(stream_name, bytes)` from an existing async process while preserving captured
stdout/stderr and stdin framing. The caller still owns process creation,
execution budgets, cancellation and descendant cleanup. This helper is not a
new launcher or a permission to terminate work on communication silence.

Minimal lifecycle bundles may copy only `agent_procutil/__init__.py` and load
it directly, with or without registering the module in `sys.modules`.
The short-lived containment helpers and their typed process-creation errors
remain self-contained. Bundles calling `python_cache_args` also carry the
canonical sibling `python_cache.py`; calling `spawn_daemon` requires the full
package.
Job-scope construction and lazy native accounting also belong to that single
file. The full-package scope and ABI adapters delegate to the same primitives;
minimal consumers do not need sibling modules to start or retire a finite child.

`agent_procutil.owned_process.run_owned()` executes a finite command with
captured UTF-8 output, optional `input_text`, and a required positive `timeout`.
It retains strict Windows Job ownership or an unreaped POSIX session/group
leader until descendant cleanup finishes. Completion, timeout and cancellation
share that cleanup boundary. Windows stdin writing has independent absolute
deadline supervision; supervision and pipe-reader threads finish before return.
Unsupported or lost custody fails visibly rather than signalling a reused ID.

On POSIX, callable SIGINT/SIGTERM handlers are deferred through native child creation and process-group cleanup, then restored and replayed after custody is established or cleanup is confirmed. Ignored and default signal dispositions are not changed. A brief mask protects handler restoration only, never child creation, so the guard does not pass a blocked signal mask to children. An unconfirmed-cleanup error retains priority over a pending interrupt.

An explicitly contained worker may call `require_contained_worker()` and launch
nested peers with `inherit_process_group=True`. Kernel checks require Windows
Job membership or the worker's own POSIX session/group root; an environment flag
is not evidence. Windows producers enforce strict limits using their retained
Job handle at suspended spawn, not an ambiguous NULL-Job limit query in a nested
worker. Borrowed POSIX children stay in the outer
group and are individually retired before reaping. Their outer supervisor owns
the final group sweep, including descendants, before reporting whole-scope
completion. Standalone entry points must supervise that worker with the default
owned-root mode, not assume ambient containment. This is a lifetime contract,
not application-level authorization.

## Native Linux child handoff

`agent_procutil.native_child.NativeChildCustody(pid)` adopts an actual direct,
unreaped Linux child after its original native parent deliberately execs the
selected Python interpreter. Admission requires default `SIGCHLD`, a matching
kernel pidfd and the child's own session/group leadership. It does not create
a `Popen`, reopen an arbitrary persisted PID, launch a process, or confer
installation authority. A native launcher must keep the child alive until
handoff; a shell may already have reaped a child that exited earlier.

Keep the returned custody on its adopting process and thread. Duplicate
adoption refuses, and a fork child closes its inherited pidfd without gaining
parent-child authority. `assert_owned()` rechecks the kernel relationship.
`retire()` kills and confirms the same pinned group through the existing
owned-process machinery, then reaps its original child and returns that root's
native status. An already-exited but unreaped root remains admissible.
Idempotent retirement does not repeat signalling. A root exit status alone
does not attest successful prerequisite acquisition or installation.

On `NativeChildCleanupError`, retain its `custody` and the application's
interrupted fence; the root stays unreaped until positive group settlement.
Retrying observation of that same custody is not permission to repeat the
application operation. External reaping, changed signal disposition or
unavailable kernel identity refuses rather than signalling an unproved group.
As with the existing POSIX owned-process contract, descendants must remain in
the original group; this is not a cgroup or privileged escape-containment API.
Linux native handoff tests do not qualify a complete Python-free producer,
caller-loss acquisition, macOS, fresh-host installation or rollout.

The packaged `native_owned.sh` supplies the pre-Python half:
`start_native_owned_process <private-directory> <log> <timeout-seconds> <argv...>`
starts one direct session child, and `wait_native_owned_process <seconds>`
observes its bounded completion frame. The actual parent keeps the only
lifetime writer on FD 8 across deliberate exec; acquisition descendants never
inherit it or FD 9. EOF or timeout retires the guardian's own live group.
The leader stays alive after its command exits so Bash cannot reap it before
`NativeChildCustody` adoption. Keep FD 8 until that custody positively retires
the group; the command's frame alone does not certify settlement. These
helpers reserve FDs 5-8 and require non-interactive Bash with job control off.

Without an exec handoff, `settle_native_owned_process <seconds>`
closes the native lifetime writer, then waits for two empty Linux group
observations within its deadline before reaping the original child. The
existing guardian still performs all signalling from inside its own live
group. The observer never signals a numeric group after Bash may have reaped
the leader. Disappeared proc records, including successful empty reads after
exit, are skipped; still-live unreadable or malformed records keep observation
uncertain until the same deadline. Two complete empty observations with self
visibility are required. Uncertainty or a nonempty deadline refuses settlement.
`native_owned.sh --wait-group-settlement <group> <seconds>` exposes that same
read-only observation for an exec successor whose Python custody admission
failed. Neither observer is a replacement process owner or authority to adopt
an arbitrary saved PID. Keep failure cleanup inside the caller's total budget.

`native_daemon.sh` provides `start_native_daemon <script> <working-directory>
<log> <arguments...>`, the Bash application frontend of the canonical
POSIX daemon launch. It uses a new session with redirected stdio, closes
unrelated inherited descriptors and acknowledges the admitted application's
actual process identity before executing the selected script. With
`COPILOT_EXTENSIONS_TEST_CONTAINED=1`, it preserves the caller's group instead.
`__native_daemon_pid` is only a live launch observation, never persisted
application custody or a completion receipt. The optional leading
`--admission-deadline <seconds>` accepts an absolute Linux `/proc/uptime`
deadline. It bounds the readiness handshake by the remaining caller budget,
never more than the existing fifteen-second default. An expired deadline
refuses before launch; expiry after launch closes only the admission channel,
not the independently owned supervisor. Callers reserve their own response and
channel-cleanup time and reconcile any unacknowledged launch through its owner.
Neither helper supplies cgroup
escape, an installation queue or macOS admission.
`__native_daemon_wait_pid` separately identifies the launcher's direct,
waitable child. A synchronous observer waits that child for the native exit
status; the admitted application can instead be a grandchild of the disposable
lifecycle supervisor. Waiting the application PID with Bash `wait` is not valid
in that case. Installation callers still own their durable receipt/result and
must not interpret either PID as request acceptance.

## Caller-owned interactive completion

`native_capture.sh` supplies `capture_native_process <seconds> <argv...>` for a
dedicated Linux/macOS pre-Python launcher, including the system Bash 3.2.
Call it directly, not inside command substitution: it returns the command's
status and places captured stdout in `__native_capture_output`. Stderr remains
the caller's. FDs 5-9 and job control must be unused; EXIT/HUP/INT/TERM must
have no active handlers. Inherited ignored signal dispositions are retained,
including SIGINT for a background engine. The child protocol disables inherited
errexit so failed lookups, EOF and timeout still reach their cleanup/status path.
Setup installs cancellation protection before allocation, defers signals only
until resource assignments are known, then honors them before guardian handoff.
Once the child starts, its lifetime owner takes over settlement.
The helper temporarily enables monitor mode to create a private process group;
the application still execs in the original foreground launcher after capture.

A finite in-group guardian holds the original group leader alive. Caller
termination, lost lifetime writer or the admission deadline retires that same
group, with a one-second TERM grace before KILL. Completed commands need no
grace. Only the guardian sends terminating signals, to its own live group,
never a saved numeric identity. Two consecutive absent-group kernel null-signal
probes precede reaping and return. A transient permission error resets that
count and retries observation within the original five-second deadline.
Persistent permission errors or unknown errors never count as absence.
This needs neither a process-table scan nor a potentially privileged `ps` child.
Unconfirmed settlement refuses with status 125 and never invokes the application.
Its diagnostic distinguishes an unavailable group observation, a still-present
group at the cleanup deadline and retained private files; none is success.
Ordinary timeout returns 124; cancellation retains the conventional signal exit
status. The guardian unlinks its private files before retiring, even when the
caller dies after release. A pre-opened caller descriptor retains unread stdout
without retaining a named file or cleanup marker. This is finite prerequisite capture, not daemon
admission, session detachment or authority to retire an unrelated process.

`interactive.run_interactive(argv, env=...)` runs a foreground command and
returns its exit status. Use it after an
interactive UI has returned, not on the UI's first-paint path. It requires
the main thread and settles owned descendants before returning, including on
Ctrl-C (130) or caller death. Cleanup failure raises `OwnedCleanupError` with
retained process/Job custody rather than claiming completion.
Normal exit codes are preserved; POSIX signal termination uses `128 + signal`,
and Windows' native control-C status maps to 130 rather than a wrapped CLI code.

Windows requires suspended assignment to a kill-on-close Job and confirms
Job termination. Linux and macOS use a finite guardian with a private session.
With a caller terminal, it owns a separate PTY: bytes and resize events are
relayed, the completion terminal-device identity changes, and redirected
non-TTY streams remain inherited rather than entering the relay. The caller's
absent standard streams map to the null device, and private descriptors stay
above fd 2 so those mappings cannot overwrite control pipes. The caller's
terminal attributes are restored when the caller unwinds. Default SIGHUP,
SIGTERM and SIGQUIT dispositions unwind cleanup before re-delivering the
original signal; ignored and custom dispositions remain unchanged. An
uncatchable SIGKILL cannot restore the caller's terminal modes, although the
guardian still retires its descendants. A start gate precedes command
execution and the command has its own foreground group inside that session.
Control/status pipes remain separate from terminal data.
Relay buffers are bounded. After owned-session settlement, terminal output
drains under a two-second no-progress deadline rather than a total-output
deadline; continuous progress does not discard a large command's tail.
The relay continues bounded nonblocking output progress while waiting for
settlement, so BSD terminal closure cannot wait on its paused master consumer.

Retirement covers every ordinary job group in the private session, not just
the initial group. Kernel `setpgroup` admission places owned child anchors only
in that session; unreaped anchors pin group IDs through signalling. The caller
retains the guardian unreaped until a whole-session census confirms no live
members. A permission failure or partial census is not settlement.
Stopped commands suspend the caller's foreground job group, including a shell
wrapper, for normal suspend/resume. Without a
controlling terminal, a stopped command fails explicitly and is cleaned up
instead of signalling an unrelated parent group.
Foreground ownership and terminal attributes are restored on exit;
an unrelated foreground owner is never replaced.

This is a finite post-UI relay and custody helper, not a shared terminal server
or daemon. Workloads that explicitly detach into another session through
managed lifecycle APIs remain outside its scope. The noninteractive streaming
API below is preferred for
bounded captured commands. `tests/test_interactive.py` covers strict Windows
teardown plus native descendant and POSIX controlling-terminal behavior.
`tests/test_interactive_session_native.py` additionally exercises an actual
interactive shell with separate job groups, redirected JSON stdout and the
managed-detachment exemption.
The `interactive_completion=true` selector in the manual
`installation-context-acceptance.yml` lane runs this focused packet on Linux,
macOS and Windows; it does not widen required unit-only PR CI.

## Opt-in asynchronous foreground custody

`async_foreground.require_foreground_custody()` checks the Linux pidfd,
main-thread and default-SIGCHLD requirements before native creation.
`await AsyncForegroundProcess.start(argv, cwd=..., env=..., before_exec=...)`
uses the existing private-session guardian, PTY and caller-lifetime pipe.
The original native command stays gated until its actual PID/pidfd is retained
and the optional synchronous admission callback succeeds. `pid` is the native
child, not the guardian. Redirected streams remain inherited.
An overlapping terminal-backed start in the same process refuses before taking
another mode snapshot; ownership remains held through restoration and close.
Readiness and output drainage accept valid descriptors above the `select()` range.

`native_scope` is an opaque in-process token issued only after the original
guardian and validated native pidfd are retained, before `before_exec` admission.
Keep that token alongside the exact provider object. `scope_settled(token)`
returns `True` only after successful owned cleanup, including the guardian's
settlement receipt, independent confirmation and terminal/resource disposal.
Missing or foreign tokens and incomplete/failed cleanup return `None` (unknown).
Reading either callable performs no OS query, wait, termination or confirmation;
`retirement_started` alone cannot qualify this result. A successful bounded
cleanup retry may publish settlement only with the original retained receipt.
The token remains stable after disposal, but is not a numeric handle, a
serializable recovery descriptor or a post-loss reacquisition mechanism.
Environment, boot, conversation, current source and authority mapping remain
the original caller's separate responsibility; this API supplies none of them.

`wait()` returns the native exit status only after whole-session settlement and
terminal restoration. `terminate()` closes the original lifetime channel and
awaits that same cleanup. Cancelled waiters do not cancel the retained cleanup;
callers still explicitly terminate their owned foreground scope on unwind.
Failed settlement raises `OwnedCleanupError` retaining the original guardian,
provider resources and bounded retry, not permission to signal a numeric PID.
Confirmation or output-drain failure still restores caller terminal modes while
retaining unresolved custody and descriptors; a restoration failure is preserved
in the cleanup error chain. Retry output drainage honors the caller's absolute
deadline even while bytes continue progressing.
Managed detachment outside the private session keeps the existing exemption.

The guardian's opt-in receipt reports **settlement**, not early acceptance of a
whole-scope stop. `retirement_started` therefore remains false until the receipt
and an independent whole-session confirmation. Root pidfd signalling, scheduling
cleanup or writing a pipe cannot mark SDK EOF as expected. An earlier unexplained
observation must stay irreversible; this provider alone is not proof of auth-wait
recovery. The Driver's POSIX source-auth receiver remains unsupported until its
actual expiry, renewal and same-session flow is independently qualified.
Windows and macOS refuse this new API; existing `run_interactive` behavior is
unchanged. Abrupt caller death still triggers the existing guardian, while an
uncatchable signal cannot restore the caller's terminal modes.

## Caller-owned native execution with streaming limits

An ordinary synchronous caller that also needs caller-death cleanup uses the
explicit opt-in API:

Durable adapters may call `owned_process.require_caller_owned_support()` before
claiming effects to validate native observation. On Linux, pidfds come from
`os.pidfd_open` when provided, or the native libc entry point when a Python
build omits that optional wrapper. Both paths retain the same kernel descriptor,
identity check and group-exit observation; neither falls back to numeric-PID
liveness. Missing native support remains an explicit failure before spawning.
Admission uses the executor's same unreaped-child and default-`SIGCHLD`
prerequisites, so an incompatible signal disposition also refuses before claim.

```python
from agent_procutil.owned_process import run_caller_owned

result = run_caller_owned(
    argv,
    timeout=15,
    max_stdout_bytes=1024 * 1024,
    max_stderr_bytes=64 * 1024,
    input_text=request,
    capture=True,
)
```

Both byte budgets are required positive integers. They count raw bytes while
stdout and stderr drain concurrently, before buffering or strict UTF-8 decoding.
Arguments containing NUL characters refuse before spawning on both platforms.
The result is `subprocess.CompletedProcess`-compatible, with the original
command's return code and separate, newline-normalized text streams. With
`capture=False`, both captured pipes are discarded and returned as `None`.
Passing an optional `stdout_fd` (an open writable descriptor `> 2`) redirects
the child's stdout directly to that borrowed descriptor instead of a captured
pipe: it bypasses `max_stdout_bytes`, writes directly even when `capture=False`,
and returns `result.stdout is None` while `stderr` retains its live
`max_stderr_bytes` `OutputLimitExceeded` bound. The caller retains ownership of
`stdout_fd` and must keep it open until `run_caller_owned` returns. No
successful partial result, silent truncation or automatic retry is supplied.

Windows creates the suspended target atomically in its strict non-breakaway Job
using `PROC_THREAD_ATTRIBUTE_JOB_LIST`; caller death before resume therefore
cannot leave an unassigned suspended target.
Input writing and bounded output draining remain deadline-supervised together;
the Job must report zero active processes and pipe workers must settle before
completion or an output-limit error.
Zero active accounting alone is not a member-handle exit witness. Retirement
pins current members before termination and waits for their native exit within
the same cleanup budget. Birth counters fence the census; an unstable census,
late unpinned birth, failed query or unconfirmed member exit remains a cleanup
error, never a successful partial completion.
Unconfirmed retirement retains its query Job and pinned member handles on the
cleanup error's Job owner. The retained Windows process's
`retire_job(error.job, timeout)` retries those same native exit witnesses;
it does not substitute a fresh census after the original Job handle closed.
An incomplete census or an unpinned birth remains a failure, not a retry that
silently discards unknown descendants.
Worker setup and startup stay inside that boundary, including interruption
before a launched thread has assigned its identity.
Normal early stdin closure preserves the target's result; unexpected input
errors remain explicit.

Native POSIX caller-death execution uses Linux `pidfd_open` and readable `/proc`
pidfd identity, or macOS `kqueue` process-exit events and `libproc` group census.
Both require unreaped-child/default-SIGCHLD custody. Unsupported native API
prerequisites refuse before target launch. macOS capability admission queries
the current process's native identity and confirms its membership in a bounded
group listing, without inspecting unrelated processes in the inherited group.
Missing or malformed self identity/membership refuses before spawn; this is
separate from the strict owned-group census used for cleanup.
macOS uses native `waitid(WNOWAIT)`
even on Python versions that do not expose it; Linux retains its Python/native
pidfd path. One finite
helper owns its session/group before starting the target in that inherited
scope. A dedicated lifetime writer belongs only to the caller; EOF, including
caller `SIGTERM`/`SIGKILL`, retires that group. Synchronized fork callbacks close
active lifetime writers in unrelated fork children as well as excluding them
from exec inheritance. The caller retains unreaped custody
of the helper through the final group sweep and native exit confirmation before
reporting completion. On macOS the guardian registers `EVFILT_PROC/NOTE_EXIT`
against its still-live direct parent, checking parent identity on both sides of
registration; reparenting or a native observation error refuses or retires the
scope. `libproc` confirms there are no live members of the pinned group before
its original leader is reaped. Individual census PIDs are never signalled.
No caller pre-wrapping, persistent daemon,
per-session subscription worker, network endpoint or sibling runtime is needed.
The helper imports only the caller's selected canonical package under isolated
Python, not an ambient CWD or `PYTHONPATH` fallback.

This is native process-group/Job lifetime ownership, not an application
authorization or hostile-code sandbox. POSIX descendants must remain in the
inherited group; deliberate session/group escape, privilege changes and
cross-kernel execution require their own supported owner rather than a claimed
native-tree guarantee.

`tests/test_darwin_caller_owned.py` covers native API construction, parent
identity changes, unavailable observations and wrong-member identities with
synthetic ABI results on every host. Its macOS-only checks exercise actual
kernel construction, bounded execution and abrupt caller death with a finite
target and descendant. Skips on other hosts are not macOS execution evidence.

The complete argument/input control request is limited to 16 MiB. POSIX
completion frames are separately bounded from the declared stream budgets,
with a 64-KiB control-stderr ceiling. Failures remain explicit:

- `OutputLimitExceeded` exposes `stream` and `limit` only after confirmed
  cleanup; its default text never includes captured content.
- `subprocess.TimeoutExpired` retains the original command and timeout;
  interruption also goes through the owned cleanup boundary.
- `OwnedCleanupError` means cleanup is unconfirmed, not that a partial command
  succeeded. It retains the exact `process` and optional `job` custody for the
  owner; retain that evidence rather than reaping an unconfirmed group or
  replaying the operation.
- Invalid input, unsupported custody, malformed completion and invalid UTF-8
  refuse visibly. Native OS errors do not assert that no target effect occurred.

Existing `run_owned()` arguments, default behavior, borrowed-scope kernel checks
and daemon launchers are unchanged.

The focused contracts are in `tests/test_caller_owned.py`; the explicit manual
native lane is `tests/test_caller_owned_native.py`. Prepare the library's `dev`
dependencies, then run these selections through the repository's bounded test
supervisor with the normal 30-second item and 300-second group limits. The native
execution cases are gated to Windows/Linux; input validation and mocked
contracts remain portable, with explicit refusal coverage for unsupported POSIX.
The native
lane builds and installs an offline wheel, removes its source fixture, and
executes actual installed interpreters. Two cycles per scenario cover caller
death (including pre-resume Windows startup and a surviving unrelated Linux
fork child), interruption, blocked input, timeout, both stream overflows and normal
return. Birth-pinned process handles/pidfds observe exit before observer cleanup;
returning callers also check exit before recording their result. Windows checks
visible windows and foreground transitions. These native cases are not added
unconditionally to required PR CI, and are not installed service/client adoption
evidence.

## Launching a resident daemon: `spawn_daemon`

### Attributable instances and explicit test lifetime

`agent_procutil.daemon_instances` is the shared filesystem lifecycle owner.
It does not require an installer record, a running sibling service, a new
singleton election, or an installed-package identity. Source paths are
first-class provenance. Import and inspection never reconcile or start a service.

```python
from pathlib import Path
from agent_procutil.daemon_instances import (
    DaemonInstanceSpec, daemon_entrypoint, daemon_test_lifecycle,
)

@daemon_entrypoint("example", source=__file__, runtime_root=runtime_home, purpose="production")
async def serve():
    await run_server()

with daemon_test_lifecycle(owner="example-test", registry_root=test_registry) as overlay:
    # Pass overlay to the actual test process; its lifecycle owner renews it.
    test_env = {**base_env, **overlay}
```

The entrypoint decorator retains admission across synchronous and asynchronous
bodies. `runtime_root` may also be a resolver receiving the decorated callable's
arguments. Nested admission in one process shares a reference-counted receipt.
Production admission starts no expiry thread or extra containment Job.
Raw admission/decorators default to **no purpose**, not protected production.
Without an inherited reservation or actual test-lifecycle declaration they
refuse before application work. A named production service entrypoint declares
`purpose="production"` explicitly; a source pathname by itself is not that
declaration. Zipapp provenance records the verified real archive plus its
existing source member rather than pretending the virtual member is a file.

Pass `instance=DaemonInstanceSpec(service, runtime_root, source, ...)` to
`spawn_daemon`. It reserves before creation, carries a locator into startup
admission, binds native birth identity, and returns `process.instance_receipt`.
`spawn_instance(argv, instance=spec, popen=None, **kwargs)` supplies the same
tracking for an existing raw/callback spawn without changing stdio or detachment.
For a manually controlled spawn, use `reserve_instance`, `instance_environment`,
and `bind_instance`; cancel only a **positively refused** creation through
`cancel_instance_reservation(..., creation_refused=True)`. Lost responses and
uncertain cleanup retain the original record.

On Windows, runtime and registry roots accept native DOS short-name aliases
for the same plain directories. Name expansion does not follow junctions or
symbolic links: redirected roots or ancestors and parent traversal remain
refused before creation below them. This does not grant cleanup authority.

An automatic executable provenance is never a library-file fallback. POSIX
lookup uses the actual child environment's `PATH` (including its default when
absent), resolving relative entries/paths against the child cwd. Multiple
distinct executable targets require an explicit instance rather than guessing
which execution-error fallback succeeds. Windows automatic provenance requires
an existing, fully qualified `.exe`/`.com`: `CreateProcess` search does not use
the child's replacement `PATH`/cwd, so a bare Windows command requires an
explicit instance. Normalized Python provenance names the actual executable.

Positive creation refusals cancel only an unconsumed no-PID reservation.
Broker failures distinguish no target creation, staged-but-unadmitted children,
and possibly started work. Only a confirmed pre-admission exit may settle its
tracking record without an application-file cleanup. Unknown exit, identity,
custody or started effects preserve the original receipt and never trigger an
automatic replay. Commit failure carries `instance_receipt` for recovery.

`spawn_finite_worker(argv, instance=spec, **spawn_daemon_kwargs)` declares
`spec.lifecycle="finite-worker"` and retains the same headless/broker lifetime
policy. Production finite workers have **no TTL**. Their Python shim records
`finished` work closure even after the creator exits; this is not a claim that a
process observed its own kernel exit. The same explicit cleanup/backstop settles
only the control record after exact process-birth exit is observed. It never
stops live production finite work or deletes its production artifacts, and
uncertain launch/protected records continue to hold.

Production purpose has no lease. Explicit `unattended-test` purpose defaults to
`DaemonLeasePolicy(ttl_seconds=600, max_lifetime_seconds=14400)`. Interactive
tests must supply their own finite pause-tolerant policy; temporary pathnames,
pytest metadata, and agent-turn activity never select a test policy.
`daemon_test_lifecycle` yields an explicit environment declaration, not a shared
single-use instance. Each child reserves separately. The actual owner process
renews only its run, and its context teardown is the primary cleanup path.
A daemon does not renew itself. Renewal cannot revive expiry or extend the
immutable maximum lifetime.

Leased Python commands receive same-process startup admission before application
code. Windows venv redirectors are bypassed using `direct_python`, retaining
venv imports. The child observes expiry independently of its launcher;
Windows disposable children establish a kill-on-close descendant Job.
Ordinary contained tests prohibit breakaway. Explicit non-contained native
lifetime fixtures permit an independently admitted, separately leased daemon
to break away and survive its earlier frontend's exit. Bounded children remain
caller-owned. Such fixtures still require every caller Job to close, retained
native identity/exit evidence, renewal and exact instance cleanup; this is not
permission to launch an untracked detached test process.
The disposable PowerShell shell guard applies the same policy to its own
expiry Job: kill-on-close remains mandatory, while explicitly non-contained
mode permits independently admitted daemon breakaway. It does not change any
caller Job's limits or let bounded descendants escape.
One local lifecycle thread handles renewal/expiry per process.

The optional [finite native bootstrap receiver](docs/native-bootstrap.md)
preserves this inventory before an explicitly admitted Windows foundation has
an interpreter. It is a bounded receiving protocol, not an automatic fallback,
new launcher or consumer qualification.

The default discovery root comes from the OS user's profile rather than an
isolated `HOME`. Explicit test roots are supported. Schema 1 stores private,
bounded `.instance` files containing `key<TAB>base64(UTF-8 value)` lines and
per-instance `.lock` files. Windows uses the existing byte-lock offset
`1 << 30`; Linux uses whole-file `flock`. Native birth tokens retain raw Windows
creation FILETIME, Linux boot/namespace/start ticks, or Darwin start tuples.
Normal Windows path IDs use raw 64-bit volume/128-bit file identity consistently
across Python versions. Explicit native-bootstrap records instead tag their
paired NTFS volume-serial/file-index representation; no identity is silently
truncated. The registry stores no argv tails, credentials or environment dumps.

`cleanup_instance(receipt)` returns `InstanceCleanupResult(instance_id, status,
reason, removed)`, with status `settled`, `held`, `live`, or `missing`. It never
signals an unproved numeric PID. Reused/unknown identities, redirected or changed
paths, protected work and unknown launch outcomes hold. A guard may declare
individual already-created lifecycle files using `add_artifact`; cleanup does
not recursively delete runtime roots, source, installed code, undeclared logs,
or retained evidence. Canonical lock files remain to prevent split custody.
An optional absolute monotonic `deadline` bounds exact cleanup without a new
timeout, and `runtime_root` limits it to the original registered runtime.
Neither option adds termination authority. An application that has separately
retired its original service can use `terminate=False` to settle only its
registered lifecycle files; nonsettled results must remain explicit.
For read-only discovery, `daemon_observation.publish_file_observation(receipt,
name, path)` records an existing file's canonical locator only when the running
record belongs to the current process. The bounded observation namespace neither
changes `runtime_root` nor declares a lifecycle artifact, renews a lease or grants
cleanup authority. `observe_instances` retains the ordinary inspection API and
adds exact process-birth observations without signaling or cleanup.
An existing code/config directory may be a borrowed, read-only metadata anchor,
including a root-owned container payload. Recording its identity does not confer
ownership or deletion authority. Registry entries and individually declared
artifacts still require current-user ownership and exact file identity. Missing
explicit runtime directories may be created privately as admission metadata;
callers avoiding business-state creation should use an existing anchor.

On Windows, new private inventory directories, lock entries and record/cursor
staging files receive the current token **user** as owner at creation time.
The protected private-mode descriptor retains user, SYSTEM and Administrators
access; it does not depend on a launcher's token default owner. Native Python
and a Bash child can therefore share the same user-owned inventory even when
their default owners differ. Existing entries are not reowned or migrated,
current-token ownership admission is unchanged, and borrowed runtime anchors
remain read-only metadata. Private creation, lock sharing, binary record bytes
and noninheritance retain their existing behavior. Portable registry imports
still load no native bindings; Windows descriptor types are initialized lazily.

Read-only record and reconcile-cursor snapshots share read, write and delete
access on Windows, without acquiring write or delete rights. Publication uses
`FileRenameInfoEx` with replace-existing and POSIX semantics: an open snapshot
keeps its old bytes while subsequent opens see the complete replacement.
Unsupported atomic rename or denied delete sharing fails without unlink-first
or in-place-write fallback. Ownership, no-indirection, file-identity and byte
bounds remain enforced; lock entries keep their existing sharing policy.

`reconcile_instances(registry_root=None, limit=128, max_seconds=5,
terminate=False, runtime_root=None)` is an explicit backstop for **expired
disposable** instances and observed-exit finite control records. It never
signals a live process by default: expired live instances remain held, including
their supervisors. Explicit lifecycle owners may opt into `terminate=True`;
that retains the existing identity, lease, protection and self-cleanup checks.
On Windows, if termination is denied after the process identity is verified,
cleanup waits for exit on that same handle within the remaining stop budget.
Without observed exit it preserves the refusal and leaves the record held.
Resident production records are preserved unless their own guard marked them
`finished` (see below); unexpired disposable records are preserved.
An optional absolute, unredirected `runtime_root` selects only records with that
exact runtime anchor, not other installations or nested anchors. Cleanup checks
the scope again under the instance lock before process queries or mutations.
No import, status, lookup or session-start
routine invokes it implicitly. The module CLI offers `inspect` and `reconcile`
with `--registry-root`, `--limit`, `--max-seconds`, `--runtime-root` and the
explicit `--terminate` opt-in. `cleanup_instance` remains an explicit
lifecycle-owner operation with its existing termination default.
Installer adapters require their addressed runtime root, always select
termination-free reconciliation and defer cleanup when scope is missing.
Already-exited owned artifacts may be settled; live, protected, uncertain,
foreign-runtime and resident-production records retain their existing holds.
The additional finite-production control-record case requires observed native
exit and never inherits disposable-artifact reclamation authority.
A resident production record that its own guard marked `finished` is likewise
collectable only as a control record: collection requires observed native exit
(and a dead supervisor with settled descendants when supervised), never stops a
process and never removes the resident's declared artifacts. Collection skips
other resident states, including crash-stale `running` records, protected work and
spawn failures. This bounds registry growth from clean resident restarts.
Collectors resume lexicographically after the last visited canonical instance
key and wrap at EOF, so protected, unexpired and held rows cannot permanently
starve later entries. Count and whole-call time bounds still apply. The same
owned inventory contains `.reconcile.lock` and atomically published
`.reconcile.cursor`; all bindings use the ASCII header
`copilot-daemon-reconcile-v1`, newline, an empty or 32-lowercase-hex key, and a
final newline. This is progress metadata, not an instance or ownership grant.
Nonblocking collector custody serializes cursor advancement across bindings.
Missing inventories remain absent; empty inventories create no progress files.
Invalid, redirected, inaccessible or foreign controls fail visibly without
repair. Inspection never advances the cursor.

The PowerShell binding is `daemon_instances.ps1`, with
`New-DaemonInstanceReservation`, `Set-DaemonInstanceProcess`, `Enter-DaemonInstance`,
`Exit-DaemonInstance`, and `Invoke-DaemonInstanceReconcile`. Bash exposes
`new_daemon_instance_reservation`, `enter_daemon_instance`,
`run_daemon_instance`, and `reconcile_daemon_instances`. Both use the same record
protocol. Linux supervision and cleanup use the shared standard-library Python
implementation; the package is a pure Python wheel with no custom native
executable or compiler build hook. Production shell admission still executes
the application directly. Disposable shell supervision and reconciliation
require Python 3.10 or newer through the caller's explicit absolute
`COPILOT_EXTENSIONS_DAEMON_PYTHON` binding. Missing, empty or relative bindings
refuse without discovering Python on PATH. The installer reconciliation
producer supplies its prepared managed selection; this lower-level binding
does not insert another resolver or process owner. They invoke the deterministic package/payload-local
`daemon_instance_runtime.pyz` source archive with `-I -S -B`, so filesystem
custody covers the complete import closure rather than just one entry script.
The archive contains only canonical `.py` files, not bytecode or native code;
`tools/sync-versioned-runtime.py --only-installer-instances` publishes it beside
the source-only installer adapters with non-group-writable permissions.
The asynchronous foreground API ships in the installed wheel, not this
bootstrap archive.

The PowerShell facade accepts `-RuntimeRoot` and `-Terminate` (default `$false`).
Bash accepts `reconcile_daemon_instances <limit> <seconds> <registry-root>
<runtime-root> <terminate>`, with `false` as the termination default.
New native callers query the executing helper's read-only `reconcile-contract`
before cleanup: contract version 1 requires termination-policy and runtime-scope
support. The Bash wrapper also declares `daemon_instance_reconcile_contract`;
installer PowerShell adapters check the loaded facade's parameters before
calling it. Bash installer adapters clear inherited contract and reconciliation
functions in their private subshell before loading the addressed helper; only
that helper's definitions may authorize cleanup. An inherited read-only function
that cannot be cleared safely defers the optional backstop without changing the
caller's bindings. Legacy or rolled-back helpers that cannot enforce these requirements
defer reconciliation before any cleanup request, without replaying an unscoped
or termination-enabled fallback. Older callers remain syntactically accepted by
new providers but inherit the termination-free default. This intentional safety
correction affects reconciliation, not owner-driven lease supervision or cleanup.

The interpreter and selected source must have attributable filesystem custody.
Missing, redirected or writable helper inputs refuse rather than downloading
dependencies or substituting an ambient package. Linux requires kernel pidfds,
unreaped-child `waitid` observation and the existing libc subreaper interface.
Optional Python pidfd wrappers may be absent: the shared binding then calls
the existing libc interface through `ctypes`, without compiling a helper.
Owner loss, monotonic lease/hard deadlines and reparented-descendant settlement
retain the matched settlement witness. Linux disposable reservations use record
schema 2: `deadline_mono` and `hard_deadline_mono` are `CLOCK_MONOTONIC` timestamps,
and `clock_domain` binds them to the kernel boot and the current time namespace.
Reservation, renewal, admission, monitoring and collection use that same clock;
epoch fields are informational only. Wall-clock steps cannot extend or shorten
a committed renewal. A different boot/namespace, unavailable namespace identity,
or legacy schema-1 Linux disposable lease refuses admission/renewal and holds
live cleanup rather than guessing a conversion. Older readers reject schema 2;
finish disposable work under its original owner before upgrading or rolling
back. Production records remain schema 1 and never expire. A missing
facility refuses disposable admission or holds cleanup with diagnostics;
there is no numeric-PID signaling fallback. Windows uses the compiler-free
PowerShell instance adapter described above; its retained compiled process
launchers and actual native qualification remain separate gates. Darwin external
termination currently holds when kernel-pinned custody cannot be established.

Renewable expiry is decided from the current record while holding its mutation
lock. A contended inspection remains explicitly unknown until a current read
or the independent monotonic hard maximum; it is not evidence that a cached
lease expired. Linux shell collection budgets can exceed 300 seconds, while
each CLI process-stop attempt remains capped at 300 seconds.

Windows startup uses ordinary native creation and verifies the tracked
launcher-owned cleanup scopes described below. Legacy Task components remain
available only for explicit owned recovery/removal; normal constructors no
longer adopt them. Source qualification, Main release and authorized installed
rollout remain separate states.

A long-lived daemon (one started by an installer, a hook, a CLI or a cutover
and meant to outlive it) launches through one primitive instead of hand-built
`Popen` kwargs:

```python
from agent_procutil import spawn_daemon, windowless_python, windowless_python_env

proc = spawn_daemon(
    [windowless_python(), "-m", "my_daemon", "serve"],
    cwd=runtime_home,                      # required: runtime root or home dir
    log_path=runtime_home / "daemon.log",  # required: stdout+stderr appended
    env_overrides={"MY_TOKEN": token, **windowless_python_env()},
)
```

It composes the helpers above, so its flags never drift from them:

- **Windowless.** `DETACHED_PROCESS` by default; `console_children=True` uses
  the `windowless_daemon_kwargs()` host for daemons that keep spawning
  console-subsystem children. For a Python host in this mode, use
  `python, extra_env = direct_python(sys.executable)`, pass `python` in argv
  and layer `extra_env` into the child environment. This bypasses Windows venv
  redirectors so process control names the actual worker while retaining its
  venv imports. Opaque executable commands are not rewritten by `spawn_daemon`.
- **Escapes caller cleanup.** On Windows, a resident durable daemon
  (`breakaway=True`, the default, outside contained test mode) starts through
  the WMI durable launch: `Win32_Process.Create` runs a hidden bootstrap outside
  the caller's Jobs
  with the explicit environment block, cwd and log destinations (WMI inherits
  nothing), which creates the daemon suspended, pins PID and creation time,
  hands a process handle back and resumes it. The daemon is in none of the
  caller's Jobs and outside its process tree, so a tree kill or closing any
  caller kill-on-close Job does not end it; it still ends on explicit kill,
  sign-out or reboot. This is the reviewed decision for
  ThomasMichon/copilot-extensions#12117 and is reserved for processes that must
  outlive their launcher: installers starting their services, daemon
  self-restart, watchdog/supervisor restarts and a CLI ensuring its own backing
  daemon. CLI-to-CLI calls, bounded helpers and request/tool/test children keep
  ordinary creation and Jobs; WMI is never a general spawn fallback. The WMI
  route refuses a working directory longer than 258 UTF-16 units before
  launching PowerShell and reports the measured length without exposing the
  path. A native access-denial or insufficient-privilege result may carry a
  policy hint; other failures keep their original diagnostic without that
  suggestion. See
  `docs/patterns/windows-background-process-launch.md`.
  Finite workers keep native breakaway and start the Windows child suspended.
  Both paths use the canonical cleanup-scope checks before admission.
  Canonical Job producers
  assign fresh `Local\ce-owned-job-<uuid>` names and propagate the complete
  semicolon-separated chain in `COPILOT_EXTENSIONS_OWNED_JOB_SCOPES`, including
  strict outer scopes. Explicit child environment replacement cannot drop
  tracked ancestors. The daemon must be absent from every exact named Job,
  not merely its caller's immediate Job. Missing/malformed scopes or failed
  queries refuse admission. Temporary noninheritable query handles close
  before resume; only the original owners retain continuing Job handles.
  The daemon's environment drops the escaped chain. A retained restrictive
  outer Job is refused even when an inner Job permits breakaway.
  This guarantees escape from tracked launcher-owned cleanup scopes, not
  arbitrary unknown external supervisors; ambient Job membership alone is not
  a rejection. Native creation denial does not activate another mechanism.
  Unconfirmed exit retains process custody on `DaemonSpawnError.process` and
  prohibits replay. Only a settled refusal permits an explicitly requested
  `contained_fallback=True`, with a warning and log entry accepting the shorter
  lifetime. Explicit `breakaway=False` and contained tests stay contained and
  never use WMI.
  The returned process control (`WindowsDaemonProcess` for a WMI launch,
  otherwise `Popen`) controls the actual daemon. POSIX uses a new session.
- **Explicit cwd.** `cwd` must be an existing absolute directory and must not be
  inside an `installed-plugins` payload, either as given or once symlinks and
  junctions are resolved (`<runtime>/current -> .../installed-plugins/...` is
  refused). Never pass the caller's cwd: a long-lived process pins it, and
  every relative-path child breaks once that directory is removed. Because the
  daemon does not run from the caller's directory, make every path you pass in
  `argv` or the environment absolute.
- **Logged, never `DEVNULL`.** stdin is `DEVNULL`; stdout and stderr are
  appended to `log_path` (which must be absolute; it is never resolved against
  `cwd`, and like `cwd` it must not be inside a plugin payload, since the
  daemon holds it open) after a one-line launch header, and the parent closes
  its own copy of the handle before returning the `Popen`. The header records
  the cwd and the executable (`argv[0]`) only, never the rest of argv or the
  environment, since either may carry a token, password or credential URL.
  Pass an already-redacted `display="..."` label to add context to it. A
  daemon whose operators read its stderr from a separate file passes
  `stderr_log_path=` (validated, created and tightened exactly like
  `log_path`; the same path merges); the header and any breakaway note are
  then written to both logs.

`argv` must be a sequence of arguments: a bare `str`, `bytes` or path raises
`TypeError` instead of being split into characters. `env` defaults to a copy
of `os.environ`; `env_overrides` is layered on top. `extra_creationflags` may
add only a priority class or `CREATE_DEFAULT_ERROR_MODE` to the Windows
creation flags; a flag `spawn_daemon` owns itself (console, process-group, Job
or session, e.g. `CREATE_NEW_CONSOLE` or `CREATE_BREAKAWAY_FROM_JOB`) raises
`ValueError` on every platform, so a caller cannot reopen a console or defeat
`breakaway=False` and contained test mode. Interpreter selection stays with
the caller (`windowless_python()` / `windowless_python_env()`).

### Explicit finite Windows broker

`windows_task_broker` supplies a consumer-owned on-demand Scheduled Task
implementation. It requires the optional `windows-broker` extra, which reuses
`agent-zdd`'s stdlib-only private native transport. Ordinary process operations
retain no runtime dependencies and need no sibling plugin or service.

Only the consumer's canonical installer, under its existing execution driver,
calls `reconcile` with its validated installation identity, private durable root
and already-qualified immutable runtime. Registration has no triggers, saved
password, elevation or network listener. The installed action belongs to the
qualified immutable runtime, and its explicit cwd cannot point into a payload.
A Git ancestor does not invalidate an otherwise qualified installation.
Missing adoption fails explicitly; normal
launches never install or repair it. Update drains finite accepted transactions
without stopping them; stop/uninstall disable admission and report that already
transferred child control remains the consumer's responsibility.

`windows_broker_installation.registration(root, slot)` is the fixed numbered
installation factory: identity derives from the normalized durable root, and
the action uses that complete immutable slot's direct base `pythonw.exe` and
installed `agent_procutil/windows_broker_entry.py`. The canonical interpreter
selector bypasses the Windows venv redirector; the fixed entrypoint supplies its
own installed import directory without a saved environment. The slot's canonical
completion validator is used; mutable dev slots, missing helpers and linked
paths refuse. `load(root)` reads that root's adoption without trusting ambient
owner/config hints or repairing it. The explicit Task client's `spawn` calls
`load_current()`, binding discovery to this module's fixed installed
`versions/<generation>/Lib/site-packages/agent_procutil` location. It does not
use `sys.prefix` (which can name the base interpreter under `-S`), the caller's
cwd or owner/config environment variables. Source, vendored and linked import
layouts refuse; a newer consumer slot may still use its installation's retained
older broker action. Discovery never registers, repairs or activates a Task.
Legacy explicit installation/recovery can use
`update_driver.windows_broker.adopt` under actual inherited execution custody.
Normal constructors and `spawn_daemon` do not invoke it or this Task client.
Ordinary process operations remain stdlib-only.

`reconcile` records credential-free publication intent before changing the Task
or adopted configuration. While that record exists, ordinary launches refuse
with `installer recovery required`; they never repair it. The next explicitly
owned installer can call `recover` (also called at the start of `reconcile`)
to restore the original action, enabled state and configuration. Recovery
accepts only the recorded old/new action and configuration, refuses foreign
state and keeps its record if restoration cannot be confirmed. Repeated
adoption failure preserves a pre-existing Task rather than uninstalling it.
The canonical execution driver must own mutation and settle its interrupted
execution fences first. This record introduces no second mutation lock or
automatic request replay. Both immutable generations must remain retained
until publication or recovery removes the record. For canonical numbered
installations, adoption publishes owner-scoped `runtime-references.json`
barriers through the action slot's installed retention helper **before** Task
mutation. Canonical GC and candidate removal honor those barriers after the
installer process dies. Recovery shrinks them only after restoring Task and
configuration and removing pending intent. A missing canonical helper or
malformed reference evidence refuses rather than falling back to a process-local pin.
`uninstall` confirms owned Task removal before removing adoption metadata and
releasing that owner's barriers; an interrupted removal can be retried without
touching another registration. Non-versioned independent installations retain
their own immutable-action lifecycle and have no canonical slot collector.
These are process-crash
recovery semantics, not a claim of power-loss atomicity across Task Scheduler
and filesystem storage.

Each activation supplies only a fresh pipe rendezvous and public caller
PID/birth metadata through Task Scheduler. The client pins the actual scheduler
instance, checks its executable and authenticates that process as the native
pipe creator before sending argv or environment. Owner-only local pipes reject
other users and remote clients. The actual child is staged suspended and must
be outside **every** Job. The client duplicates its native control handle
through the already-pinned broker process, checks PID/birth/principal and Job
membership, and adopts it before resume. A lost or ambiguous acknowledgement
is a failed transaction with explicit cleanup state, not permission to launch
another copy. Failed retirement retains retryable custody and blocks new work.

The finite instance stays alive until the client's final commit and pipe close;
the caller joins only that broker, not its resident. Independent custody before
finite exit is the exemption from a resident broker's graceful-cutover contract.
Containing tests refuse activation. The disposable native lane separately records
which installer and normal-launch adapters it actually exercised; that evidence
does not qualify full cold construction, every maintenance consumer, interactive
desktop visibility, promotion or deployment.

Scheduler failures expose only fixed phase names, a numeric native HRESULT
and bounded same-machine monotonic elapsed milliseconds when available.
JSON-cmdlet discovery and conversion have distinct phase markers; missing or
invalid timing is `unobserved`. The last observed phase is not proof that the
operation stalled there. Diagnostics never disclose launch arguments,
environment values, registration contents or arbitrary native exception text.
These measurements do not extend activation or cleanup deadlines.

A child that must not outlive the process that spawned it is spawned inside a
kill-on-close Windows Job Object:

```python
proc, job = await spawn_in_kill_on_close_job(
    *cmd, stdout=asyncio.subprocess.PIPE, **no_window_kwargs(),
)  # job: JobHandle | None
```

On Windows the child is created suspended, assigned to the job, and only then
resumed, so it can neither run nor start descendants outside the job while the
job is armed. Keep the returned `JobHandle` referenced for as long as the child
should live: when it is closed (explicitly, or when the owning process exits for
any reason) Windows terminates every process still in the job. It is
best-effort: `job` is `None` off Windows or when the job can't be armed (the
child still runs). In that degraded case ordinary cleanup still applies, but a
hard-killed owner can orphan the child. Do not use it for children meant to
outlive their launcher (detached daemons, keepers).

Both async and synchronous helpers support `require_job=True` to refuse Windows
execution before resume if ownership cannot be armed. The async helper kills
and awaits the still-suspended child before reporting failure, including when
its caller is cancelled during cleanup.
The synchronous helper additionally supports
`allow_breakaway=False` to omit the Job's explicit-breakaway permission.
Bounded captured commands use both options. Defaults retain deliberate
service-child breakaway for existing callers; strict mode prevents descendants
escaping this Job. With nested Jobs, Windows may accept a breakaway launch
while retaining the child in the strict Job; cleanup, not launch failure,
is the required witness.

Callers that must prove cleanup before deleting owned runtime files use
`job.terminate_and_wait(timeout_seconds)` rather than best-effort `close()`.
The strict operation terminates the exact owned Job, checks native API results,
waits for its active-process count to reach zero, and only then closes the handle.
Native failure, invalid/expired timeout or an already-closed handle is an
explicit error; uncertainty retains the handle for retry. This API grants no
authority over unrelated processes and never substitutes a name-based kill.

For build transactions that must own every descendant, synchronous spawn uses
`require_job=True, allow_breakaway=False`. Assignment failure kills the still
suspended child before it executes; the owned Job does not permit breakaway.
Conflicting breakaway creation flags are rejected. The default
`allow_breakaway=True` remains compatible with existing callers that deliberately
launch survivable daemons.

## Opt-in Windows commands from WSL

`agent_procutil.wsl.run_windows_owned` is a separate, text-mode bounded-command
interface. Existing Windows/POSIX spawn APIs and daemon lifetimes are unchanged.
The caller supplies an absolute WSL-invokable **base `pythonw.exe`** path; the
library never discovers or installs a Windows interpreter. WSL's normal
`wslpath` mapping must make this installed package readable by that interpreter.
The dependency-free owner starts with isolated, no-site Python flags, so an
unavailable mapped package cannot fall back to the working directory,
`PYTHONPATH`, user customization or another Windows installation.
An unavailable interpreter, mapping, import or strict Windows Job refuses
execution rather than falling back to an unowned command.

```python
from agent_procutil.wsl import run_windows_owned

result = run_windows_owned(
    windows_command,
    windows_python=selected_windows_pythonw,
    timeout=10,
    input_text=request_text,
)
```

The per-call windowless Windows owner first places **itself** in a strict
kill-on-close Job. Target creation therefore inherits Windows ownership before
execution, including the suspended-create/assignment interval of its nested
ordinary bounded command. The caller keeps a dedicated input pipe open:
caller exit, hard death or interruption closes it, and the Windows owner exits,
releasing the self-Job and its descendants. Creation, registration and closure
of its writer share the POSIX caller owner's fork lock and lifetime registry;
unrelated fork children close inherited writers instead of extending ownership.
Setup interruption also closes the pipe and waits for owner exit before
propagating, including when the caller catches and retains the exception's
traceback before any request has been sent.
This is a bounded command helper,
not a persistent service or a POSIX-group claim over Windows processes.

Target stdin, stdout and stderr remain distinct. A framed request carries text
input independently of the lifetime signal, and the result returns separate
captured text streams and the Windows command's actual return code. Requests
and serialized responses have explicit byte bounds; target capture retains the
ordinary `run_owned` memory contract. No command text, input or raw exception is
logged by the interop wrapper. Missing or interrupted completion is explicit
and never permission to replay an uncertain command.

Portable protocol tests are separate from real WSL/Windows qualification.
Timeout, blocked-stdin, SIGINT and caller-death cases, including an unrelated
fork child remaining alive, must inspect exact owned descendants
before an outer fixture closes its own Job. Native Job/stdio success alone is
not that cross-OS proof.
The unrelated-fork control requires Linux pidfd observation and keeps the WSL
launcher alive, so launcher exit cannot mask caller-owned retirement.

The opt-in native suite uses `AGENT_PROCUTIL_WSL_TEST_DISTRO` to select an
existing WSL distribution and runs each failure case twice while observing
visible windows and foreground changes. It never provisions WSL or installs a
Windows interpreter. Set `AGENT_PROCUTIL_WSL_TEST_PACKAGE_ROOT` to the
Windows-visible `site-packages` directory of an isolated, wheel-installed
Linux test environment to exercise the installed package instead of source.
Run `python -m pytest libs/agent-procutil/tests/test_wsl_native.py` on Windows.
These native cases stay opt-in; portable protocol/refusal tests remain in the
ordinary library suite.

## Optional owned-process CPU observations

`agent-procutil[metrics]` adds psutil-backed, read-only observations. The default
installation and ordinary helper imports remain stdlib-only. Even importing
`agent_procutil.metrics` does not load psutil until a sample is requested.

```python
from agent_procutil.metrics import OwnedProcessCpuSampler, ProcessIdentity

sampler = OwnedProcessCpuSampler(
    ProcessIdentity(pid=owned_pid, created_at=creation_time_from_owned_spawn),
)
observation = await sampler.sample()
```

Supply the root PID and creation time captured at the caller's own spawn seam,
not an arbitrary PID inferred later. The sampler does not establish ownership
authority. It verifies identities before and after reads, retains observed
descendants across reparenting, and never adopts a reused PID.

`observed_cpu_seconds` is the sum of observed per-identity CPU maxima, or `None`
when no trustworthy counter is available. It is always a lower bound:
polling can miss short-lived children or their final CPU interval. `issues`
explicitly report missing/denied/reused identities, unavailable metrics and
counter regressions; `truncated` reports exhausted discovery/retention capacity.
Neither field is a cleanup verdict or permission to kill a process.

At most 128 identities are retained for the sampler's lifetime, and each sample
performs at most 128 child-discovery attempts. Completed samples are reused for
one second; concurrent callers
join one cancellation-protected native future. Cancelling a caller leaves
`pending_sample_future` tracked until its sampling operation actually completes;
that running future cannot be cancelled by an asyncio wrapper or loop shutdown.
The wait does not leave a shield wrapper to report a second, unhandled error
if the native operation fails after its caller was cancelled.
The caller can boundedly await `asyncio.wrap_future(holder)` at shutdown without
claiming native completion from a cancelled coroutine. The sampling thread is
daemon-scoped to its owning process and cannot outlive that process.
Each uncached attempt shares one psutil parent-table snapshot across retained
identities and newly discovered descendants, including reparented survivors.
Edges are only discovery candidates: fresh PID/birth and parent checks still
validate adoption. A failed snapshot remains explicitly unavailable/denied;
partial results never become a successful empty topology. The snapshot is not
reused between attempts. Its host-wide enumeration remains proportional to the
system process table; the identity cap alone does not prove host-independent
constant sampling cost.

The one-snapshot count covers discovery, not every native parent-table read.
Fresh child-parent validation still calls each candidate's ppid(); on Windows
psutil 7.2.2 this performs another global parent-table enumeration. Thus a cold
attempt discovering D children performs one discovery enumeration plus D fresh
validation enumerations for a stable tree. An unchanged warm attempt performs
one enumeration regardless of retained identity count, and cached reuse performs
none. New candidates can add validation work on later attempts too. The native
Windows regression profiles the underlying C enumeration entrypoint (including
all Python aliases), checking cold counts of one plus newly retained descendants
and exactly one warm enumeration for both one- and four-child fixture trees
(including their real interpreter/console descendants). It preserves fresh
validation rather than treating
snapshot edges as ancestry authority. These are work counts, not aggregate CPU
or latency qualification.

Each actual attempt has immutable `SampleAccounting`: a random 32-character
sampler instance, a bounded sequence, `pending`/`succeeded`/`failed` state,
monotonic start/completion, elapsed sampling `wall_seconds`, worker
`thread_cpu_seconds`, and bounded timing `issues`. `observation.sample` carries
the completed successful attempt. Cached reuse returns the same observation,
provenance and cost; deduplicate by `(instance, sequence)` rather than adding
the cost again. Recreating a sampler or exhausting its 63-bit sequence creates
a new instance.

`current_sample` exposes only the current/last attempt.
`sample_accounting_future` pins its native completion accounting, including
backend failures that still raise to ordinary sample awaiters. Cancellation,
loop shutdown and join timeout never finalize this uncancellable accounting
future. A worker-start failure is explicitly failed with unknown timing.
Timing failures preserve a valid process observation and mark unavailable,
invalid or regressed clocks as unknown, never invented zero. Both duration
clocks are read in the sampling thread; native CPU counters may be quantized
independently of wall time. Collector CPU is not the observed process-tree
CPU lower bound, and must never be added to it.

CPU enforcement, consumer role aggregation and process-tree reclamation are
not provided by this API. Run its focused and native tests with the library's
`dev` and `metrics` extras under the adopting repository's bounded test runner.

## Labeled scratch directories

`agent_procutil.scratch.labeled_scratch(prefix, purpose, *, owner_refs=None,
retention=None, cleanup=True)` creates a timestamped
`<prefix><UTC stamp>-<random>` directory under the OS temp directory (or
`AGENT_SCRATCH_ROOT`, or an explicit `root=`), writes a `scratch-owner.json`
breadcrumb (schema, purpose, retention reason, creation time, PID and owner
references such as the Copilot session, bound worktree and launch IDs taken
from the environment) and removes the directory on exit. Removal is best
effort and never follows symlinks or junctions: a link is unlinked, not
traversed, and each directory is pinned before it is entered (descriptor-
relative traversal on POSIX, a no-share-delete handle on Windows) so a
directory swapped for a link mid-cleanup is never followed. Incomplete
cleanup keeps the breadcrumb, so retained scratch stays labeled.
An unreadable breadcrumb is retained even after other children are removed,
since a failed final directory removal could not restore its contents.
`create_labeled_scratch` / `remove_scratch` serve callers whose
scratch outlives one `with` block. Removal rejects raw paths ending in a
separator, `.` or `..` before inspection, since those suffixes can force
directory-link traversal even during a no-follow lookup.

`python -m agent_procutil.scratch report [--root DIR] [--json]` is a
read-only inventory of a temp root: entries grouped by name prefix with
counts, bytes, oldest/newest age and how many carry a breadcrumb (only a
regular-file breadcrumb is read). It has no
deletion capability; stale content is left for the operator to review.
Byte accounting walks directory contents recursively and can be expensive on
large roots; this is an explicitly invoked diagnostic, not a startup probe.

## Vendoring

**In dev**, most consumers' `pyproject.toml` reference this library through
a `uv`-editable canonical pointer (`vendor-pointer-generalization` effort,
Phase 1) --
`agent-procutil = { path = "../../libs/agent-procutil", editable = true }` --
so those consumers resolve to this one source tree with nothing to keep in
sync. At least one consumer (`agent-worktrees`) ships a real local copy in
dev too, per its own self-contained build-surface requirement for its
status-monitor cutover feature.

**At release**, `tools/materialize_main.py` rewrites every remaining
`uv`-editable pointer into a real, promoted copy at
`<consumer>/libs/agent-procutil/` for that consumer -- `plugins/<plugin>/libs/
agent-procutil/` for an ordinary plugin, or a top-level, out-of-plugin
consumer's own root (e.g. `worktree-manager/libs/agent-procutil/`) for a
standalone consumer -- non-editable, so a published consumer installs a
self-contained source tree with no cross-plugin `path` reference.
`tools/sync-vendored-libs.py --check` verifies every materialized copy's
`src/` tree and version stay byte-identical to this canonical one and to
each other.
