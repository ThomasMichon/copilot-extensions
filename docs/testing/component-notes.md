# Component test notes

Bridge's `tests/test_installer_watchdog.py` exercises the shared PowerShell
self-stage block in fresh synthetic homes under both Windows shell hosts.
The contained selection is `tools/run-tests.ps1 agent-bridge --test-file
tests/test_installer_watchdog.py`. It scales the default allowance in the
fixture, not the installed policy. Controls cover partial-line progress on
each output channel, quiet stalls, explicit deadlines, disabled limits, exit
codes, byte fidelity and a retained native handle proving grandchild exit.
Four undrained-output controls cover both hosts, both channels and default or
explicit deadlines under strict, non-breakaway caller-owned Jobs.
Four root-exit controls preserve exit code and buffered bytes while a live
descendant retains inherited output handles, with default or disabled deadlines.
Eight controls execute the Worktrees and Dispatch preambles under both hosts,
distinguishing built-in inactivity budgets from explicit elapsed-time overrides.
These are native integration controls, not installed-service qualification.

`tools/test_local_install_closed_wheels.py` tests config variants of
closed-wheel Source prep and
the actual offline `uv lock --check` with normal project discovery. The retained
lock must remain unchanged, and no application `.venv` is created. These
periodic/source controls do not qualify installed readiness or run a backend.

MCP's Linux guidance packet retains the existing nine PowerShell controls and
adds eight actual Bash prepared/missing-support controls, one missing-custody
refusal before selection, plus held-input,
slow-selector, failed/unusable-selector, failed-interpreter-startup and blocked-writer deadline controls.
Failed selectors retain a TERM-ignoring descendant to exercise native settlement
without a selected interpreter. These require the
quiet result within the unchanged forty-five-second hook and no live recorded
selector/writer descendants at return. The existing five-minute Linux hook job
requires all twenty-eight cases, two repeated managed-selection reports, six
deadline reports, one multiline-process-name settlement report and one
disappearing-process settlement report without skips. Two caller-loss controls
run the registered Bash hook command and kill only its actual PID, before
selection completes and while the writer runs; pinned contributors and their
native lifetime holder must exit within
the existing three-second settlement bound, before fixture safety cleanup.
The settlement control uses a real unrelated process with a newline in its Linux
name and verifies that the complete proc record is read without signalling it.
The disappearing-process control opens a real proc record, reaps its owned
control child at a barrier and reproduces a successful empty read; the observer
must finish rather than abandon settlement. The startup control reaches an
executable that fails before Python runs and still requires the retained
TERM-ignoring descendant dead at hook return.
These isolated fixtures qualify the declared
helper and existing native group owner, not installed-host adoption,
Darwin, Bash cache invalidation or full enabled-plugin dispatch latency.

Run suites with `tools/run-tests <plugin> [args]` and other Python test
commands with `tools/run-python [--with <pkg>] ...`. Both use uv-managed
CPython of the version pinned in `.python-version` and fail with exit code 1
when `uv` is missing; do not run a system `python`. `tools/check-pre-uv-tier`
compiles the files listed in `tools/pre-uv-tier.txt` with Python 3.9.
Required CI runs that compilation after its existing conservative code-impact
decision: narrative-only diffs avoid provisioning Python 3.9, while executable,
shared, unknown and manual inputs retain the three-minute required check.
Missing or failed impact evidence cannot make the aggregate pass.
The gh-aw action-pin and compiler-version scans use the same code-impact gate:
compiled lock files, the compiler pin and guard implementation changes still
select them. Narrative-only diffs avoid the unchanged scans; other code changes
remain conservatively selected rather than introducing a separate path planner.

Dispatch's `tests/test_managed_ready_ingress_ps1.py` exercises the actual payload
and installed compatibility PowerShell command gates with inert CPython 3.10.20
applications and a separately prepared 3.11.18 bootstrap. Twelve scenarios per
shell preserve current/LKG/newest and namespaced selection, board dispatch,
configuration-only telemetry, readiness isolation, caller selection variables,
arguments, stdin, both output streams and exit status. Missing UV/provider/capture
refusals cannot enter the application or installer; slot and payload bytes remain
unchanged. The source adapter avoids unrelated application dependencies. Existing
Windows and Linux command-bootstrap native jobs require all applicable controls
and their repeated offline measurements within unchanged eight-minute deadlines.
Windows qualifies both Windows PowerShell and Core; Linux qualifies Core, not
Windows native capture or installed-host lifetime. An additional real UV
lookup checks native store inference with no install-directory override,
including Windows' different managed-interpreter directory depth.

MCP's `tests/test_managed_command_gate.py` runs its actual foreground command
gates with real prepared UV and an inert 3.10.20 application independent of the
3.11.18 bootstrap. Raw and materialized layouts cover current/LKG/newest and
namespaced selection, readiness isolation, and missing UV/provider/capture
refusals before application entry or provisioning. The Bash LKG control also
retains resolver fallback after an incomplete current slot under gate `errexit`.
Successful controls run twice and retain argv, stdin, both output streams, exit
status and caller/application descriptors; poisoned Python/selectors cannot
replace the addressed environment. Payload and slot bytes remain unchanged.
Test-only observation counts the actual single prepared-only UV lookup per
launch without replacing UV or capture. The path-gated native workflow requires
all sixteen cases and reports per applicable Bash/PowerShell host on Ubuntu,
macOS and Windows within eight-minute job limits. These fixtures isolate
installation-context decisions and do not qualify installed-host lifetime,
every MCP child producer or complete command latency.

The macOS MCP job also runs `agent-procutil`'s Darwin caller-owned packet.
It requires native self-identity/membership admission, bounded execution and
caller-death descendant retirement without skips. Synthetic controls retain
strict owned-group identity refusal while admission ignores unrelated borrowed
peers; non-macOS skips are not native qualification.

Bridge's `tests/test_managed_command_gate.py` runs its actual Bash and PowerShell
gates with real prepared UV and an inert 3.10.20 application independent of the
3.11.18 helper. Raw/materialized controls retain current/LKG/newest and namespaced
selection, passive observation, configuration-only telemetry, readiness and
invocation metadata. Successful paths run twice and preserve argv, stdin,
both output streams, exit status, runtime environment and inherited descriptors.
Windows also exercises PowerShell object input under Legacy argument passing.
Missing UV/provider/capture refuses before application entry or provisioning;
slot and payload bytes remain unchanged. The path-gated Ubuntu/macOS/Windows
jobs require all 22 Bash or 24 per-Windows-host controls and reports without
skips within eight-minute native job limits. Inert context decisions and modules
perform no backend calls, message sends or service operations; this is not
installed-host adoption or complete command-latency qualification.

Vault's `tests/test_managed_command_gate.py` runs its actual Bash and PowerShell
gates with real prepared UV and an inert 3.10.20 application independent of the
3.11.18 helper. Thirteen raw/materialized scenarios cover current/LKG/newest,
namespaced and explicit configuration-root selection, real pure pinned-cache
validation/refusal, readiness and invocation metadata, and missing UV/provider/
capture before either application or validator entry. Successful paths run
twice, retaining argv/stdio/exit, isolation/bytecode policy, exact UV work and
caller/application descriptors. Fixtures precompile their inert application
and pure validator dependency before unchanged-byte observations; they do not
disable normal operational bytecode. The four path-gated Ubuntu/macOS/Windows
shell jobs require all 26 applicable cases and reports per host within the
existing eight-minute native job limit. No backend, key, credential or service
operation is performed; these controls do not establish installed adoption or
complete command latency.

Codespaces' [command-admission controls](../../plugins/agent-codespaces/tests/README.md)
retain prepared helper/application separation, forwarding, refusal and exact
offline UV work in raw/materialized layouts; native jobs require all reports.

Handwritten required-context gate controls additionally inspect retained command
evidence from fresh processes, optional-asset fallback and private canaries.
Native refusal records require Linux/Bash or Windows/PowerShell; unsupported
pairs must preserve the primary result and explicitly warn without records.
Application-archive checks remain independent and cross-platform. Native
qualifiers retain exact scenario/layout inventories and all original work
assertions; Windows omits unsupported POSIX signal cases rather than accepting
skipped qualification. These are native lanes, not additions to the required
unit packet.

Index's `tests/test_managed_command_gate.py` runs the actual Bash and PowerShell
gates with independent prepared 3.11.18 bootstrap and 3.10.20 application
interpreters. Fourteen original scenarios per shell cover current/LKG/newest, namespaced
bootstrap reuse, setup capture, readiness, missing marker/selector/UV/support
and an unprepared store, with poisoned ambient Python and inherited selectors.
Explicit first-use provisioning retains its parent lock while admitting the
new runtime; a missing-UV control isolates application admission after bootstrap.
Successful paths run twice and preserve arguments, stdin, both output streams,
exit status and existing bytecode options. The Bash current-generation control
retains caller/application descriptors 5-9. Test-only instrumentation records
the exact native UV invocation sequence without replacing UV or capture:
one version check and bootstrap lookup, then one application lookup per
successful call, with no retries or acquisition. Refusals must precede the gate's
origin import and must not enter or retry provisioning. The path-gated native workflow
requires every Bash control on Ubuntu/macOS and both PowerShell hosts on
Windows, plus every measured offline report without skips. These fixtures
isolate context/configuration ownership and do not qualify the cell validator's
independent package probes, installed-host adoption or complete command latency.
Four additional materialized controls retain current dispatch, readiness,
missing-provider and missing-capture behavior through the same standalone
adapter, bringing its selected packet to eighteen cases per shell.

Index's `tests/test_managed_cell_probes.py` separately covers those package-origin
probes and the smoke-build site-directory probe. Eighteen raw/materialized controls
execute real prepared UV and caller-owned capture with independent 3.11.18
bootstrap and inert 3.10.20 application environments. Successful paths run twice;
missing UV/support/runtime refuses before application import, failed imports
remain failures, and outside-slot origins remain rejected. Settled output-limit
and UTF-8 capture failures retain invalid-target rollback, while unconfirmed
cleanup propagates without rollback. Poisoned ambient
Python/selectors cannot replace the addressed environment; runtime bytes remain
unchanged. The same three native command-gate jobs require every control and
offline work-count/elapsed report within their existing eight-minute deadlines.
Actor-free units retain original uncertain-cleanup process/Job/resource custody
without candidate deletion and verify smoke-build delegation. These probes are
not full installation, installed-service health or composed-command qualification.

Index's `tests/test_managed_cell_construction.py` exercises the default cell
constructor adapter through the existing Installer Engine UV-venv owner.
Eight Bash controls on each of Ubuntu/macOS and sixteen controls across the two
Windows PowerShell hosts cover raw/materialized layouts, real prepared managed
construction, missing UV/support and an unavailable requested version.
Successful controls construct two fresh private slots with an independent
3.11.18 helper and 3.10.20 application request; they are not ordinary-reuse
measurements. Test-only native instrumentation records the actual UV arguments
without replacing UV or capture. Poisoned Python/project selectors cannot
replace the request, caller CWD/environment and unrelated environments remain
unchanged, preallocated ownership receipts survive construction/refusal, and
constructor progress cannot corrupt JSON stdout. The same
path-gated native jobs require every applicable case/report within unchanged
eight-minute deadlines. Fifteen actor-free units cover the actual builder's
current `3.11` policy, existing-interpreter constructor bypass, original failure
propagation, callback ownership, redirected headless handles and pre-execution
prerequisite refusal.
The smoke-test builder and full project declarations remain separate; no
installed service, model or host setup is qualified by these fixtures.

Index's `tests/test_managed_cell_dependencies.py` exercises native dependency
ingress through the existing Installer Engine wrapper with an explicitly inert
policy observer, not a package installation. Eight Bash controls on each of
Ubuntu/macOS and sixteen controls across the two Windows PowerShell hosts
retain raw/materialized layouts, relative UV/shell bindings, independent
3.11.18 helper and 3.10.20 application interpreters, missing UV/helper and native
policy refusal. The observer retains actual resolver settings and verifies
application argv/CWD, stderr diagnostics and exit fidelity without invoking
package resolution. Prepared controls run twice. Exact lookup/observation counts,
unchanged caller/payload state and offline elapsed reports are required in the
same path-gated eight-minute native jobs. Nine actor-free units retain
pre-effect refusal, callback/CWD and original uncertain-cleanup custody.

The test wrappers select seasoned `packaging>=23` for standard requirement and
marker evaluation. When a canonical first-party source version cannot satisfy
an active consumer minimum, test preparation uses the release owner's pinned
Main seed and applicable changefiles in the existing leased environment's
private source inputs. Consumer bounds remain unchanged. Missing history,
unstaged inputs, indirect paths, incomplete preparation or expired aggregate
budgets refuse; no fetch or version guessing occurs inside preparation.
The existing dependency fingerprint records candidate/Main/consumed-boundary,
source/tool/build identities and original/generated versions. These are
unpublished test candidates, not compatible-release or installed-upgrade proof.
Already-satisfied source composition stays unchanged. Source bodies and the
checkout's frozen metadata are not rewritten; the ordinary environment owner
retains cleanup custody, and uncertain preparation/cleanup never leaves a ready
stamp. `tools/test_plugin_test_source_versions.py` covers actual offline UV
resolution and rejection; version allocation is shared with promotion.
The existing ready record is staged atomically until the preparation scope has
actually cleaned up. A retained `.dep-fingerprint.pending` names an unsettled
attempt, not reusable success or deletion permission. Preserve its environment,
private-state pointer and original cleanup evidence for the existing test
preparation/retirement owner; do not clear it or retry through another cache.
Preparation remains in its caller while the existing native process owner
contains build commands. Unsettled native Jobs, resources and callbacks are
never reduced to a worker exit code. The canonical retained UV transaction is
closed normally or held by the original native settlement callback.
Both ownership modes forward the original process, memory and temporary-storage
limits to build execution and cap work by the same remaining preparation
deadline. Settled diagnostic retention is distinct from an unsettled producer:
retained diagnostics do not block retry, while unknown cleanup still does.
Rollback of prepared-source integration must retain the independent constraint
guard, including singleton local sources; do not restore version-bound bypass.
The test venv uses the runner's exact interpreter binding and patch identity,
so marker evaluation and the resolver target agree.

The existing Owned budget native acceptance workflow's Linux manual-dispatch
qualification step runs the portable
source-version controls, Linux snapshot/clean-interpreter consumers and selected
application-export regressions. Real Git/UV controls remain outside required
pull-request and promotion unit-only execution. Its existing job deadline and
the contained owners' budgets are unchanged; Windows cannot qualify the Linux
snapshot lane by skipping it.
The same existing workflow's manual macOS lane separately qualifies the actual
Darwin process-group cleanup deadline. Windows additionally exercises a real
delete-sharing refusal: retry expiration retains its sandbox rather than
starting a fresh cleanup window. The original jobs and deadlines are unchanged.

**Performance impact of prepared-source validation.** This is a blocking
per-test-preparation path, not a hook or service callback. Cold preparation
scans the selected library/build closure, pins candidate/index/Main/history,
hashes the selected source/tool/changefile inputs, copies that closure, computes
release-owned versions and builds only through existing dependency owners.
Warm reuse still recomputes input provenance during fingerprinting and stamp
validation, then hashes the prepared closure. It avoids allocation, copying
and installation, not source validation. For the controlled frozen-source
fixture, each provenance pass hashes each admitted input once and performs ten
Git probes including ancestry and the absent-private-ref fallback; a pinned
private Main ref removes that fallback. No network request or install occurs
in these provenance passes. The two passes are intentionally independent:
mutable staged source, source bodies, target environment or Main can change
between them, and a prior fingerprint is not a held generation lease.
Missing or changed evidence refuses reuse rather than trusting stale records.
Preparation commands carry the original absolute deadline through controller
startup, execution, Job/process-group settlement, controller reaping and the
existing daemon lifecycle. Cleanup reserve is taken from that deadline, not
added to it; process/memory/temp caps do not change. Startup that consumes the
work phase never releases the command-ready gate. Exhausted or unconfirmed
settlement retains the original native owner rather than reporting cleanup.
Synchronous OS launch latency is observed at the first returned ownership
boundary; no second detached watchdog or reconstructed cleanup owner is added.
The Windows-only
`test_absolute_preparation_deadline_retires_the_actual_windows_job` exercises
delayed real controller startup and a live file-holding descendant timeout,
under the original finite Job/resource owner. It proves the command is not
released after startup consumes its work phase and the original Job releases
descendant file handles before return. It is not desktop/focus observation.

The deterministic work-count control is
`test_source_provenance_rechecks_have_bounded_reproducible_work` in
`tools/test_plugin_test_source_versions.py`. For opt-in observations, invoke it
through `tools/run-python` (PowerShell: `tools/run-python.ps1`) with
`--with pytest --with "packaging>=23" -m pytest`, `-s --durations=0`, and an
owned `--basetemp`; preserve its fixture cardinality and individual first/repeated
wall samples. The same file's real resolver and preparation/reuse controls
provide complete functional stages. These small fixture observations do not
qualify repository-scale cold/warm wall, child CPU, installed launch latency,
or tail percentiles; those remain unavailable, not inferred from watchdog caps.

Index's `tests/test_managed_engine_launch.py` runs inert durable-engine children
through real prepared UV with poisoned PATH Python and inherited selectors.
Its five cross-platform controls cover current, last-known-good and legacy environments,
missing UV, argument/exit/CWD fidelity, isolated imports and unchanged runtime
bytes. Two cycles per control record selection counts and composed elapsed
samples. An integrated service-entry control uses the real foreground owner,
with bound UV absent from PATH and no manually injected venv companion
environment; the inert app must retain the selected venv on both platforms.
Model/service startup, CPU and latency tails remain unmeasured.
The source adapter runs the original controls without Index's application
dependencies. Both existing command-bootstrap native jobs require all five
controls and reports without skips, using independently prepared runtime
3.10.20 and helper 3.11.18 within their unchanged eight-minute limits.
The existing Windows command-bootstrap job additionally requires all six
wheel/private-UV management controls and reports without skips. These run the
real management selector and independent inert primary CLI with UV absent from
PATH, including required readiness, warm reuse, env-file precedence and caller
binding restoration. No model or service starts. Lifecycle units cover bounded
lookup diagnostics, preserved cleanup custody and no retry/application launch.
The shared selector's bounded work, invalid prerequisites, failure and
uncertain-capture behavior are covered by `agent-procutil` unit tests.
The same native packet adds three indexing-worker controls: managed containment,
legacy detach and an unavailable explicit UV binding. Each runs two offline
cycles through TaskRunner's actual spawn method with inert application code;
the bound UV is absent from PATH, the selected generation/lease, exact runtime,
isolated imports, CWD, log stdio and unchanged runtime bytes remain asserted.
Both existing jobs require all eight engine/worker launch controls, eleven refusal
and settlement controls and all reports without changing their deadlines.
Actor-free worker-refusal controls preserve the
original exception without log or process work or retry. Separate runner controls
retain the existing failure status and released source lock, including bounded
capture and uncertain-cleanup diagnostics.
Non-null process/Job/resource controls verify runner-owned custody after the
launch handler returns, bounded cleanup retry at shutdown, release only after
confirmed cleanup and truthful failure with custody retained when cleanup fails.
`test_task_runner_native_settlement.py` also exercises the actual ASGI lifespan:
unconfirmed cleanup propagates instead of being suppressed, keeps runner/store
references, and permits a later stop to settle before clearing those references.
`test_managed_server_handoff.py` adds three controls to those same native jobs,
with unchanged deadlines: query/hint forwarding, foreground serve and a missing
bound UV refusal. The actual handoff function runs twice per scenario with real
offline UV, poisoned selectors and no PATH tools. Inert children retain the exact
3.10.20 environment, isolated imports, CWD, generation, argv and immutable bytes;
each control reports its selection count and elapsed samples. Source extraction
avoids unrelated HTTP application dependencies, not the native handoff owner.
`test_server_runtime_admission.py` separately covers admission ordering, the
no-child fast path, command error envelopes without retries and propagation of
unconfirmed cleanup custody across start, cell-start and hosted data commands.
These controls do not start a server or qualify installed-service lifetime.
`test_managed_passive_launch.py` adds three inert passive-daemon controls to
the same native jobs, without changing their deadlines: legacy start, private
cell start and a missing explicit UV binding. Two offline cycles preserve the
selected server environment, generation, argv, CWD, default/explicit log level,
isolated imports and runtime bytes. They use the actual `spawn_daemon` with
fixture-owned leases, not a production service or a durable-lifetime claim.
`test_passive_runtime_admission.py` checks admission before root/log/daemon
creation and exercises the real cutover lock and retained started witness for
settled lookup errors and unconfirmed process/Job/resource cleanup.
`test_managed_ondemand_launch.py` adds two leased, inert on-demand engine
controls to the same jobs and deadlines: prepared selection and a missing
bound UV refusal. Two offline cycles preserve the exact runtime, isolated
imports, immutable bytes, model argv, relative-config anchoring, data/log
root, normal startup priority and caller-owned lifetime. No model loads.
`test_ondemand_runtime_admission.py` checks refusal before root/log/child
creation and passes unconfirmed native custody through the actual embedding
pipeline, direct CLI and durable worker boundary. Such cleanup errors remain
the original exception rather than per-source text or JSON; workers record
failure before propagating it. These controls do not qualify installed health.
`test_managed_shim_launch.py` adds prepared and missing-bound-UV shim controls
to the same native packet and deadlines. Two offline cycles execute the actual
default command builder and supervisor through `spawn_instance`, with inert
application code and fixture-owned leases. They preserve the selected runtime,
isolated imports, immutable bytes, CWD, host/port and single idle authority;
the health response is synthetic, and no server or model starts.
`test_shim_runtime_admission.py` checks explicit override compatibility,
concurrent ensure/stop ownership, nonblocking admission and repeated-cancellation
settlement. It also checks ordinary failures remain HTTP 503 while unconfirmed
cleanup retains its original process/Job/resources across subsequent requests
and shutdown without replacement or automatic cleanup retry.

`tools/test_installer_process_inputs.py` covers closed-wheel process ownership
without an application development graph: retained package/guardian sources,
success/error/timeout settlement, failed-import namespace cleanup, transient retry,
mismatched inputs and an expired borrowed view. Ordinary source loading retains relative imports.
Its eleven admitted in-process exports in `promotion_unit_tests` substitute native
file-open/private-directory adapters and child execution; snapshot identity,
archive/RECORD checks and actual process-package imports remain real. They do
not qualify native Windows Jobs, a constructed environment or installed health.
The retry control uses two wheels: one digest/inspection/import serves both
attempts, while a separate child invocation repeats that work. Its measurement
window excludes outer snapshot admission/postflight. The installer-engine
README gives the opt-in cold/warm native flow; no benchmark or process matrix
is added to required unit CI.

Index's `tests/test_managed_bootstrap_reader_sh.py` exercises raw and materialized
POSIX installer selection, actual early cell entry and generated cold-gate
selection with poisoned PATH/incumbent Python. Its 18 controls retain exact
request, missing-provider/UV/preparation refusals, caller environment, cell
arguments/CWD/exit and the registry/role/stdlib-health consumers. Two repeated
offline reader samples report UV call counts, not full installation latency or
tail qualification. The existing Linux Index native job prepares the declared
helper and requires all 18 cases and both reports separately from its original
28 service-ingress cases. Serial batches contain at most seven fixture cases;
the job and five-minute deadline are unchanged. No installed service or engine
is touched, and Windows construction/service ingress and selected application children remain
separate migration work.

Index's `tests/test_managed_management_sh.py` adds eleven POSIX management
controls. Eight real offline-UV scenarios exercise completed current/LKG and
private-tool selection, direct start, independent engine start, addressed
incoming deployment and missing/incomplete refusals with poisoned ambient
Python. Successful cases repeat twice and retain the exact 3.10.20 runtime,
isolated imports, disabled bytecode, argv, UV binding, CWD and slot bytes.
The existing Linux Index native job prepares helper 3.11.18 and runtime 3.10.20
and requires every case and eight measurement properties in serial batches of
at most seven. Three additional refusal controls prevent dependent uninstall,
service ensure and deployment effects. The lightweight source adapter avoids
unrelated application dependencies. Existing session tests retain detached and
runner-contained behavior; these inert applications do not qualify installed
service lifetime, full installation, CPU or latency tails. No worker or deadline
is added.

Index's `tests/test_managed_portable_engine_sh.py` adds thirty-four raw/materialized
non-Linux engine-launcher controls. Real offline UV admits an independent
3.10.20 environment with poisoned ambient tools and inherited selectors.
Current, LKG, newest and legacy cases repeat twice, preserving foreground PID,
argv including empty/Unicode arguments, stdin/stdout/stderr, exit status, engine
environment precedence, CWD and runtime bytes. Incomplete runtime, missing UV,
denied/foreign UV and missing-support cases refuse without running the stale or
ambient interpreter. TERM cancellation, abrupt caller loss and a timed-out UV
with a TERM-resistant descendant require actual group and temporary-file cleanup.
Background launch retains explicitly supplied stdin and ignored SIGINT;
exported errexit must preserve denied status and timed-out group cleanup.
An explicit post-release gate kills the actual caller before stdout consumption
and still requires group and temporary-file settlement. `ps` is poisoned:
production custody and the test's exit observations use native null-signal probes.
Caller-loss observations poll within the existing finite cleanup allowance,
waiting through transient permission errors but accepting only actual process
disappearance, never extending the launch observation bound. Two deterministic
source-adapter controls require eventual disappearance and reject persistent
permission errors at that same deadline.
Setup controls deliver TERM after FIFO allocation but before guardian creation,
requiring temporary-file cleanup, no UV execution and the original signal status.
Linux exercises generated portable Bash, not Darwin
supervision; separate five-minute Ubuntu/macOS jobs require all
thirty-four controls and measurement properties on each native host. Seven serial
batches contain at most six fixtures; the observation controls retain their own
two-case no-skip report check. The existing Linux service job and
deadlines are unchanged. These inert children do not qualify installed
supervision, production models, CPU or latency tails.
The existing Linux native job also runs the canonical nested-engine removal
plan through its native removal primitive, requiring deletion of the published
capture helper while retaining configuration, unknown helpers and the original
transaction lock. This focused control does not qualify whole-uninstall
application admission or current-user process census.

Index's [bootstrap qualification guide](../../plugins/agent-index/tests/README.md)
owns the prepared-only PowerShell readers, registry fallback and early ingress
controls, lightweight source adapter, native no-skip gates and measurement limits.
The preceding launch/owner tails also move intact: Windows command owns the
eight source/publication controls with their original Python/source context;
mixed-Python owns the 33 Codespaces controls and both reports; bootstrap-owner
retains all 75 Dispatch controls and their separate verifiers.

Index's `tests/test_managed_index_policy_sh.py` exercises the POSIX installer's
effective UV/pip index bridge through the canonical dependency-policy reader.
Its 22 raw/packaged controls cover explicit UV and pip settings, UV project
configuration, pip file precedence, active venv/Conda site settings, disabled
configuration and missing/malformed prerequisites with poisoned ambient pip
and Python commands. Both CLI and engine constructors stop on policy-reader
failure before creating a candidate. The existing Linux Index native job runs
these serially in batches of at most seven, with a separate no-skip/count
verifier; its original 28 service and 18 bootstrap controls and five-minute
deadline remain unchanged. Raw and packaged index-environment controls each
repeat the complete bootstrap-selection plus policy-reader path with a fresh
then retained private UV cache. Their reports require one managed lookup and
three UV calls per cycle, including the no-system-config capability probe.
These observations do not measure child CPU, full install latency or tails.
This does not qualify Windows constructor
interpreter-selection or installed-host migration work.

Index's `tests/test_managed_runtime_construction_sh.py` exercises its actual
POSIX constructor through raw and materialized shared providers. Seven controls
retain partial-slot receipts and completed reuse, select managed runtime 3.10
independently of helper 3.11.18, isolate inherited Python/project selectors and
refuse unavailable offline runtimes, failed UV or a missing selected UV binding
without PATH-UV or base-Python fallback.
First/repeated samples distinguish one construction call from health-only
reuse; seven report properties retain the actual work counts and unavailable
full-install/CPU/tail measurements. The existing Linux native job prepares both
declared interpreters and retains these seven controls plus six existing
interpreter-health/repair controls, independently of its original 68 controls.
No job, worker or five-minute deadline is added. Constructor controls do not
replace integrated package/import qualification or installed-host acceptance.

Index's `tests/test_managed_runtime_construction_ps1.py` exercises its actual
Windows constructor through raw and materialized shared providers. Eighteen
controls across PowerShell Core and Windows PowerShell retain independent
managed runtime 3.10 selection, signed-managed preference, explicit closed-wheel
Python, engine policy, partial-slot receipts and repeated health-only reuse.
The signed-base controls use non-ASCII managed storage under a non-UTF-8
console code page and retain explicit UTF-8 capture at the real process boundary.
Unavailable offline Python, failed UV and a missing selected UV binding refuse
without helper/ambient fallback. The lifecycle job's prepared runtime 3.10.20
and helper 3.11.18 qualify every control and report in serial batches
of at most four copied fixtures, without adding a worker or changing its
eight-minute limit or prior packets. The lightweight payload-invocation source
adapter exports the original tests. Reports distinguish synthetic signature
policy from actual managed interpreter execution; they do not qualify full
package installation, child CPU, latency tails or installed-host adoption.
The same lifecycle job separately retains ten original call-boundary,
signed-selection and rejected-UV CLI/server/engine regressions through
`tests/test_index_constructor_regressions_source.py`. Its independent count and
no-skip verifier does not replace the eighteen real-construction controls.
The eighteen-control packet moved intact from mixed-Python after that job
exhausted its eight-minute limit. No process, assertion, report or original
packet was removed, pooled or given a larger limit.

Index's `tests/test_managed_service_ps1.py` exercises generated Windows service
and foreground-engine launchers through raw and materialized support. Fourteen
controls across both PowerShell hosts retain complete-generation/LKG selection,
the independent legacy engine and pre-interpreter refusals for incomplete slots,
missing bound UV and missing capture support. Real native capture and managed
UV run offline with empty PATH, hostile interpreter/project selectors and
non-ASCII/apostrophe paths; repeated runs retain arguments, environment, CWD,
exit status and immutable slots. The existing bootstrap-owner job requires every
case and timing report, in serial batches of at most four copied fixtures, without
adding workers or extending its eight-minute limit. Source adapters avoid Index
application installation. Synthetic entry modules do not qualify actual service
durability, scheduling, installed-host adoption, CPU or latency tails; existing
process/scheduling owners and their separate qualification remain unchanged.

Index's `tests/test_managed_management_ps1.py` retains sixteen management
controls across both PowerShell hosts. Actual UV and native completed-runtime
selection retain current/LKG preference, refuse incomplete slots and missing
prepared UV before application Python, and reuse private UV without PATH UV.
Raw and materialized consumers run offline with hostile interpreter/project
selectors and non-ASCII/apostrophe paths; repeated runs preserve exit, arguments,
environment, CWD and immutable slots. Activation-role reading uses the prepared
bootstrap helper, never ambient Python or a silent missing-helper host downgrade.
Actual repository-role/ensure entry also accepts private prepared UV without
changing PATH or acquiring anything. The dedicated Windows Index job requires
all sixteen controls and ten repeated selection reports in serial batches of
at most four, retaining its eight-minute limit. These fixtures do not start a service, enroll tasks,
qualify actual detached lifetime or measure child CPU, full install or latency
tails. Index management and engine packets were split intact from the broader
command-bootstrap jobs after aggregate Windows work exhausted eight minutes.
Static Windows/Linux sibling jobs share the same preparation and preserve every
command, report, assertion and original deadline; no native process is pooled.
Existing lifecycle and scheduling controls remain independent.

Index's `tests/test_managed_uninstall_bootstrap.py` retains twenty-four
external-helper controls: raw/materialized layouts, prepared/unprepared/missing
UV and an interpreter inside the removal root, across Bash and both PowerShell
hosts. Real offline UV selection repeats twice; ambient Python discovery and
wheel-input substitution are forbidden. The source adapter also exports the
original actual nested-runtime removal and preview controls, preserving data,
unknown siblings, coordination identity and absent-root behavior.
The existing POSIX command job requires nine native controls and eight selector
reports; the Windows launch job requires twenty-six controls and sixteen reports.
Four added raw/materialized PowerShell controls execute the remover beside the
addressed installer engine while poisoning the unused sibling/canonical location.
They retain isolated, bytecode-disabled Python, literal arguments and no runtime
mutation; an older helper in the development payload must not override its owner.
Serial packets contain at most four cases, without new jobs or larger limits.
Windows transactions run on Windows and POSIX transactions on POSIX; Core's
cross-platform selector controls do not substitute for Windows removal.
Fixtures explicitly bind the already-prepared managed store, remain offline
and construct private native state. No installed service or host runtime is
removed, and these controls do not qualify live-session teardown continuity.
Default-root previews also run from the prepared interpreter's own directory:
early removal admission must use the resolved install root, not an unset caller
variable interpreted as the current directory. The cross-platform selector
controls retain the same unset-caller regression without changing caller state.
The older cross-plugin PATH-candidate harnesses substitute Index's prepared
bootstrap-result boundary, retaining actual external-prefix and finite-metadata
assertions rather than claiming PATH enumeration is still its discovery owner.
The new selector packet exercises actual UV. Full POSIX deletion remains in the
optional removal portfolio: the unchanged shared-process census can refuse a
current-user executable it cannot inspect. The required POSIX packet exercises
the changed bootstrap through actual preview/metadata admission, not that
separate deletion/namespace guarantee; its failure remains unqualified.
The existing bootstrap-owner job separately requires all sixteen retained
Index Windows closure/invoker controls on their native platform, in batches of
at most three. This does not claim their injected bootstrap-result boundary
measures actual UV or relax any existing prefix/state assertion.

Bridge's `tests/test_bootstrap_task_native.py` qualifies the canonical native
capture host's additive finite GUI task entry. Its five controls run in Logger's
existing Windows native job, with no added worker or deadline. A real GUI parent
starts the GUI-subsystem host; both PowerShell hosts repeat output, exit,
argument, CWD and environment controls. Native console-state, over-limit
streaming logs, parser/capability behavior, missing-executable diagnostics,
deadline and root-loss cleanup, and an unrelated surviving process remain
assertions. Timing samples and unmeasured desktop observations are reported
separately. This provider packet does not migrate Logger's task action or prove
installed scheduling.

Logger's `tests/test_managed_sync_ingress_ps1.py` qualifies the actual Windows
consumer through the installed GUI task host and prepared-only PowerShell
binstub, including both hosts, managed-generation cutover, poisoned manager
PATH and missing prerequisites before application Python. A real successful
UV admission followed by a refused interpreter launch must still report failure,
even when the previous native status was zero. The same Windows
job retains historical headless/exit/descendant controls, repository-config
trust and legacy/current task ownership with independent disable holds.
The native fixture composes Logger's declared capture/UV support through the
canonical copied-consumer materializer; raw developer mirrors are not assumed
to contain newly declared assets.
The finite-task provider and existing hook packets retain their separate
verifiers and the job's original five-minute cap. No task is enrolled.

Logger's `tests/test_managed_sync_ingress.py` exercises its actual POSIX
scheduled entry, atomic publisher, generated unit and finite uninstall
ownership. All 33 controls run in the existing Linux Logger native job beside
the original hook packet, without adding workers or extending its five-minute
deadline. They retain current/LKG/newest/nested selection, repeated cutovers,
PID/argv/stdio/cwd and UTF-8 fidelity, acquisition-free refusal, native
TERM/KILL/deadline cleanup and an unrelated surviving process. The systemd static
parser must preserve the literal root, and its decoded command is executed in
the fixture; foreign command/environment bindings refuse during uninstall.
Eight historical alias-uninstall cases retain explicit old unit fixtures,
independently of the new writer, and preserve active-service refusal and
legacy-registration removal. Logger's finite helper list is declared in its
payload-owned uninstall profile rather than growing the shared removal engine.
The original publication-lock and command-incarnation controls retain the
unrelated command surface; their publisher child explicitly binds its private
profile/guest identity instead of discovering the runner's account home.
A real setup-bound UV witness requires two offline managed-venv launches and
one selector call per launch. Two samples do not qualify latency tails.
No host service, timer, archive destination or credential is touched.

The admitted unit collector uses the portfolio guard's existing configuration
hook to register repository-owned markers as well as configure temporary links.
This avoids generating and rendering unknown-marker warnings for imported
fixture modules. It does not enable portfolio selection hooks, suppress genuine
warnings, change the admitted node order or coverage requirements, or extend
the five-minute CI job limit. The collector regression exercises marked fixture
imports through real pytest while retaining missing-production-coverage refusal.

The Windows launch job retains its original 41 installer/bootstrap controls
and 49 prepared-command/Bridge controls. The fourteen Vault ingress controls
are split by native host across the existing payload invocations: seven
Windows PowerShell cases join launch for 56 cases, while seven Core cases join
lifecycle's original twenty construction/custody/readiness controls for 27.
Separate seven-case, no-skip and two-report performance verifiers retain both
hosts, both selection paths and all four original reports. This balances
measured five-minute exhaustion without adding a job, pooling native processes
or increasing a limit.
The existing mixed-Python job now owns the Windows Dispatch-reader invocation
and its original six service-query cleanup and three generated-unit controls:
41 cases, with unchanged independent 32/6/3 count and no-skip verifiers.
The prior command job exhausted its five-minute deadline twice at this tail.
The first receiving job took 195 seconds, but its next run consumed 264 seconds
before the measured 63-second packet and also reached the cap. The Windows
command job's measured 233-second run now receives the existing 28 native
reader/environment and three Index selector-handoff controls; the measured
216-second launch job receives the eight Dispatch source/publication controls.
Their original count, no-skip and measurement verifiers move with them. The
command job prepares the moved reader's existing managed 3.12.13 prerequisite,
and moved commands retain their original Python selector/source context.
All retain Windows, Python 3.12 and UV 0.13.7. The Dispatch reader invocation
retains its prepared old interpreter and neutralizes the receiving job's
otherwise unrelated Python selector. The preceding Dispatch service-owner layout
retained 75 Dispatch and all 33 Codespaces controls, 108 total. No worker,
deadline, native process, selector, assertion or control is added or omitted.

The 24-control Vault Windows index packet shares mixed-Python's existing Vault
activation invocation and prepared managed CPython 3.11.18. Separate 17/24-case
and no-skip verifiers retain both packets. The owner reached its five-minute
limit after 164 seconds of service/Core checks and 51 seconds of Budget checks,
during the index tail; mixed-Python's Vault activation took 42 seconds.
Sharing the same target's preparation and balancing these measured packets adds
no worker, timeout or dropped control.
The Windows command job now owns the original actual-hook handoff; lifecycle
owns the original four prerequisite-lock and five Windows PowerShell readiness
controls. Dispatch service/query controls share one runner invocation, as do
Windows PowerShell construction/cold readers. This reuses suite preparation and
module fixtures, not the native processes under test. The original 43+6 and 6+13
case identities, separate count/no-skip assertions and performance checks remain.
The owner also runs the three actual unit-writer controls on Windows. The
complex-root fixture uses spaces, percent and dollar characters on both hosts,
and a double quote on POSIX only because Windows forbids it in filenames.
The unchanged thirteen-case PowerShell Core cold-reader packet shares the
owner's service/query invocation and its managed-interpreter fixture. Separate
43/6/13 case, no-skip and performance verifiers retain their original contracts.
The separate owner invocations reached five minutes; sharing their existing
preparation avoids another complete setup without adding workers or time.
The native producer-to-STOP fixture keeps its workers on caller-owned loopback
lifetimes until scoped retirement or caller cleanup, rather than an eight-second
sleep that could expire during a loaded runner's ownership census.
Lifecycle shares runner preparation across the original 48 Budget controls
(16 uninstall, two provider, 26 cue and four prerequisite-lock cases) and
across the original 20 payload controls (six Core constructor, nine custody
and five Windows PowerShell readiness cases). Separate count/no-skip and
measurement verifiers retain those groups. Native processes under test are
not pooled; all six jobs keep their five-minute limits.

The same Linux mixed-Python job runs the 83 original unit-writer and uninstall
ownership controls through `test_service_unit_source.py`. They exercise actual
Bridge, Dispatch and Vault generators and native preflight with a recording
systemd substitute, including Bridge roots containing spaces, quotes and percent
signs. Raw unit and effective manager properties must agree on ownership; foreign
commands, directories, fragments and drop-ins refuse before process inspection
or service control. The fixed Bridge command keeps argument serialization
unambiguous while its independently checked working directory binds the root.
Twelve additional capture controls check the canonical and shipped Bridge
helpers against flat and nested `.venv` workers, wrong-root PID receipts, Bash,
deeper nesting and parent traversal. Two additional canonical/shipped capture
controls distinguish literal POSIX backslash filenames from directory separators
in both ownership directions, while preserving positive capture for each root.
The job requires all 97 cases without skips; Windows retains its native path
separator handling.

Bridge's POSIX service-ingress controls execute the installer's actual unit and
binstub generators against private roots with a recording systemd substitute.
The source-only export `libs/payload-invocation/tests/test_bridge_service_source.py`
preserves current/LKG/newest/nested selection, subsequent cutover, worker PID,
argv, CWD and environment, plus missing-runtime/provider/UV and policy/selection
refusals before application Python. Its real-UV witness requires explicitly
prepared managed CPython 3.11.18 and performs two offline venv-worker launches
with neither UV nor Python on the manager-supplied PATH. The existing Linux command-bootstrap job requires all
21 controls without skips and their two-cycle timing/call-count report; no native
job or five-minute budget is added. No host service is registered or restarted,
and these controls do not establish daemon readiness or installed-host adoption.
Install-then-stamp, symlink-destination and paused-publication controls retain
the setup UV binding and prove that concurrent starts see a complete old launcher
until the canonical atomic publication replaces it.
The actual systemd static parser must decode the generated working directory
and environment literally, including spaces, quotes, percent signs and
backslashes, plus roots ending in a backslash or space. Caller-loss controls pin
the selector group with Linux pidfds,
terminate the service launcher with TERM and KILL, and require the complete
selector tree to exit while an unrelated control stays alive. A separate
diagnostic control preserves UV stderr without treating it as interpreter output.
Missing native-custody support or its prepared archive refuses before UV or
application Python. Success and repeated policy/wrong-interpreter refusals
require an empty private temporary root; pidfd observation also requires the
rejected selector owner to retire. Open descriptors, not directory entries,
retain channel and diagnostic custody during selection.
An aliased temporary parent remains supported: the producer canonicalizes its
own allocated directory before native admission, and a poisoned `CDPATH` cannot
redirect either the installation root or that private directory.
The native error-only packet is `tools/run-tests payload-invocation --test-file
tests/test_native_command_evidence.py`. It exercises actual missing-Python/uv
callers against both native PowerShell hosts or Linux Bash, shared SDK custody,
private/unsafe/unavailable stores, interrupted tails and a fresh Python reader.
The source provider and its materialized resource closure are compared in the
positive Invocation unit packet. This does not qualify adoption by every caller,
an installed release or complete native-cause coverage.
The separately selected Bridge native-entry packet is `payload-invocation
--test-file tests/test_bridge_command_errors.py` through the same contained
runner. It exercises missing payload/support/resolver, opaque context errors,
unavailable resources/storage, fresh-process discovery, and prepared-command
stdin/argument/stream/result parity. These are native qualification controls,
not additions to required unit CI. POSIX receiving-process failures remain an
explicit uncovered boundary because the dispatcher preserves `exec`.
The command-evidence packet is `payload-invocation --test-file
tests/test_command_evidence.py` through the contained plugin runner. It executes
the packaged same-interpreter entry and a separate read-only discovery process,
plus native generated PowerShell/POSIX entries where available. Controls retain
binary streams/stdin, primary failure status, explicit exit-zero errors,
unshaped-value exclusion, script import/argv/cwd parity, private storage,
concurrent writers and interrupted tails. Candidate closure controls remain in
`tools/promotion_unit_tests/test_invocation_materialization.py`. This packet
does not qualify native pre-interpreter capture, unadopted dispatchers, complete
producer causes or installed rollout.

Vault's source-only export
`libs/payload-invocation/tests/test_vault_service_source.py` executes the composed
POSIX entrypoint, preserving worker PID, arguments, handoff stdin, streams, CWD
and configuration under poisoned Python/PATH settings. Its two-cycle offline
managed-UV witness and support-publication controls run in the existing Linux
command-bootstrap job, which requires all 30 controls without skips and their timing
report. TERM, KILL and deadline cases require the complete selector tree to exit
without affecting an unrelated process; missing support and denied selections
refuse before the worker. Native publisher controls retain old entrypoint bytes
on staging failure and reject linked destinations without changing their targets.
No service registration, credentials or installed-host adoption is involved.
The existing cache-policy controls still execute this full entrypoint for absent,
legacy and managed providers over two cycles; the finite uninstall profile
includes the prepared closure while preserving unknown sibling helpers.
The raw-checkout bootstrap control also requires the local managed-Python helper
and its companion version declaration to remain usable before materialization.

Codespaces' `test_codespaces_owner_source.py` export shares the Linux
command-bootstrap runner invocation with Bridge/Vault ingress and unit-ownership
controls. Its 25
controls require current/LKG/newest/nested selection and subsequent cutover,
literal PID/argv/stdio/root fidelity, prepared-support refusals, config
unknown/disablement handling, canonical support materialization, finite
retirement with unknown siblings retained, publication-link refusal and complete selector
cleanup on TERM, KILL and deadline. A real setup-bound UV witness records two
offline managed-venv cycles and one selection per launch. The independent
Vault/Owner case-count, no-skip and timing-report verifiers remain mandatory;
no worker or five-minute job limit is added. Fixtures use private roots and
recording systemd substitutes, never host services or real Codespaces. Entry
controls copy prepared support into independent roots; the separate positive
publisher (with and without an existing bin directory) and linked-destination
controls execute the actual installer publisher.
This avoids re-running installation publication for every worker control without
pooling any native process, selector lifetime or application environment.
One file per contained sub-suite retains each packet's temporary-storage boundary;
POSIX fixture venvs link the prepared interpreter instead of copying a large
standalone executable three times per environment.
The original 33 Dispatch POSIX reader/index/construction controls also share
runner preparation, retaining separate 18/10/5 case, no-skip and performance
verifiers. Windows launch owns the unchanged 29 prepared-command and 20 Bridge
controls. Vault's seven Windows PowerShell ingress controls share that
preparation; its seven Core controls share lifecycle preparation with the
original twenty construction/custody/readiness controls. Independent module,
no-skip and per-host performance verifiers retain all fourteen cases. The owner
additionally runs the 33-control
`test_codespaces_windows_owner_source.py` export: both PowerShell hosts execute
the actual published owner entry with bound, offline UV against managed venvs
over two cutover cycles. Missing preparation refuses before application Python;
publisher idempotence, status/ensure routing, independent task registration,
capability/scheduling holds and legacy/current task ownership have separate
controls. Its no-skip and per-host timing-report verifiers are mandatory.
This does not qualify a real task registration, installed-host adoption,
selected-caller child migration or a latency tail.
The owner shares preparation for its service/Core-cold and Windows PowerShell
constructor/cold controls. Its 75-case Dispatch packet and all 33 Codespaces
controls total 108; separate module/count/no-skip and both hosts' performance
reports remain mandatory. The original six query-cleanup and three generated-unit
controls share the Windows command job's existing 32-reader invocation instead,
with independent 32/6/3 count and no-skip verifiers. Together these retain every
case from the original 117-case owner and 32-reader packets. This shares only
preparation and retains separate per-file containment and every native launch.
This rebalances measured deadline
pressure without pooling native processes or adding workers, resource limits
or job time.
The original 11 Linux Budget index-context controls are exported by
`libs/payload-invocation/tests/test_budget_index_source.py`, avoiding preparation
of an application they never import. The actual source functions and native
commands are unchanged. Windows launch shares preparation for its original
29 command controls and Bridge/Vault 20/14 packets, and separately for the
21 installer plus 20 fixed-owner controls. The latter move out of the owner
job; its 81 service/query/constructor/cold controls remain intact. Mixed-Python
shares runtime-source preparation for the original 24 reader and four
child-environment controls. Independent counts, no-skip assertions and original
performance verifiers remain mandatory for every group. Collection comparisons
retain the original node unions; only hosted execution qualifies native results.

The path-gated `vault-generation-management.yml` native Linux lane selects
Vault's service-publication failures, POSIX selected-generation management and
selection-race controls through the contained plugin runner. It requires all
81 cases without skips, using disposable directories, mock native managers and
isolated test interpreters rather than host services. Local Windows qualification
separately selects `test_payload_invocation.py`, `test_native_start_readiness.py`
and `test_selected_service_management.py`. The seven actor-free
`tools/promotion_unit_tests/test_vault_generation_management.py` controls retain
the production selection/readiness decisions in the unit-only required packet.
These source/native lanes do not prove an adopter's actual serving cutover.
`test_management_cutover_native.py` separately exercises the real generation
owner against disposable predecessor/successor services, checking native
readiness, same-generation idempotence and exact fixture cleanup.

Bridge's Windows startup controls execute the actual generated supervisor
without registering, starting or changing a scheduled task. Its lightweight
source export is
`libs/payload-invocation/tests/test_bridge_windows_service_source.py`.
The existing managed-launch job retains its five-minute limit and requires
20 focused startup/lifecycle controls, including PowerShell 5.1 and Core, two offline worker
cycles for each current/LKG/newest selection, exact managed base/venv identity,
cache policy, PID handoff, logs, CWD and environment. The manager PATH contains
neither usable Python nor UV; a failing ambient UV command must not replace the
real renamed, setup-bound executable. Missing
prepared assets refuse before the cache/application Python, while `-ResolveOnly`
and a healthy existing PID need no UV. Native execution is not desktop/focus
observation or installed-host adoption. The portable publication controls also
exercise an existing task's script refresh, unchanged-content mtime retention
and a paused atomic replacement while another caller reads the complete old
script. The shared installed resolver fixture verifies all six Python modules,
including the source-identity dependency, on both script producers.
The focused packet includes real post-build install/update publication,
explicit closed-wheel UV and task-only registration/retained provisioning
without UV discovery. The full scheduling/query matrix remains in the
adopter's `tests/test_install_ps1_s4u_recovery.py` on-demand suite, rather
than adding its unrelated cases to this native smoke packet.
An exported lifecycle regression forces missing PowerShell and requires an
explicit prerequisite skip before any harness is written. The exact-runtime
provider packet retains its original 28 controls and adds eight explicit-UV
binding/refusal controls across the two native PowerShell hosts; all 36 must
run without skips.

Dispatch's Windows service-ingress packet stages the actual canonical
packaged-assets closure into a private completed managed environment, then
executes the slot-local coordinator and supervisor with only UV and poisoned
ambient Python commands on PATH. It retains two offline worker cycles per
role/PowerShell host, profile/cache/log/direct-worker/lane behavior, policy
denial, missing UV/support/capture assets and the description-path refusal.
`tests/test_managed_service_launchers_ps1.py` runs directly through the Dispatch
runner or through its existing lightweight source export in
`test_dispatch_construction_source.py`. Explicitly prepare managed CPython
3.11.18 before offline execution. The existing Budget bootstrap-owner native
job requires 43 unskipped service/wheel/raw-snapshot/description/finite-producer/stable-entrypoint
cases and four `dispatch_managed_service_performance` reports, plus the six
native query-custody and four prerequisite-lock controls. The actual
setuptools-built application wheel must contain the admitted canonical provider,
native capture script/executable and service adapter bytes; its backend is an explicit test
dependency, not acquired during the offline test. Its retained
producer controls still pin the actual owned processes and preserve virtualenv
and installation identity, including the logging-failure branch. Source staging
uses the existing materializer, not manually substituted canonical helpers.
Raw-checkout build and local-stamp controls execute the installer's actual
snapshot owner before building their wheels. Both must produce a reusable,
closed snapshot without editing source; missing canonical materialization,
provider or bootstrap inputs must not degrade to an incomplete raw build.
The source build uses the canonical packaged-assets CLI with the independently
prepared bootstrap interpreter, not an ambient Python command.
Both native PowerShell hosts exercise the shared query deadline and caller
death through each actual service entrypoint. Birth-pinned query and leaf
handles must exit while the enclosing test Job deliberately remains open.
Selection uses the packaged pre-interpreter capture owner, so even its cleanup
does not depend on executing an unadmitted application Python.
The existing lightweight payload test environment also exports the original
32 Dispatch reader/runtime-floor and nine Bridge capture controls unchanged.
Reusing it avoids preparing entire service dependency graphs for source-only
fixtures; exact counts, original assertions and all cleanup gates remain.
The reader and exact-runtime packets run in the existing command job; the actual
hook handoff runs in the launch job. The original stock foundation constructor
also reuses the already-prepared payload environment and canonical fixtures.
Original
evaluator, retained-publication, configuration-reader and legacy signed-probe
fixtures also reuse the source environment without installing their services.
The twenty dependency-free YAML controls use that environment too, rather than
preparing the entire Index service for pure parser calls.
This measured redistribution keeps all qualification
inside the original six jobs and five-minute limits rather than growing them.
These controls do not enroll services, test a real daemon's readiness or claim
installed-host/desktop acceptance. The six native jobs and five-minute limits
remain unchanged.
The original nine Bridge bootstrap-custody controls and native capture-build
check run in the existing lifecycle job. Their commands and no-skip verifier
are unchanged; moving this tail off the owner job retains all controls without
renewing its exhausted five-minute allowance.

MCP's `mcp-managed-hooks-native.yml` qualifies its prepared-only PowerShell
guidance on both Windows PowerShell hosts, Git Bash and Linux PowerShell Core.
The path-gated five-minute jobs require twenty Windows and nine Linux controls
without skips, retaining repeated offline measurements, poisoned ambient Python
and selectors, and missing/unprepared/mismatched support refusals. Unmaterialized
PowerShell source and incomplete payloads defer quietly; execution first needs
the canonical payload materializer, not a borrowed sibling library or hook-time
acquisition. Every measured cycle removes its previous proof.
The real-writer controls compose the plugin's actual session-start roster with
automatic provisioning disabled, report individual end-to-end samples against
the two-second target and keep that target distinct from the forty-five-second
termination limit. A plugin-only roster cannot qualify the complete enabled
host dispatch; reports retain that unavailable boundary and insufficient
small-sample tail qualification rather than claiming a performance pass.
The POSIX wrapper's managed migration remains separate until bounded
pre-interpreter capture is available.

The workflow also qualifies Payload Invocation's opt-in generated PowerShell
guidance wrapper through actual hook declarations: thirty-two Windows and
sixteen Linux PowerShell controls without skips, split across the existing
base and deadline jobs. The isolated materialized package
checks prepared execution twice, Unicode input, poisoned ambient Python and
selector variables, missing uv/support/request, an unprepared version and
oversized input. Its writer is a finite identity/input witness, not a running
SSH service. Resumed-session failures invalidate the optional generated cache
before managed selection; plugin/session isolation, invalid identifiers,
directory redirection, hard-link peers and private file modes are retained.
An oversized existing target denies content reads while permitting invalidation,
so no source-content copy is needed.
Existing SSH writer/CLI integration tests separately preserve
snapshot replacement and invalid-cwd suppression with declared managed
fixture support. The two five-minute jobs retain their existing deadlines;
neither packet qualifies installed-host dispatch or desktop observations.
Separate Windows and Linux five-minute deadline jobs preserve the original
packets while exercising held-open stdin and slow selection with blocked
contributors. They require four Windows and two Linux controls without skips,
quiet exit inside the existing forty-five-second hook limit and no surviving
contributor. The native selector is delayed seventeen seconds inside its
unchanged budget; contributor witnesses are finite and fixture-owned.
The base jobs retain twenty-two Windows/eleven Linux generated-hook controls;
the deadline jobs also run the remaining ten Windows/five Linux resumed-failure
controls. All controls and four five-minute limits remain intact.
Canonical payload materialization runs once per plugin per test session;
each case mutates a fresh copy, and every measured hook cycle executes anew.

Logger's `logger-managed-hooks-native.yml` qualifies the actual guidance
wrappers on both Windows PowerShell hosts and the POSIX guidance/provider
hooks. The path-gated five-minute jobs require eighteen Windows controls
(including Git Bash provider compatibility) and twenty-four POSIX controls without
skips, with repeated offline raw-source and materialized-payload measurements.
Poisoned ambient Python, foreign environment selectors, missing UV, unprepared
versions and incomplete shipped support must never trigger acquisition or
fallback. The existing ten-second provider and forty-five-second guidance hook
limits remain unchanged. This finite hook packet is not service startup,
installation lifetime or installed-host qualification.
The POSIX packet also executes PowerShell Core against the actual raw-source
directory layout, retaining Versioned Runtime's native helper under its own
library rather than inventing a neighboring Installer Engine copy.

Dispatch's PowerShell cold-policy packet
(`tests/test_managed_cold_readers_ps1.py`) exercises the actual session hook
and cold command admission function on Windows PowerShell and PowerShell Core.
It poisons ambient Python commands, selects offline prepared managed Python,
retains cache-repeat timings, rejects missing UV/provider/request and unprepared
versions, and checks raw-source selection without changing caller environment.
The existing mixed-Python and Budget launch lanes each require 13 cold-reader
cases without skips, covering PowerShell Core and Windows PowerShell respectively.
Its source-only export in `test_dispatch_construction_source.py` reuses that
lane's prepared lightweight launch environment, not Dispatch's development
dependency portfolio. The optional native maintenance-policy and worker jobs
explicitly prepare the declared bootstrap interpreter in disposable storage
before running private-home fixtures; admission itself remains acquisition-free.
The Windows command-bootstrap and Budget bootstrap-owner lanes each require five
retained selected-readiness cases on their respective PowerShell hosts, including
each unhealthy slot's policy-boundary assertion. All 26 cold-reader and ten
readiness cases retain the same staged closure and assertions; this allocation
keeps the existing six jobs and five-minute limits rather than growing them.
These are policy-before-effects controls, not daemon readiness or host adoption.

Dispatch's POSIX prepared-reader packet includes the actual cold command gate
and session-start hook with poisoned ambient interpreters, offline managed
selection, retained-cache repeats and missing-provider/request/UV negatives.
`tests/test_managed_bootstrap_reader_sh.py` retains exact native counts and
per-entry performance properties in the existing mixed-Python workflow.
These controls prove policy-before-effects and reader selection, not daemon
readiness, installation lifetime or ownership of legacy reconciliation locks.

The mixed-Python native workflow exports Dispatch's original Windows-construction,
snapshot and constructed-publication controls through
`libs/payload-invocation/tests/test_dispatch_construction_source.py`.
This source-only integration selection reuses the already-prepared lightweight
launch environment rather than installing Dispatch's unrelated development
dependency portfolio. The consumer's test functions and fixtures remain canonical;
the export adds no replacement assertions. Exact case/no-skip/performance verifiers
and the existing six jobs/five-minute limits remain unchanged.

Command-owner root-alias controls live in
`libs/payload-invocation/tests/test_command_lifecycle.py`, covering in-process
and inherited leases, unchanged installation identity through publication and
readback, and malformed, foreign, dead-owner and edited-receipt refusal.
Windows uses its real extended-root spelling; POSIX uses an equivalent parent
path. The Worktrees native fixture's existing private command-owner control
separately crosses an actual child process for plain/aliased roots and both
success/failure outcomes. It requires no Copilot or mux execution.
Seven actor-free `tools/promotion_unit_tests/test_command_owner_root_alias.py`
cases retain the provider-verified alias boundary and source/identity/root
refusals in the eligible packet. These source controls do not qualify the
hosted attached-caller lifetime, application startup or installed rollout.

The Worktrees native application-input controls select with
`--test-file tests/native/test_native_seed_application.py` and
`-k "native_application_materializes or native_application_refuses"` through the
contained plugin runner with `--allow-explicit-tiers`. They poison only copied
SDK mirrors, exercise the canonical source preparer, and check both the wheel
input boundary and an actual setuptools-built application wheel, including
packaged command scripts and the fixture generation marker. The wheel control
uses the declared test backend in an owned child without feed resolution.
Manifest mismatch and expired-deadline controls must stop before wheel building.
These checks do not install a profile, launch Copilot or mux, or qualify native
caller lifetime; those remain separate explicitly admitted selections.
Use `--test-timeout 240 --timeout 420 --plugin-timeout 420` for this bounded
artifact packet.

The same file's Windows-only `-k private_mux_adapter` packet compiles finite
echo executables and the canonical namespace adapter, without starting Copilot,
PSMux or a service. It verifies real file-version admission and command census,
and rejects unqualified or changed backing binaries. Existing private-target
and server-wide-command refusals remain unchanged. The adapter derives
compatibility metadata only from a qualified, unchanged backing executable; creation admission uses
no fallback search roots. This packet does not qualify native caller lifetime
or presentation.

The resolver's focused correlation packet selects
`--test-file tests/test_launch_attempt.py -k "deferred_seed_correlation or native_setup_owner"`.
It feeds the actual deferred-command generators into the resolver and checks
exact correlation insertion for isolated module commands and canonical
Windows/POSIX pane wrappers. Legacy direct invocation and typed native setup
remain covered; foreign interpreters, modules and wrappers stay unchanged.
These contained controls write only their private resolution receipts and
never execute the returned Copilot command. The actual-module consumer case
also crosses an isolated Python subprocess and uses the real deferred-module
argument parser, replacing only the final execution effect with an observation.
A passing packet is not native Manager handoff or caller-lifetime acceptance.

The public-caller helper's contained source controls use
`tests/native/test_native_seed_application.py` with
`-k public_caller_leaf --allow-explicit-tiers`. A real ordinary descendant
holds captured output while the installer root exits; the helper must enforce
the supplied absolute deadline and settle its installation-owned capture.
Windows also requires retained partial timeout output; POSIX checks the deadline
and settlement without assuming that optional output guarantee.
An expired deadline must refuse before process creation. These controls launch
no service, WMI child, Copilot or mux. The Driver native service fixture passes
its existing test deadline through both caller Jobs, retaining the existing
10/20-second settlement reserves and a control that cannot expire naturally
before Job closure. Callers without a deadline retain the 30/40/50-second
defaults. Native proof still requires the separate admitted Driver packet;
its 300-second test and 420-second aggregate limits are unchanged.

The Driver packet's pytest root is the selected candidate repository, so its
Driver and process-utility cases retain their real module identities in JUnit.
The contained `tools/test_qualify_driver_service.py` reporting control uses
synthetic cross-project tests and a library-local pytest configuration; it
requires neither a native service nor the native timeout plugin. The strict
result consumer still rejects empty, foreign, missing, duplicate or skipped
caller identities. Reports are not rewritten to satisfy that contract.

The paired Manager fixture checks its source/resource closure with
`--test-file tests/native/test_manager_application_launch.py
-k manager_application_inputs_close_declared_resources --allow-explicit-tiers`.
It copies the canonical standalone build-resource declaration, including Fleet
Manager policy sources, before asking the unchanged closure owner to admit it.
The real-wheel parameter checks the packaged policy modules and both launcher
scripts through an owned, feed-free backend. Use `--test-timeout 300 --timeout
480 --plugin-timeout 480`. This does not install or launch Manager or qualify
the paired attached-caller lifetime.

The focused retained-active-review packet uses
`agent-pull-requests/tests/test_retained_review_adoption.py` and
`services/pr/tests/test_retained_active_reviews.py` through the existing plugin
and standalone runners. Synthetic retained volumes exercise the actual
transition CLI, fresh-process Native/tool inspection, asynchronous contract
negotiation, before/after-replace interruption, same-operation retry, scope and
capacity/deadline/lifecycle refusal, native-ID preservation, actual foreground
Gateway response qualification with larger bodies/receipt reservations, and the permanent
no-new-attempt fence across open/close/reopen. It requires no live provider,
credential or installed-volume migration and does not select a production
recovery receiver.

The `consumer-telemetry-native.yml` finite Windows/Linux packet runs both the
existing Bridge command/custody controls and Dispatch's
`tests/test_consumer_telemetry_command.py` plus legacy telemetry suite through
the contained plugin runner. It also selects the three existing standalone
health/control-authority regressions. Dispatch's real configured HTTP mutations reach
independent fsynced receiver files for two origins and an explicit service
route. This source evidence is not release, installed-service qualification or
completion of the wider consumer-telemetry U3/U4 work.

Its Linux Bridge selection also runs `tests/test_worktree_inventory_posix.py`.
Two cycles each of timeout and cancellation pin the original root and
pipe-holding descendant, observe root exit first, then require that exact
descendant's exit after the existing finite owner settles. The same file
contains controlled owner-selection and unconfirmed-cleanup propagation cases.
These are contained child-process controls, not native Copilot or fleet adoption.

The same native packet selects
`agent-bridge/tests/test_consumer_telemetry_performance.py` and Dispatch's
`wall_cpu_tail` / incompatible-reader controls. JUnit properties named
`consumer_telemetry_performance` and `consumer_telemetry_http_performance`
retain the finite measurements. See
[`docs/patterns/consumer-telemetry-qualification.md`](../patterns/consumer-telemetry-qualification.md)
for boundaries, reproduction, accounting and explicit gaps. Test success does
not establish an overhead service-level objective or release/rollout.

The manual `installation-context-acceptance.yml` `native_daemon_exit` selection
also runs an independent `test_durable_wmi_job_survival.py` job through the leased disposable Windows
owner. It proves WMI daemon survival after strict caller-Job closure, bounded
child termination and exact fixture cleanup; ordinary local containment is
not relaxed to obtain that evidence. The same proof includes expired inherited
Job names alongside live caller Jobs; its retained-membership negative must
still refuse admission after an absent name.

The manual foundation portfolio separates contained functional checks from
Windows production caller-Job loss. After the ordinary runner prepares its
test environment, `tools/qualify_foundation_lifetime.py foundation` or
`first-use` (or its `vault-command` / `vault-bootstrap` service packets) uses
the existing native test owner, renewable daemon leases and
the unchanged 900-second aggregate boundary. Only these explicit lifetime
fixtures permit durable children to leave their caller Jobs; each packet also
runs the queued-installer restrictive-Job negative and bounded-child cleanup.
Ordinary runner containment remains unchanged. Contained hook fixtures retain
their caller Job until owned work settles and do not claim Job-loss survival.
The protected Windows qualification packet `native-driver-service-caller-jobs`
selects the installed standalone Driver service and the restrictive-Job negative
control. It prepares only the Driver environment and uses the same hosted native
owner, source-bound cache lease and exact daemon cleanup. Preparation and execution
share a 420-second aggregate deadline. Both exact JUnit cases must pass; a missing
or skipped prerequisite cannot qualify. The protected workflow supplies its
configured governed feed to this named packet and its independent sanitization
step, extending the existing named-packet allowlist. Generic selections and
non-admitted packets, including other Driver packets, do not receive the
credential. The published controller and an available governed feed
remain prerequisites; declaring this access does not establish a native pass.

The fixed `native-bridge-consumption-ack` packet selects one real native SDK
consumer of the canonical legacy inbox delivery module. It uses the existing
disposable Windows owner, private fixture mux, offline model provider and actual
Bridge ASGI/SQLite receipts. SDK send acceptance and repeated polls must leave
the original input unacknowledged while its actual root-input observation is
held. Releasing that same observation must produce one ACK, one send and the
same event in the original native conversation, followed by exact fixture
cleanup. The packet does not receive the governed-feed credential. Controller
support must be published before submission; registration is not qualification.
Its model-free protocol control uses an explicitly synthetic SDK package and
the existing Node-to-ASGI fixture transport. That control and the actual-header
value check do not count as native execution.
Before delivery, the fixture records SDK loading, session join and metadata
lookup separately, retaining bounded startup errors. Real-Node controls cover
join and metadata rejection without a native process. Startup snapshots are
immutable, so a Windows reader can hold an earlier snapshot without blocking
the next phase; a real-Node held-reader control covers this sharing boundary.
The native owner pins
the original pane incarnation and PID/birth before waiting, retains bounded
private CLI/mux log tails on failure, and checks that incarnation before
retirement. A missing first status or SDK failure is not an ACK failure or pass.
The unseeded launch omits `--interactive`, which requires a startup prompt;
the original Bridge message must remain the conversation's first user input.
Released events use the canonical represented-event projection, preserving the
original event ID while adapting SDK timestamp strings to the Bridge envelope.
The synthetic SDK control includes an ISO timestamp to exercise that boundary.

The Manager download consumer retains the standard seven-day age policy in its
explicit bootstrap UV configuration, so installation can use the prepared lock
without regeneration. An offline real-UV lock/replay control covers that boundary.
Its acquired Git input is removed through the existing fixture-owned Git cleanup
helper before checking the installed Worktrees launcher; read-only Git objects
on Windows do not waive source removal. Bounded child-log tails are captured
before failed-fixture teardown. Service-producing installation retains its
enclosing test Job and captures into fixture-owned files, so an inherited output
handle does not keep a successful installer waiting for service exit. Focused
controls cover root exit with an owned child, expiry before launch and partial
timeout diagnostics under the original absolute deadline.
The application-loader unit regression routes
through the real helper entry wrapper but stops before construction or activation.

The contained installed-application removal-preflight case uses an external
base interpreter and copied installer after deleting construction sources.
It stops only the fixture's original central service, requires a live Host's
runtime lease to refuse exclusive removal custody, verifies further TCP/WS
delivery from the same Host and child, then requires custody after their exit.
This proves reference retention and quiescent admission, not uninstall or
survival after all caller Jobs close.
The ordinary-application artifact consumer installs a real locked Source/profile
fixture, copies its removal owner outside the target and removes construction
sources. It now prepares and reloads the canonical external packet, retaining
the original Source/profile wheels, helper resources and physical/publication
receipts. Canonical cleanup must refuse while the candidate is selected, then
reclaim only the original sealed objects after fixture-owned withdrawal. A durable
external receipt supports settled retry; focused controls preserve changed,
replaced, missing and unlisted objects before receipt preparation and reject new
objects during partial cleanup. The connector packet separately exercises native
live-plugin disable followed by marketplace unregistration, preserves unrelated
settings and retained payloads, and proves repeated absence. These layers do not
constitute an integrated Driver uninstall.
The service-artifact packet adds contained real-service controls for ordinary
and extended-length runtime registrations. Exact original cleanup must retain
the registered scope spelling after physical slot validation. The installed
consumer retires the original service and its canonical lifecycle artifact while
holding service-start custody, retains the independently installed Host's runtime
reference and verifies further TCP/WS delivery before quiescent admission.
Held, live or missing cleanup outcomes block withdrawal without a cleanup retry.
This proves the service-removal seam, not a complete uninstall, native Copilot
conversation or survival after all caller Jobs close.
A separate no-install profile probe copies the real locked wheel set outside
the target, deletes construction/profile inputs and imports both Driver control
helpers under isolated physical base Python. Native birth observation and an
actual operation lock work from that copied set, with native extension modules
restricted to the base interpreter. This qualifies the external dependency
closure, not transaction preparation, withdrawal or deletion.
The canonical packet controls reject changed Source/wheels/resources, unsafe or
partial destinations, incomplete or changed retained packets and fresh-preflight
recovery. Retained evidence survives publication and slot loss. Preparation admits
a live runtime's shared lease; explicitly named service transients are recorded
but excluded from the original cleanup receipt, which still refuses while they
remain. The installed service-artifact consumer now prepares that packet before
retirement with both the original service and independent Host live, and imports
its controls from the retained wheels under base Python. An extended-path endpoint
regression is covered by a cheap Windows alias case. These checks do not qualify
the durable withdrawal/unknown-effect transaction by themselves.
The ordinary installed-application consumer also uses canonical receipted
publication withdrawal and reclamation rather than manual fixture unlinking.
Focused controls prove durable intent before partial publication loss,
same-byte replacement and unreceipted absence refusal, live-runtime exclusion,
and settled retry after the original slot is gone. These filesystem phases do
not settle an unknown native connector call.
The Driver coordinator controls separately require durable service/connector
intent before effects, original identity revalidation before retirement, and no
native replay after an interrupted outcome. Settled retries retain service-start
and connector-activation custody through canonical filesystem phases, refuse
reactivation or changed service owners, and permit only original receipted
partial recovery. Windows alias cases require physical path identity while
preserving exact generation, startup arguments and original file identity.
The installed service-artifact consumer composes these phases from retained
wheels under physical base Python after construction/profile removal: a live
independent Host must first refuse reclamation and continue TCP/WS delivery.
Its finished registration must still refuse reclamation until its original
artifact owner settles the exact receipt; only then may the transaction finish
and retry after slot loss. A separate control verifies reference validation
inside exclusive canonical runtime custody, closing the admission-to-delete
race. These internal lanes do not qualify native Copilot conversations,
cross-host behavior or production caller-Job survival.
The public-removal packet adds native CMD/PowerShell route controls before
target-venv preflight, opt-in callback declaration validation, sealed external
helper retention, changed-selection refusal before service intent and strict
saved-native-snapshot rejection. The service-free real public consumer removes
an installed application after source loss, then retries its retained entry
after slot loss. The separately selected `public_uninstall_preserves` installed
Driver case enters the actual public launcher with no manually prepared packet,
retains live and finished independent Host references, and completes only after
that Host's original artifact owner settles its exact registration. It uses
the same post-slot retained-entry retry, not a second installer or deleter.
Ordinary contained Windows runs and the explicit native Windows owner sample
only their own instance registry in the existing resource-poll loop and retain
birth-matched process handles through strict daemon cleanup, within the original
process-count budget. This prevents a
released fixture PID from being reused before cleanup; it neither signals a
process nor relaxes unknown or reused-identity holds for unpinned records.
A settled receipt's exited handle is released rather than counted against
later sequential instances; present receipts or unconfirmed exits keep their
pins. The existing inventory bound remains independent of the concurrent
process-handle budget.
Default-service acceptance uses the explicit leased native profile too:
an ordinary contained install cannot prove that its service outlives the
constructor's cleanup Job. Service checks read the selected generation's
actual ping endpoint, not the optional Scheduled Task registration.
The manual `diagnostic_stacks` input instruments only copied Windows service
fixtures with one passive traceback capture and installer line tracing. Those packets always remain
diagnostic failures, never native acceptance; rerun without it for qualification.
Diagnostic execution stops after 180 seconds; normal acceptance keeps its
unchanged 900-second aggregate. Both hold the same environment-scoped admission
lease through daemon settlement and sandbox cleanup.
The explicit `foundation-services` residual selection runs only the two Windows
service packets with those same owners and limits. It is not a pass of the full
seven-job `foundation` portfolio.
Linux daemon-scope qualification uses the actual disposable user service
manager and its bus, not a fake bus; only a manager created by that job is
stopped afterward. That does not admit a private-HOME default-service venue:
the Linux Vault default-service cases remain explicitly unqualified under
issue #9448 F9 until the venue owner supplies matching HOME/unit search paths,
bus/cgroup lifetime and authoritative cleanup. Their separate
`UPDATE_DRIVER_NATIVE_LINUX_SERVICE=1` selector is not proof of those conditions.
