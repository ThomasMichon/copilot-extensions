# The turn-key runner

Worktrees' Windows update admission controls live in
`plugins/agent-worktrees/tests/test_update_entry_windows.py`. Contained pytest
proves early refusal through native and Git-sh fronts, read-only/foreground
availability and exact installed-runtime forwarding. The unmocked positive
check requires an explicitly detached/outside-Job Windows host, rather than
weakening the normal runner's restrictive Job. Prepare its interpreter with
`tools/run-tests agent-worktrees --prepare-only`, then run:

```powershell
& "<prepared-test-python>" "plugins\agent-worktrees\tests\test_update_entry_windows.py" --native-breakaway-root "<private-caller-owned-scratch>" --powershell "<absolute-native-powershell>"
```

This dedicated check creates only private profiles and permissive fixture Jobs,
enters the real global/payload fronts with an offline bootstrap, and independently
pins any surviving probe child for exact cleanup. It refuses contained mode;
do not clear its marker or change an enclosing Job to manufacture a pass.
The corresponding pytest positive cases are skipped under containment, not
reported as native qualification. No real installation or request is submitted.

The Manager plugin and standalone test preparers install its application
non-editably through the normal retained-source policy. Both use the shared
cache, whose fingerprint binds that installation shape; embedded first-party
imports must survive private-input cleanup. Other plugin targets and the
separately prepared Bridge remain editable. Production installation and test
selection are unchanged.

The `TestSelectedManagerMaterialization` source-equivalence class is one ordered,
fresh-fixture sequence: fixture creation, full compose, selected compose,
full equivalence, then all 161 SDK byte comparisons and trailing rewrite checks.
Select the complete class, not an individual method. Partial/reordered collection
and missing predecessors fail; the class finalizer removes its owned workspace
and rejects incomplete evidence. Whole-tree equivalence alone has a 60-second
item limit; fixture creation, both compose phases, and SDK comparison retain
30 seconds each.
The native packet retains one 300-second clock from before fixture creation
through cleanup. This allocation does not turn the former compound item's
30-second timeout into a monolithic pass.

Closed-wheel deadline negatives use `negative_source_plugin`: a fresh real
three-package local source graph with non-Python resources, not the full
procutil/ZDD process-owner input. Invalid deadlines use an absent source path
to prove refusal before source lookup. The full `plugin` fixture remains
unchanged for native construction, child lifetime and positive consumers;
the negative graph does not qualify those integrations or replace cold proof.

Source-only tooling preparation selects the owning project's declared `dev`
extra (or flat `dev` dependency group) through
`declared_test_tooling_requirements`, plus the existing runner requirements.
The group is a fallback only when the extra is absent. Malformed metadata
tables or non-flat selected lists refuse before installation; group inclusion
objects are not implicitly resolved.
It does not promote runtime dependencies or `first-party-core` build inputs
into tooling. Source-only cache identity includes that selected requirement
set, so a pre-selection environment cannot silently retain missing dev tools.
A selected packet still uses each owner's source-bound native
environment and lease; package-cache warming alone is not preparation evidence.
The optional declared-tooling proof checks a real isolated tooling environment's
import after canonical retained installation, not application construction.

Worktrees' managed-session admission packet is explicitly selectable:
`tools/run-tests agent-worktrees --test-file tests/test_managed_session.py`.
It uses temporary profiles, real hook subprocesses, both available PowerShell
hosts, owner-stamped installation cells, and the actual extension with a
test-double SDK transport and real Python policy. Native Windows cases observe
two windowless cycles and pin the admission worker across timeout; optional
JUnit output retains individual cold/warm samples and visibility counts, not a
tail-latency or installed-runtime qualification. This does not enroll the
subprocess packet in required unit-only CI or change runner budgets.

The `prepared_cell_membership` selection in that packet stamps real selected
cells through the original resolver, publishes the original linked-worktree
association, then traps interpreter lookup in PowerShell 5.1 and 7. It covers
current reuse, changed install/payload bytes including restored-size/mtime
controls, missing namespace/content witnesses, conflicting payload selection,
wrong registry scope and incomplete older associations under the unchanged
30-second item and 10-second child bounds. Legacy prepared controls remain
separate compatibility evidence. These are isolated native membership checks,
not installed or complete cell-hook qualification.
The seven actor-free producer/adapter controls in
`tools/promotion_unit_tests/test_prepared_cell_membership.py` cover fresh
publication, one-time upgrade without input/Git replay and unchanged-view
no-op, reuse of the original validated bytes with exactly one resolution,
older-SDK, opaque-witness and oversized-source fallback using injected owner/filesystem
boundaries; they belong in unit CI,
not the native subprocess inventory.

The path-gated `prepared-membership-native.yml` workflow separately requires
both Windows shells for the selected-cell controls and exercises real stamped
producer isolation on Linux. The incomplete-association control reaches the
actual original admission CLI and its caller-watch helper, then verifies the
one-time prepared-view upgrade. It remains under the same item/child bounds;
missing native prerequisites are failures in the selected hosted lane.

The selected-owner post-tool routing controls hold only the copied sender's
elapsed clock at zero, isolating real entry/owner/IPC assertions from optional
budget-exhaustion drops. Both real shells, sockets, bounded waits and all receiver
and invalidation assertions remain selected. Phase diagnostics use that controlled
clock; they are not production latency evidence. The separate uninstrumented
cold-process controls retain the actual production clock, 100 ms shared budget
and mandatory notification assertions, without warmup or replay.
The controlled-clock sender cases charge allocation, async connection setup,
stream acquisition and async write setup to that same budget before either
wait; exhaustion never starts an additional wait or retries a notification.

The `plugin-activation` target runs the shared activation transaction suite.
Its `tests/test_preservation_processes.py` packet interrupts real transaction
holders before/after witness publication and during restoration. Worktrees'
`tests/test_update_install_preservation.py` separately covers native acquisition
integration; `tools/run-tests agent-procutil --test-file tests/test_owned_streaming.py
--allow-explicit-tiers` covers POSIX FD progress, absolute deadlines, cancellation
and unverified cleanup. These explicit native packets do not expand required
unit-only CI, and skips are not native platform qualification.

## Shared-host command safety

The host may contain live work from other sessions or users. A temporary home,
`USERPROFILE`, `PSMUX_DATA_DIR`, redirected config, Windows Job or POSIX process
group does **not** prove that an external command targets a private service.
Jobs/groups contain child lifetime, not IPC to an already-running mux, Docker
engine, service manager or WSL distribution.

`run-plugin-tests.py` checks test/helper source before dependency preparation
or collection for literal destructive cleanup, including helpers later started
with Python `-I`/`-S`. The injected pytest portfolio guard and repository-tool
conftest also install a Python audit guard before tests execute. It rejects
server-wide mux shutdown, name/pattern/image-based process termination, global
signals, shared service/WSL shutdown, container/image pruning and known bulk
container cleanup. It also rejects real mux commands without a runner-owned
transport. Neither `--allow-host-state` nor `--allow-explicit-tiers` disables
command safety.

Supported local launchers retain scope validation through their effective
environment and working directory, including `env` assignment/unset/reset,
split-string and directory options. Privilege launchers cannot use inherited
`TMUX` as scope proof, and local scope does not authorize remote mux commands.
Shell inspection covers combined command flags such as `bash -lc`, literal
shell argv bodies and encoded PowerShell bodies in both runtime and source checks.
Source checks also recognize literal exec/spawn signatures and PowerShell
termination aliases. Executable lookups (`command -v`/`-V`) remain harmless
inspection, not commands to execute.
Recognized shell state changes invalidate inherited environment or relative-directory
scope evidence; an explicit absolute private transport can still be verified.
Shell substitutions are inspected as nested command positions. Unresolved
variable, home or glob expansion in a mux namespace is not private-scope proof;
literal argument vectors do not undergo shell expansion.
Quoted data is not a command group; unquoted parentheses and braces are
inspected as nested command positions. SSH options and destinations are
separated from the remote command, and explicit local/proxy command options
are inspected independently.
The supported `env -S` subset excludes GNU-specific expansions and escape
sequences that a shell tokenizer cannot safely interpret. Prefer an explicit
argument vector instead of relying on those additional parsing rules.

For real mux fixtures, use
`plugin_test_command_safety.private_mux_args(tmp_path)` and pass its exact
arguments to **every** client and owner-pool operation. On Windows it creates
a fresh `-L` namespace bound to this runner sandbox; on POSIX it selects a
private `-S` socket. Only POSIX tmux's documented, sandbox-contained `TMUX`
socket is accepted as an inherited transport. A different home/data directory
alone never qualifies Windows routing. An isolated Python fixture owner must
explicitly install the same command guard and validate the received namespace
before starting native work.

Cleanup must retire only the fixture's sessions or identity-pinned process
handles. Do not call `kill-server`, `pkill`, `killall`, `taskkill /IM`,
`Stop-Process -Name`, `wsl --shutdown`, `systemctl stop/restart`, or container
pruning from a test. Exact-PID commands are not ownership proof: establish
birth/handle identity first, refuse changed targets and preserve pre-existing
processes. Never broaden cleanup after a timeout or failed assertion. Preserve
evidence and report an unreaped fixture rather than terminating unrelated work.
Do not install/update the operator's runtimes or rewrite Terminal settings as
test setup.

These are accident-prevention guards, **not an OS security sandbox**. Source
checks recognize literal call shapes, not arbitrary generated code; audit
hooks do not automatically propagate through `-I`/`-S`, native shells or
third-party processes. A trusted fixture must carry its explicit scope through
those boundaries. If routing/ownership or child isolation cannot be proved,
mock the operation or run in a disposable VM/container without live host
sockets, credentials or work mounted. Do not add an annotation or opt-out to
execute a global cleanup on a shared host.

Validate refusal with pure command classification, source-only controls and
harmless executable stand-ins. Never execute the dangerous command as a
negative control, even when expecting rejection. Native qualification belongs
on a disposable worker: keep a fixture-owned sentinel in a separate namespace,
prove it and all pre-existing mux identities survive, and clean up only
identity-verified fixture resources. A passing pytest result without those
checks is not proof of host isolation.

The existing optional `installation-context-acceptance.yml` dispatch with
`interactive_completion=true` qualifies the real mux lifetime fixture on
disposable Linux and Windows workers, plus the private POSIX pane fixture.
Windows uses portable PSMux 3.4.0 in runner temp, pinned by archive SHA-256;
it does not install or register a host service. This lane remains manual and
outside required unit CI. Do not substitute a shared developer desktop for it.
The older 3.3.5 fixture can lose a cursor-response wakeup when control requests
overlap pane creation, blocking even direct Python before its first instruction.
The fixture pin does not change installed muxes or production compatibility.
Windows startup controls overlap private mux requests with four detached
launches, using direct Python and the PowerShell wrapper.
The original worker-startup deadline, real TTY, owner-death and sentinel
assertions remain unchanged. A cursor-position response is sent only after a
startup failure, to diagnose a blocked shell; it never converts that failure
into a passing qualification.

Manager's source-bound test environment installs its ordinary wheel, preserving
the declared metadata of its embedded first-party libraries. Other plugin
test environments remain editable; Manager's separate Bridge test dependency
also remains editable. The cache distinguishes this preparation mode from
an older editable Manager environment, without changing runtime installations.

The actor-free `tests/test_resident_configuration.py` selection executes the
native configuration consumer and qualified owner-report reader with a synthetic
peer transport. It compares direct and resident call/attach loading from a
neutral daemon directory, concurrent repository/source isolation, relative and
directory-marketplace declarations, missing/mismatched context refusal, and
pre-effect direct fallback against legacy or invalid capability replies.
It does not qualify an installed daemon, native desktop behavior or session
handover. Existing transport/lifecycle tests remain separately selectable.

Agent MCP's focused home-binding lane is:

```text
tools/run-tests agent-mcp --test-file tests/test_home.py --test-file tests/test_home_binding.py --test-file tests/test_serve_cwd.py
```

Run it through the bounded supervisor. Fresh child processes use only temporary
profiles and real local daemon listeners, leases and routing publication.
They verify missing, empty, relative and absolute homes across the daemon's
cwd change, named configs/overlays, storage, digest keys and token caches,
with no loose artifacts in the launch directory. POSIX cases additionally
exercise symlink-plus-`..` home overrides and explicit socket paths through real
daemon publication and artifact writes. Existing `test_serve_cwd.py`
retains explicit relative-socket and passive-refusal controls. These native
cases stay outside required unit CI; the packet admits only the dependency-free
home selector's synthetic no-actor controls.

The read-only repository hosting-policy resolver has the explicit
`repository-policy` target, backed by `libs/repository-policy/tests`. Run
`tools/run_tests_in_devcontainer.py repository-policy` through the bounded
supervisor for canonical/legacy/marketplace parsing, negative-policy precedence,
fresh checkout selection and actionable refusal controls. This target neither
launches agents nor changes adoption state. Consumer entry-point and receiving
boundary tests remain with their owning plugins; passing the resolver target
alone is not proof that every managed launch is covered.

The dependency-free worktree identity codec has the explicit
`worktree-identity` target, backed by `libs/worktree-identity/tests`. Run it
through `tools/run_tests_in_devcontainer.py worktree-identity` with the same
bounded supervisor used for plugin suites. Worktrees' compatibility and
consumer tests remain in its own target; repository packaging contracts live
in `tools/test_worktree_identity_packaging.py`. These periodic/source checks
do not enroll new tests in the unit-only promotion packet.

The Entra Gateway driver has the explicit `gateway-entra` target, backed by
`libs/gateway-entra/tests`. Run it with `tools/run-tests gateway-entra`. The
runner installs the package `dev` extra and this checkout's
`fleet-manager[runtime-authentication]`, so the user-provider tests exercise
the real common verifier. Like the identity codec, it is a periodic/source
check, not part of the unit-only promotion packet.

The local runner measures each plugin from dependency preparation through final
sandbox removal. Its aggregate timeout cannot turn a slow cleanup into a pass.
After containment verifies that a group's processes are gone, one cleanup worker
removes that group's private pytest directory while the next group runs. Shared
environment roots and immutable fixture seeds outside those directories remain
available until the plugin finishes. Every queued removal is joined, including
failure and cancellation paths; cleanup failures are explicit. Unverified
process teardown retains the current sandbox, even if an earlier group's
cleanup also failed. The process, storage and per-item/group limits are unchanged.
These focused runner contracts do not qualify a complete suite's timing budget.

Bridge's generated Windows management and payload launchers have a focused
binary/prompt smoke in `tests/test_payload_invocation.py`. The full native
matrix is explicit T3, preserving the default fast portfolio:

```text
tools/run-tests agent-bridge --allow-explicit-tiers --test-file tests/test_payload_invocation.py --test-file tests/test_carrier_stdio.py
```

It compares actual generated direct-PS1 and retained CMD bodies on PowerShell 7
and Windows PowerShell 5.1, with real selected-runtime resolution, arbitrary
binary frame boundaries, held-open stdin, clean EOF, separated streams and exit
codes. The staged runtime also executes the real carrier protocol. A strict
caller-owned Windows Job proves cancellation retires a pinned live descendant.
Fixtures never install into the operator's runtime or contact a live peer.
The Windows PowerShell 5.1 native prompt case uses its encoded command boundary:
that host rejects the standalone `-` argument before executing a `-File` script.
Only the fixture-owned command/arguments are encoded; the quoted multiline
prompt remains raw stdin. Framed carrier cases still exercise `-File` directly.

Bridge's `tests/test_worktree_owner_launch.py` separately checks the owner
trampoline's exact Windows argv, sanitized environment, inherited stream objects,
no-window flags and exit status. Its native pipe cases deploy the real resolver
into a temporary profile, construct a private versioned peer and run the actual
isolated trampoline with an empty PATH. They require Unicode/spaced stdin and
arguments, separate stdout/stderr, scrubbed caller routing and exact exits 0/7.
Select that file with the same contained runner; existing native deadlines and
platform skips remain unchanged, with no new required-unit CI enrollment.

The source and candidate Linux full-suite declarations use exactly two
work-stealing pytest workers for Worktrees only. Both workers remain inside the
same runner-owned containment boundary and unchanged 30-second item,
300-second group, 900-second plugin, process, memory and temporary-storage
limits. Guard, collection, baseline and unrelated steps do not inherit those
worker options. The local runner remains serial unless explicitly configured;
activation of preserved Main declarations is separately reviewed. These options
do not count as complete budget evidence until the exact full run succeeds.
CI's worker options also require an owning promotion run, so ordinary manual
validation of an older released Main stays serial and does not require a test
dependency that has not shipped there yet.
The initial paired disconnected Linux run executes all 17 groups with the same
11,941 passes and 336 skips: serial 560.951 seconds versus two workers 348.064
seconds, including preparation and cleanup. This is local execution evidence,
not a substitute for the exact hosted release gates or Windows margin proof.

Candidate Bridge validation also opts into exactly two work-stealing workers
inside its existing ordinary Linux job. The owning `promotion_run` is required;
older released Main validation without that input stays serial until the
test-only dependency has shipped. This adds no matrix entry or parallel
pipeline, retains every test and native subprocess boundary, and shares the
same item/group/plugin, process, memory and temporary-storage limits. It does
not increase the preserved Main job's eight-minute budget. Local complete
execution and actual hosted candidate qualification remain separate gates.
Its real relay-probe fixture reserves an ephemeral listener before starting
the probe, and completed-slot harness cleanup looks up its optional function
directly rather than searching unrelated commands or autoloading modules.

The existing artifact-readiness suite also executes the immutable release
materializer against current direct and nested retained-flat source references.
On Dev's legacy controller it reads the actual `origin/main` controller; an
exact generated candidate retains its preserved controller but replays the
unmaterialized manifests and libraries from its recorded exact Dev commit,
not its already-rewritten payload. A real generated Git checkout exercises
that boundary, with altered generated library bytes and refused missing,
invalid or unavailable source identities. Full Git history is
required, as in both existing artifact-contract CI lanes. The fixture loads
only pinned Git helper files in an isolated child, verifies materialized bytes
and rewritten paths, and retains the obsolete-helper refusal as a negative.
It does not build, install, publish or qualify an artifact.

Source-installer smoke contracts cover receipt changes, canonical snapshot
publication and generation selection with small assembled payloads. Logger and
Vault additionally share an explicit full-install lane in Logger's
`tests/test_source_runtime_install.py`: it stamps the complete assembly, makes
the publisher unavailable, provisions and reuses the immutable runtime, then
checks installed commands and failed-candidate preservation in separate bounded
tests sharing one healthy installation. Run each plugin parameter separately
through the bounded supervisor with
`COPILOT_EXTENSIONS_SOURCE_INSTALL_FULL=1` in the runner's environment:

```text
tools/run-tests agent-logger --allow-explicit-tiers --test-file tests/test_source_runtime_install.py -k "(stamp_provision_reuse or failed_source_candidate) and agent-logger"
tools/run-tests agent-logger --allow-explicit-tiers --test-file tests/test_source_runtime_install.py -k "(stamp_provision_reuse or failed_source_candidate) and agent-vault"
```

These expensive full-install cases are not unconditional required smoke tests.
They do not start a deployed service or request credentials.

Native tmux pane targeting and seeded New/Resume handoff have a focused lane:

```text
tools/run-tests agent-worktrees --test-file tests/test_mux_active_pane.py --test-file tests/test_launch_seed_state.py
```

The native cases use a test-owned foreground tmux server and private socket,
never the user's default server. They exercise both active-pane lookup helpers
and the final cold-handoff guard with real staged-prompt state and a recording
backend, including rejection of a different pane without consuming the prompt.
The companion argv cases preserve psmux target syntax. This module belongs to
the existing fast contract-guard lane, so ordinary PR CI exercises its native
cases on Linux rather than only collecting them. POSIX GitHub Actions refuses
missing tmux instead of silently skipping that proof. Local native cases skip
when POSIX tmux is unavailable; this is not a live Copilot or Windows psmux test.

The Windows status-monitor console regression keeps the at-most-one hidden
terminal host and zero visible-window/focus assertions across eight psmux
probes. Its process census rejects a parent edge only when readable Windows
creation times prove the child predates that numeric parent; unavailable
identities remain conservatively counted. Focused controls cover reused root
and intermediate PIDs, unavailable identities and multiple real terminal
hosts. A native failure records parent/birth/baseline observations and actual
probe-console membership. These diagnostics do not by themselves establish the
cause of the tracked hosted seven-host occurrence (#6266).

Source-bound native lifecycle and restart-evidence contracts use the existing
bounded runner:

```text
tools/run-python tools/run_tests_in_devcontainer.py agent-worktrees worktree-manager -k 'test_native_lifecycle_source or test_tracking_session_registration_write or test_tracking_session_deregistration_write or test_native_hosting_evidence or test_restart_observer or test_restart_evidence or test_hook_ipc or test_register_session'
```

The fixtures cover original-source transport, real held-file ownership, source
PID/birth mismatch, delayed historical End versus a replacement self-claim,
source-bound Start through PID-only catalog refresh and matching End cleanup,
timestamp-less Start replay with released claims and duplicate historical End
without title mutation,
same-UUID replacement before or after title input is read,
source-aware legacy End cleanup without fabricated proof and a source-changing
already-linked handoff surviving a stale save,
warm End over real resident IPC with two same-UUID records and an explicit
binding outside cwd,
history-pruning ambiguity including complete source removal, bounded sticky
pruning fences across stale saves and saturation, pre-dispatch old-daemon refusal with a real legacy
peer whose mutation handler stays uncalled, installed-bin helper loading,
the 256-entry retained-history boundary, tombstone-visible closure and
shutdown/cancellation ordering across inferred exits. Closed or definitively
consumed unknown-End unmapped history does not dilute live polling, but a new
live mapping re-admits its subject. Journal compatibility, marker validation,
same-generation persistence and execution-generation reset are covered separately
from inferred-End corroboration.
They do not reboot a machine, kill a
production session, qualify Windows native source capture, or prove acknowledged
restart-seed delivery. Those remain separate native integration obligations.

Default-off recovery configuration and native notification transport use:

```text
tools/run-python tools/run_tests_in_devcontainer.py worktree-manager -k 'test_manager_config or test_restart_capabilities or test_restart_notification_runtime or test_restart_notification_thread or test_restart_notifications'
```

The disposable transport tests exercise actual pipe-FD ownership, inhibitor-before-
subscription ordering, checkpoint/cancellation/rearm, owner and bus loss, spoofed
signals, immediate SQLite lock refusal and FD cleanup before coroutine pickup.
`test_restart_notifications_dbus.py` additionally uses a private `dbus-daemon`
and negotiated SCM_RIGHTS; it never connects to the host system bus. That native
fixture skips explicitly if the binary is unavailable (including the standard
isolated image), so such a run is not actual D-Bus qualification. A disposable
derivative of the same pinned, hardened image with Debian's `dbus-daemon`
installed can run this fixture without changing the wrapper's filesystem,
credential or network isolation. At production daemon cadence, the private-bus
fixture also delivers a real shutdown signal while ordinary work stays blocked
for 1.25 seconds: checkpoint and inhibitor release must occur within 0.75 seconds,
before the one-second native delay expires. It asserts the notification thread
and its event loop are closed before the actual daemon lease is released.
Thread fixtures prove exclusive adapter ownership, stale-admission refusal,
drain waiting through cleanup, safe undrain and visible startup/I/O/cleanup
failures without busy retry. Default-off/passive paths create no native owner.
Actual adapter pipe-descriptor failures cover both the active inhibitor and
unclaimed reply descriptors, during pump-time and shutdown cleanup. Failure
must survive later adapter state changes and keep runtime drain/close unclean,
even when adapter cleanup records the error without raising.
These contracts do not prove hard real-time OS/filesystem bounds, real host
shutdown/startup coverage, automatic enrollment or acknowledged Resume.

Explicit exact-original restart Resume and read-only outcome composition use:

```bash
tools/run-python tools/run_tests_in_devcontainer.py agent-worktrees worktree-manager -k 'test_native_restart_launch or test_embody or test_bridge_acquisition_launch or test_native_restart_check or test_restart_owner_check or test_restart_launch_inspection or test_restart_capabilities'
```

These contracts cover real concurrent owner processes, owner death after the
native invocation boundary, private/fsynced uncertainty before invocation,
failed outcome publication, corrupt/indirect receipts, changed owner policy,
unknown mux absence, typed staged seeds, exact UUID/full interactive STATUS
FIRST argv and read-only frozen-attempt/outcome binding. The process tests keep
the real locks and durable state; native epoch, process liveness and mux creation
are synthetic. The explicit acknowledgement fixtures exercise actual owner
policy/hosting reduction with synthetic process observations, retained original
activation history and fresh invocation ancestry. Wrong native/ancestry/boot,
head/incarnation changes, missing holds, intentional End, pruned sources,
opaque/other claims and pending prompts must not publish an ACK. A real child
exits after durable ACK publication; an exact repeat must retain the same
receipt without another native invocation. Manager fixtures accept only the
exact typed version-2 acknowledged binding, retaining false restored/automatic
flags and a qualification blocker. They do not launch Copilot, prove prompt
readiness or actual seed consumption, or qualify automatic startup/platform
recovery.
Canonical self-session claim regressions cover the actual native Start
transaction's persisted claim, unchanged owner bytes through exact-original
Resume, wrong machine/project/worktree/UUID, released/producer/opaque/duplicate
or mixed claims, inbound/dispatch/released-ledger fences, and replacement during
preflight. Persisted launch-admission cases clear the writer cache before the
owner reread; opaque dispatch metadata must survive actual YAML serialization.
Concurrent owner processes and post-invocation owner death exercise
both an empty ledger and the original self claim with real locks and durable
uncertainty. The provisional check makes no self-claim provider callback;
task-policy snapshots still cannot authorize a launch.

Exact-original survivor inspection uses:

```text
tools/run-python tools/run_tests_in_devcontainer.py agent-worktrees worktree-manager -k 'test_native_restart_survivor or test_restart_survivor_inspection or test_native_restart_launch or test_native_restart_ack_platform'
```

These fixtures distinguish fresh exact-original native hosting from historical
launch/ACK receipts. Stale or missing holds, unknown/dead hosting, wrong
head/path/incarnation/epoch, intentional End, pruned/ambiguous original history,
non-increasing activation/revision, pending seeds and task/inbound/profile
policy cannot confirm a survivor. Current owner/epoch changes during the read
invalidate the snapshot. Real child processes exercise persisted owner reads
and the Manager's engine JSON boundary without changing YAML or frozen SQLite
bytes; process/epoch/mux facts remain synthetic. Ordinary default-off inspection
makes no owner call. No case grants adoption or seed-ACK authority, launches a
native CLI, or qualifies automatic recovery.

Receipt-history fixtures retain the original ACK while launching and
acknowledging a separately frozen next-boot request. They refuse different
requests after either unacknowledged state, changed head/source/activation,
reused UUIDs, boot cycles, malformed history and exhausted counter capacity.
The exact 16-entry limit and aggregate 32-KiB boundary are checked independently,
including a pending receipt that fits but whose maximum valid future ACK would
not. Publication failures before/after the native boundary retain either the
prior acknowledged history or durable uncertainty without retry authority.
Read-only owner/Manager checks retrieve older frozen targets only within the
same platform/environment; current-owner inspection remains boot-strict.
Real owner processes cover concurrent reservation and crashes both before and
after synthetic mux invocation. No fixture qualifies a real native recovery.

Manager-owned durable receipt observation uses:

```text
tools/run-python tools/run_tests_in_devcontainer.py worktree-manager -k 'test_restart_outcomes or test_restart_attempts or test_restart_launch_inspection or test_restart_owner_check or test_restart_notification_runtime'
```

The lane covers additive version-1 migration, unchanged frozen payload bytes,
typed exact-request outcomes, monotonic state and immutable ACK binding,
orphaned/malformed/oversized storage, write failure and capacity refusal.
At the actual 4096-attempt boundary, failed freezing of a new candidate must
still permit an existing uncertain receipt to advance, without eviction.
Unconfirmed startup evidence still prevents that historical owner call.
Real child processes crash before COMMIT or after publication, both during
migration and later updates; concurrent owner observations retain the newer
receipt without replacement or retry. Active opt-in polling is bounded and
fair, skips historical ACKs and preserves their original target boot.
Unavailable or stale owners cannot erase uncertainty. Default-off, passive and
draining generations make no owner call. A real existing-daemon loop fixture
observes under its lease/mutation fence, and a blocked owner read keeps drain
busy until it returns without persisting after admission closes. Ordinary
inspection reports retained outcomes without owner I/O or schema migration.
These are durable receipt and daemon-lifecycle contracts with synthetic owner
responses, not live native Copilot readiness, seed consumption or automatic
startup qualification.

Positive owner/Manager ACK fixtures use the mux producer's actual `$1:100`
incarnation shape, including the leading dollar sign, rather than a
synthetic token alphabet. Newline and delimiter-bearing tokens remain refused.
`test_native_restart_ack_platform.py` is not POSIX-skipped: unsupported platform,
container or unavailable-epoch capture must return a structured refusal before
configuration, lifecycle/admission locks or Unix-only receipt I/O is reached.

Frozen restart-attempt identities and historical owner bindings use:

```text
tools/run-python tools/run_tests_in_devcontainer.py agent-worktrees worktree-manager -k 'test_native_hosting_evidence or test_restart_observer or test_restart_evidence or test_restart_attempts or test_restart_capabilities or test_restart_notification_runtime'
```

Provisional current-worktree checks additionally use
`-k 'test_native_restart_check or test_restart_owner_check'` with those same
two release units. The tests cover exact incarnation/head/lifecycle/activation
binding, pause/seed/task/claim/profile refusals, changed owner observations,
transcript/mux/liveness blockers, target-epoch skew, malformed input and typed
response mismatch. Failed/denied/timed-out mux probes stay unknown, confirmed
empty listings qualify absence, and existing dotted worktree names use their
canonical mux encoding. One actual child reads persisted owner YAML and a separate
Manager/engine process fixture verifies the no-update/no-reconcile environment
and unchanged real attempt storage. Process observations and native epochs are
synthetic; these fixtures do not launch Copilot, qualify action-time task policy,
reserve a recovery launch or prove restart-seed acknowledgement.

Current task-policy snapshots additionally use:

```text
tools/run-python tools/run_tests_in_devcontainer.py agent-dispatch agent-worktrees -k 'test_native_restart_policy or test_native_restart_check or test_claim_providers or claim_status'
```

This lane covers the opt-in owner API's reduced SQLite snapshot, explicit
writer/native owner/generation/hold/steer/waiter checks, old-coordinator and
missing-field refusal, and unchanged default callback output.
Submitting two steering instructions while `awaiting_steer` and
`resume_requested` are false must block qualification; partial consumption
keeps the blocker, and consuming the final entry restores only a provisional
match. Missing or non-Boolean inbox evidence also refuses.
An actual CLI
child makes only the task-policy HTTP GET; another child reads persisted
worktree YAML and invokes its registered callback process with the exact writer,
opt-in flag and no-self-provision environment. These are disposable protocol
fixtures, not live task acquisition, automatic launch permission or native
restart qualification. Mixed/legacy/released/producer claims remain blocked;
generation snapshots are not reservations.
Persisted-record regressions cover unknown/null/structured claim states and
malformed claim collections through actual owner load/save. `test_claim_codec`
checks the retained `metadata_opaque` marker, conservative placeholders and
unchanged valid/legacy wire shapes. Normalized active state cannot become
restart admission proof; ordinary finality handling stays conservative.

The frozen-identity lane covers no-write default/passive/inspection paths, legacy
binding refusal, original-snapshot retention, cancelled-shutdown fences, private
storage, corruption/schema refusal and atomic capacity rollback. Two real
processes prove concurrent freeze deduplication; a disposable child exiting
after insert but before commit proves crash rollback without discarding prior
attempts. These are metadata/transaction contracts, not owner/task admission,
native launch, seed pickup or platform restart qualification.
Malformed SQLite column types, truncated databases and orphaned sidecars must
block without losing state or preventing ordinary mux startup. Initial and
promoted daemon activation share the drain-visible mutation fence; admitted
freezing prevents idle-drain acknowledgement, and draining blocks a new freeze.
Extreme numeric timestamps and deeply nested JSON exercise the same structured
blocker across both the source-evidence and attempt journals.

Canonical native machine-record repair has focused existing-linked-Git and
removed-record lanes:

```text
tools/run-tests agent-worktrees --test-file tests/test_machine_record_repair.py --test-file tests/test_machine_record_history.py
```

The removed-record fixture also drives the real CLI from a fresh knowledge-only
registration without a projects entry or local project config. It verifies
read-only preview, exact scalar replacement and preserved alias relationships.
Existing linked-Git proof and native/guest refusal remain separate contracts.
Legacy handoff fixtures explicitly model their non-Git anchors as having no
in-repo settings, asserting those files remain absent. Receiving machine-local
YAML and machine-registry readers remain real, with a fresh memoization scope for
each offer/accept transaction. No snapshot crosses a topology edit or retry;
record/registry locks and native Git leases remain real. The ordinary item and
suite deadlines are unchanged.

Bridge's owned-reader cancellation tests cover both the sample join and the
native-command join. Non-cancelling task waits retain detached ownership and
existing deadlines while late failures are consumed without abandoned-shield
exception reports, including on Python 3.14.
The separate native HTTP/2 peer consumes the redirect request body before its
307 response; its evidence probe verifies body consumption and no forwarding.

Historically, a discovery job admitted standalone fleet, Manager and Dispatch PR
jobs before runner allocation through `tools/ci_job_admission.py`. Dev PR CI no
longer calls that selector; it remains a standalone tool.
`tools/test_ci_job_admission.py` exercises pinned real-Git inputs, dependency/
unknown-path widening, actual job expressions and required aggregate refusal;
`tools/test_fleet_ci_scope.py` retains all six Linux/Windows partition contracts.
The contract selection runs once per platform's planner partition, not twelve
times. Non-PR full/manual/promotion coverage remains enabled even when discovery
is skipped or fails; the existing aggregate still decides overall success.

Guest-environment coverage runs the actual Python, Bash and PowerShell CLIs
with only operating-system observations substituted (account home, guest kind
and machine-id). Each writer's private registration is read repeatedly by all
three runners with and without direct-entry variables. Exact profile snapshots,
registration mode, foreign/conflicting identity and malformed-version controls
retain real filesystem, parser, lock and atomic-write behavior. All three
writer parameters participate in `installation_context_smoke` on native POSIX;
native Windows tests separately cross both installed PowerShell hosts and
prove inherited WSL/OS labels do not confer guest identity. Targeted Worktrees
doctor tests cover explicit enrollment, repeated SSH-style no-write calls and
refusal before unrelated repair machinery.
Separate enrollment-admission fixtures inject another completed registration at
real lock entry, using the native atomic writer. Every runner must revalidate
the newly visible identity, refuse a conflicting name and retain canonical
case for an idempotent enrollment; lock ownership and cleanup are not mocked.

Remote ACP's focused contract/ledger tests and independent synthetic-process
consumer lane run together:

```text
tools/run-tests agent-bridge --test-file tests/test_remote_acp_transport.py --test-file tests/test_remote_acp_sessions.py --test-file tests/test_remote_acp_peer.py
```

The peer uses a disposable locally trusted synthetic certificate and Hypercorn:
actual negotiated TLS HTTP/2 with connection/session SSE, and actual WSS
upgrade. It checks explicit structured permission/form roundtrips, cancellation,
auth refusal/refresh, cookie affinity, redirects-off, disconnect/load without
prompt replay, capability mismatch without a write and independent server
survival after client close. It does not contact a deployed remote agent or
prove deployment readiness. Existing ACP/client/API tests retain local/provider
regression coverage; the new lane is bounded rather than an exhaustive fleet
matrix.

Bridge's CI smoke job retains the full contained suite and fresh independent
peer processes. Its bounded job budget is 12 minutes (the same native-consumer
exception as dispatch/index): an observed complete run exceeded the former
eight-minute job limit during cleanup despite passing test steps. Other plugin
budgets and the required aggregate gate are unchanged.

Bridge's tolerant-wire-reader guard continues to cover every discovered peer
model. Its explicit local-configuration classifications are the immutable remote
target, contribution, binding and auth-approval settings: unknown configuration
fails closed instead of silently ignoring a typo. Subclasses do not inherit
that classification. Catalog/source tests cover enabled payload ownership,
non-runnable missing bindings and exact URL/auth policy. The native TLS lane
also crosses ordinary roster/detail/create and remote resume for configured,
URL and contributed targets with a real custom-scheme header.
Remote replay tests also include unfinished historical
tools, checking live tracking and telemetry after load, database restore and
event-log rebuild.

The shared `agent-procutil` daemon-broker unit suite covers authenticated frame
bounds, adopted finite native handoff, containment opt-out, partial-start
cleanup and adoption failures. Its Windows-only native regression launches from
a windowless parent in both breakaway-permitted and breakaway-forbidden
kill-on-close Jobs. Each mode runs two full launch/stop cycles and observes
actual daemon survival, exact argv/environment, split logs and zero attributable
visible windows or foreground changes. A separate broker-handle case checks
wait timeout, termination and actual exit status. The forbidden-breakaway cases
fail rather than skip when lifetime escape fails; contained-mode execution
instead proves that the daemon dies with its caller's Job.
The redirector-fallback case also runs two native cycles; standalone import
tests cover both an alias-loaded single file and a minimal package. Consumer
checks exercise the real Session Host zipapp and the actual standalone
Worktrees lifecycle loader. Fault-injected cleanup waits/closes verify
independent cleanup, normalized errors and refusal to retry with uncertain
process ownership.

Pull Requests' installer wiring contract covers both canonical development
references and self-contained materialized payloads. Its fixture invokes the
real installer-engine materializer without changing the source wrappers or
canonical assets. Both language variants must use the same layout; materialized
engines and their required support files must exist locally and match the
canonical bytes. Missing or modified assets and mixed source/local references
remain failures, not accepted release-layout variations.
Its separate synthetic legacy-source transaction fixture carries the complete,
byte-checked canonical `versioned_runtime*` family rather than unrelated cell
bootstrap inputs. Native construction/reuse and installed-closure retention
remain real; full cell payloads stay in their own acceptance lane. Each native
harness owns its child tree and reaps pipe-inheriting descendants on timeout
within the unchanged query/item deadlines.

Bridge's native PowerShell/Bash completed-slot admission and serving-reconcile refusal
matrices use a minimal plugin payload. Both setup and admission still compute
the real fingerprint and use real versioned-runtime evidence; dedicated
shared-library fingerprint cases retain the full transitive fixture. This
keeps unrelated MSYS hashing subprocesses from consuming the admission cases'
unchanged 30-second item budget. Install and update partitions retain every
case without extending the 300-second suite budget.
Two separate-process rerun cases prepare a completed slot once and invoke the
extracted update function twice, checking receipt bytes and mtime, slot and
receipt identities, and slot contents. They carry a 120-second item bound for
the three native invocations. Installer locks, drain, build, manifest and
serving remain faked, so these cases are not whole-update or native-lock proof.
They run in the periodic Linux plugin suite, not the actor-free PR unit packet;
the periodic Windows job remains unenrolled.
The current-daemon native fixture starts independent cold daemon and CLI
processes concurrently. A stdin barrier holds the actual CLI entrypoint until
the daemon is verified ready; neither process is pooled or replaced by a mock.
Their imports and consumer execution share the same 25-second budget, with
cleanup inside the unchanged 30-second item cap. IPv4 exercises reconcile and
IPv6 exercises the read-only installer probe. Fresh-root cases retain ordinary
`python -m agent_bridge` invocation.
Native fixture processes are contained before execution: required no-breakaway
Jobs on Windows, owned sessions/process groups on POSIX. Bounded teardown covers
broker descendants even before a serving-worker receipt exists; an injected
early-failure case verifies both actual processes exit. Real worker CLI cases
also prove missing/corrupt serving credentials stay unchanged, while ordinary
startup retains first-run credential creation.
The same native lifecycle fixture also exercises a supported non-default
loopback bind and graceful start/stop/reconcile. The stopped case compares
runtime files after confirmed native exit, excluding only its own log/output
files, and requires inactive success without activation or runtime writes.
Conditional cutover's native contention checks retain their one-second limit,
measured from actual holder acquisition. Earlier healthy publication/fixture I/O
is not part of that contention interval; the native lock and whole-item deadline
remain real and unchanged.
Real stalled-probe regressions establish descendant readiness and birth-bound
Job/group custody before the forced 0.8-second capture; that fixture input is
not a bootstrap allowance or the production 30-second authentication timeout.
Communication and retirement stay real. On Windows, known pending termination
may receive one same-pinned-handle exit confirmation, capped at 1,000ms inside
the existing five-second actor window with one second reserved for heartbeat
and diagnostics. Failed/unknown observations remain fatal; identity, custody,
absent stop, signaled exit and stable heartbeat must hold before watchdog
expiry and fixture Job close. No production timeout or containment is changed.
The finite Windows probe actors do not import the unrelated process runtime
before publishing readiness. A poisoned-runtime-module regression proves this
dependency boundary while retaining the ten-second readiness and five-second
active windows.

Windows census transport writes compact JSON directly to explicit UTF-8 stdout,
without host formatting. Its native synthetic-data regression round-trips a
command line longer than 400,000 characters with Unicode and control characters;
real durable-launch and cutover tests still exercise the actual CIM inventory.

Budget Guidance's installer fixture supports both development and materialized
payloads through the real materializer. It preserves an embedded dependency
byte-for-byte and fails visibly
for an incomplete embedded manifest/package rather than repairing it from the
development checkout. The cross-platform fixture guards cover both layouts,
source immutability, and malformed embedded input; installer behavior is unchanged.
The billing-response rejection matrix uses short explicit parameter IDs while
retaining its 65,537-byte oversized input, so Windows can set pytest's current-test
environment value without preventing the actual 65,536-byte boundary check.
External-reader fixture snippets use isolated, no-site Python because they need
only the standard library. The real reader, process cleanup and existing
half-second deadline still execute; unrelated editable-package startup is not
part of the fixture's parse/exit/byte-bound classification workload.
Native failed-install and retry cases execute the real PowerShell installer from
a standalone fixture completed by the real dependency materializer. The payload
has no file-pointer or installer-engine references to expand. Fixture copies
omit only their own top-level tests and runtime caches, retain embedded
dependency test/data inputs, and use at most 16 copy workers with propagated
errors. The fake UV's stdlib-only driver uses isolated no-site Python, and the
native child receives explicit executable/module paths and disabled PowerShell
telemetry. Real installer execution, failure injection, slot/selection assertions
and existing item/child deadlines remain unchanged.
The verified-session quota guard checks one absolute acquisition deadline before
and after RPC phases and passes only remaining budget to each RPC. Deterministic
clock cases prove completed late values are withheld; separate real async cases
retain cancellation checks at first status, quota and final status.

The registered-repository Git-probe guard follows the real `repos._git` to
`git_ops.git` call chain. It checks headless options at that subprocess owner,
the existing 60-second bound and UTF-8 capture policy, and removal of inherited
repository/config selectors while retaining unrelated environment state.
The companion real-Git identity test and native registered-only first-touch
CLI test remain process-boundary coverage rather than mocked-runner evidence.

The install-contract machine-gate probe exercises actual policy, gate, planner
and execution-barrier source with synthetic config/inventory/installer
boundaries. Registered and module plans cover forced and ordinary Windows/Linux
updates, explicit enabling repositories and anchor fallback, missing manifests,
universal runtimes and detection failures. Source-mutation tests independently
break each planner and the shared policy/barrier; the production guard-wiring
test prevents these probes from becoming an unwired helper. This source-level
contract does not substitute for native installer or installed-update proof.

Runtime purge contracts retain the original install-lock identity and active
staged sources while removing runtime/config contents. The existing tool guard
suite collects native POSIX flock, live PID-fallback, link-target and failure
cases. Linked roots with terminal slash/dot components must be refused, and a
symlink followed by `..` must purge only the physical directory holding the lock.
Root/home resolution preserves trailing newlines and ignores `CDPATH`.
An unprivileged mode-0300 case holds the real transaction lock and requires
unreadable roots to fail; its source-mutation control reproduces the old false
success without changing item or job deadlines.
Vault's transaction suite runs the real shared helper under both Windows
PowerShell 5.1 and PowerShell 7, with a held lock, open staged source and outside
junction target. Native PowerShell purge cases compare home directory identities
through linked ancestors while retaining legitimate aliased runtime paths; the
existing POSIX guard also exercises that helper under native PowerShell.
Native consumer cases exercise supported uninstall entrypoints
and read-only previews in fresh roots; service APIs are isolated, never live.
Pull Requests retains its existing 300-second production wait: its immediate
native lock probe and source-wiring test cover contention without stretching a
test deadline to wait out that default.
Its fresh-payload fixture invokes the real engine materializer, then runs the
actual marketplace-path self-stage/uninstall twice under native PowerShell and
POSIX Bash. The next invocation reaps the prior dead stage while an independently
live stage survives. Immediate self-stage cleanup is not the v4 protocol.

The Worktrees standalone instruction-preflight fixture copies runtime files
with at most 16 workers, waits for every copy and propagates copy errors.
Byte-preservation and cache-exclusion guards cover that fixture separately.
Native PowerShell and Bash preflight checks assert the framed launch-progress
events while retaining the existing test and subprocess deadlines.

The Worktrees bootstrap fixture also copies its complete plugin payload with
at most 16 workers before the real release materializer closes the dependency
graph. Copy failures propagate, and byte, file-mode and modification-time
guards cover the staged input. Installer source assertions follow the isolated
UTF-8 runtime arguments and direct installation-context helper invocation.
The shared PR repository seed pins `core.autocrlf=false` in its own local Git
config, so copies retain identical blobs even when system Git configuration
enables line-ending normalization. Its regression creates the matching squash
commit, pushes it and runs the real pull-forward operation; production Git
configuration and rebase conflict handling remain unchanged.

Landing explanations evaluate each base's complete evidence once and reuse
those checks only while forming that read-only report. Its creation-history
queries share a context-local snapshot that is discarded even when the report
raises. Native Git regressions add an empty commit or expire actual reflog
evidence after a report, requiring later reports and pruning checks to read
fresh state. Report fields, refusal messages and provider validation remain
unchanged. Historical cross-base cases copy complete prepared Git topologies
for both publication bases, retaining independent objects, refs and reflogs;
each case still performs its own later commit/revert, rewrite, expiry or
shadow mutation and original safety assertions.

Config-overlay regressions require self-hosted lookups to retain base and
machine-local sources without resolving an unused state root. Stateless and
external-state configurations still resolve the knowledge overlay on every
call, including changed or removed bindings. `config_sources` owns this read
path; `state_root` re-exports the same types and function for existing callers.
`tests/test_related_knowledge.py` additionally checks binding-driven related
synthesis, canonical registration, collisions without policy-trust promotion,
ambiguous sources and preservation of ordinary self-hosted configuration.
The opt-in T3 `tests/native/test_related_knowledge_native.py` uses real Git
bare/linked-worktree fixtures and the installed CLI to exercise list/resolve,
aligned-only planning, narrative-scaffold refusal and structured nonzero
canonical-class failure. It allocates no managed pair and preserves both
repository trees. The `related-knowledge` portfolio in
`installation-context-full.yml` selects these files on Linux and Windows.
A separate standard-tier packet checks their dependent PR-binding, session
context and repository-configuration consumers, including the actual CLI.
Neither packet extends required unit-only CI or qualifies actual write/cleanup,
late-binding retrofit or installed rollout.
The diverged-checkout Git fixtures
hide only the unrelated CodeSpace CLI from discovery, leaving real Git,
finalization, status polling and checkout-invalidation assertions intact.
The claim-warning suite separately exercises CodeSpace CLI invocation.
The native consoleless-parent observation in `test_pr_rebase.py` also executes
both state-root Git probes over two cycles, observing windows and foreground
transitions without pytest's subprocess-suppression hook.
Post-publication refspec finalization cases use the existing private-copy
publication fixture. They still perform their own real squash merge, fetch,
reconciliation and unchanged branch/content assertions; publication itself is
executed by the shared seed rather than repeated as setup in each case.

The optional profile-assignment-state failure guard follows both real command
layers returned by worktree creation: exact record-bound execution admission,
then the installed setup launcher. It checks the underlying model arguments,
fallback profile environment and absence of assignment metadata without
mocking either launcher or treating a setup host as the Copilot executable.

The create-plan project-scoping guard uses a real `WorktreeRecord` derived from
the shared fixture, with the selected creation identity and owning project.
Only external side effects are stubbed: the real creation path assembles its
launch plan, including the deferred admission command. The guard still requires
that plan to name the selected repository rather than the stale ambient project.

Agent Logger's PowerShell access-denied classifier guard executes the extracted
installer functions under both installed PowerShell hosts. Each child uses fresh
contained home/config/temp roots, noninteractive startup and disabled telemetry
and update checks; its existing 20-second process deadline and all downgrade/
rethrow assertions remain unchanged. An immediate stderr marker distinguishes
entry into the harness from a pre-script startup timeout. The original hosted
timeout's cause remains tracked under #6747; a passing native run alone is not
flake acceptance.

The POSIX lean-provision launcher test uses fake uv and excludes runtime `src`
and `libs` trees from its temporary payload. It still exercises real lifecycle
admission, self-staging, activation, resolver deployment and both generated
launchers under the existing 90-second item budget. Package construction and
whole-source fingerprint coverage belong to their own contracts; this fixture
must not grow with unrelated runtime source files.
The healthy and namespace/watchdog cases share this source-free payload builder.
Healthy provision has a 20-second installer-owned deadline inside the unchanged
90-second pytest ceiling; failures retain both stdout and stderr diagnostics.

## Shared PR identity against a disposable KeePass database

The opt-in combined contract is
`plugins/agent-worktrees/tests/test_identity_vault_keepass_live.py`.
It requires a real `keepassxc-cli`, both plugins' source/dependencies available
to the selected test interpreter, and
`AGENT_WORKTREES_IDENTITY_REAL_KEEPASS=1`. Run that exact file with pytest
and an explicit 180-second item ceiling for native launcher integration;
normal required suites skip it without the explicit opt-in.

The fixture creates its own database, master password, owner key, cache,
configuration and foreground daemon with a private local endpoint (dynamic
loopback TCP or a Unix socket). It verifies the daemon PID before private IPC
and retires only that child. It never targets an installed daemon or the
operator's database.

The individually bounded cases prove existing-key reuse, mutation-free
status, persisted source selection, a fresh normal consumer while the private
daemon is locked, ordinary missing-entry refusal, explicit first-owner creation,
retry without database rewrites, and stopped-service refusal without spawning
a resident inside the contained adapter. Setup and source configuration must not
expose fixture key material. This is a source integration proof, not installed
release or whole-machine clean-room evidence. Keep source/runtime selection
explicit and record the Docker lane separately when it is unavailable.

The vault's matching `test_identity_payload_gate.py` actual-launcher contracts
are also opt-in (`AGENT_VAULT_IDENTITY_PAYLOAD_GATE=1`, and
`AGENT_VAULT_IDENTITY_REAL_KEEPASS=1` for real databases). Select that exact file
with a 120-second item ceiling. Its pure pin-validation contract remains in
the ordinary suite. This keeps repeated native-shell startup and real databases
out of the required fast portfolio rather than expanding its default budget.

## Fleet replay-retention boundaries

Native index installer snapshot tests separate dependency-content identity
invalidation from publication ordering and snapshot-local consumer closure.
Every case retains its real PowerShell boundary and existing 25-second child
deadline; engine and library changes are independently covered, not omitted
from the unchanged publication/older-pointer refusal case.

Select Index's two-cell shutdown contracts with `tools/run-plugin-tests.py
agent-index --test-file tests/test_installation_cells.py -k
"two_cell_local_services or two_cell_shutdown"`. The real isolated services
retain their observed instance tokens, require explicit shutdown acknowledgements
and zero exit codes, and report control failures after waiting for both children.
Four boundary-fault controls inject a false acknowledgement, a response failure,
a nonzero wait result and a timeout result after real graceful shutdown; they
verify that neither actual child remains running. Native deadlines, item limits
and required unit-only CI selection are unchanged.

The passive index-service promotion contract supplies an explicit synthetic
search engine, just as the adjacent drain cases do. Its real HTTP admission
must reject passive queries without invoking that engine, then admit exactly
the tested query after owned promotion; it never contacts an embedding service.

The required native fleet lane runs the replay-expiry/idempotency contract with
a four-event window and real, fully synchronous SQLite transactions. The same
parameterized test also crosses the production 1,024-event window under
`observation_retention_full`; unfiltered local and manual workflow runs retain
that full-size proof. Required PR/push lanes exclude only that parameter and
the existing `client_distribution_full` artifact matrix, keeping the
120-second containment budget unchanged. This avoids making one boundary
test issue over 1,000 disk flushes on every hosted Windows run; neither the
production retention limit nor its durability policy changes. Explicit manual
runs select both windows and the full artifact matrix with a 600-second fleet
suite budget inside a 15-minute native runner job. PR/push budgets remain
120 seconds for fleet, five minutes for the Linux job and seven for Windows.

The native fleet matrix runs disjoint planner, durable storage, artifact,
client-distribution/diagnostic, Gateway TLS and Gateway process partitions on
both operating systems, each with its own unchanged containment and job deadline.
The exact `-k` selectors are
declared together in `ci.yml` and checked by `tools/test_fleet_ci_scope.py`.
The required PR aggregate depends on both static GitHub-hosted
`fleet-native-linux` and `fleet-native-windows` partition matrices;
a failed or cancelled partition fails that gate.
Every otherwise selected test belongs
to exactly one partition; neither partition is advisory or fail-fast.
Manual runs use the same complete partition and retain both full markers.
Native artifact/diagnostic subprocesses and durable planner/ledger tests do not
consume each other's wall-clock budgets. Gateway TLS/credential tests and
separate-process acceptance are independently bounded too; none shares the
unrelated test-runner job's budget.
The full Worktrees runner gives `test_python_runtime_dev_live.py` and
`test_python_runtime_install.py` separate file groups. Exact-head native CI
showed the former shared group consuming 196 seconds through both dev cycles
before monitor drain began; that left 104 seconds for a drain test independently
measured at 129 seconds. Splitting those files preserves every collected test
and all item, 300-second group and whole-plugin deadlines. Filtered invocations
retain their existing single-group behavior.

The focused `test_python_runtime_install.py` selector
`-k prepared_bootstrap_loads_actual_installer_without_source` prepares the real
retained Worktrees lifecycle, removes its frozen source and runs the copied
installer's `--help` with an isolated interpreter. The complete closure must
load, while deleting either wheel-snapshot helper must fail at its import.
These controls require no package build, UV invocation or host runtime change.

## Native PR-owner installation acceptance

Released checkouts retain independent vendored library copies in each payload.
When the runner combines same-checkout consumers, it resolves duplicate library
identities through the repository's canonical `libs/` sources, with separate
constraints preserving the consumers' version requirements, platform markers
and selected extras. Inactive optional requirements do not add constraints;
marker truth remains with UV's selected target rather than the runner's Python.
Those canonical sources participate in cache freshness. Missing or ambiguous
canonical sources, direct library URLs and replacement dependency metadata
refuse preparation rather than choosing an arbitrary copy. Development graphs
already sharing one source keep their existing behavior. This is test-environment
composition only: installers and independent payload closures remain unchanged.
Source mappings with `marker`, `extra` or `group` selectors also refuse composed
overrides across the original and selected canonical graphs; unlike dependency
requirement markers, their conditional local/registry choice cannot become an
unconditional canonical URL.

The manual `installation-context-acceptance.yml` workflow retains its derived
diagnostic matrix by default. Dispatch it at the candidate ref with
`watch_owner=true` to run the PR owner's normal full-payload refresh/live upgrade
and two-shipped-cell isolation, normal PR-owner peer roundtrip, plus
reachable/unreachable lease-only refusal,
on separate fresh Linux and Windows hosted
accounts. Each job explicitly uses `--allow-host-state --allow-explicit-tiers`;
the test fixture refuses non-hosted runners, existing installation/config state,
or a home/profile differing from the OS account database (POSIX) or native
profile-folder API (Windows). It never redirects HOME or USERPROFILE in this
lane. The hosted job discards the whole account afterward, while each test
gracefully stops only its own original, natively captured owners.

The Windows normal-upgrade scenario also runs the opt-in bootstrap admission
visibility/cleanup probe for Windows PowerShell and PowerShell 7. It launches
the actual wrapper from a real `pythonw.exe` parent, exercises an unflagged
local console descendant across two invocations, and uses the shared live
Win32 window observer plus stricter foreground tracking. A separate forced
timeout proves all four native participants belong to the caller's Job and
exit when that Job is terminated, with zero active processes confirmed.
The probe is restricted to the disposable hosted-account lane, not the
operator's desktop or fast required CI. It creates no daemon or remote route
and does not test or authorize deployment.

These are manual acceptance jobs, not additions to required fast CI. Each
composite case runs separately under a 1,200-second group and 1,800-second
aggregate bound; actual service cutover and native-exit deadlines remain
120 and 30 seconds. Ordinary contained Windows invocations still use disposable
fixture profiles and are not evidence for the native-account lane. The lease-only jobs first perform normal full-payload installation, then
prove refusal with its already-selected metadata and archived terminal custody
preserved; they never control or replace the unprovable original. Local Windows
private-profile coverage for that first-touch path is explicitly selected with
`--allow-explicit-tiers -k normal_payload_lease_only_owner_preserves_selected_metadata`.
The `normal_payload_peer_roundtrip` case uses the normally installed PR payload
as both caller and target peer, with a test-owned Worktrees echo backend and
canonical adoption/resolver primitives. It proves inherited streams and exit
status, credential/override scrubbing, explicit same-cell PR health, unchanged
selection and no bytecode mutation of the immutable bootstrap snapshot.

The same opt-in also runs separate contained owner-boundary jobs on Linux and
Windows, without host-state admission: actual completed-slot controller death
at 12 cutover boundaries and a real installer activation amid admitted
register/unregister requests, a poll result, a slow acknowledged callback and
queued legacy callbacks. These use disposable fixture profiles and test-owned
fetch/gate/spawn adapters, not native-account or full-shipped-payload evidence.
The passive-bind crash regression remains an ordinary smoke case; the other
crash items and the composite concurrent upgrade are explicit T3 cases. Run the
full process matrix with `--allow-explicit-tiers` and the selectors
`actual_controller_death_recovers or bound_passive_endpoint_recovery` and
`actual_installer_upgrade_drains_handlers_poll_ack` in separate runner calls.
Production callback, cutover and original-exit deadlines remain unchanged.

The separate native macOS job runs
`native_macos_governed_watch_refuses_unprovable_identity` in a real completed
interpreter. Until shared native birth/exit evidence supports macOS, governed
activation and instance creation refuse; an absent-owner stop stays bounded,
and cleanup/original-exit recovery refuse without health control, signaling,
spawning or selected-state mutation. This proves the fail-closed boundary, not
working macOS governed cutover. The ordinary unsupported-evidence unit case
injects unavailable primitives and is not native macOS evidence.

## Derived native installation diagnostics

The Windows source-provenance/read-only lane separates command-catalog
contracts, command-lifecycle contracts and native first-touch cases. Every
previously selected case still runs; each step retains its two-minute deadline
and the enclosing job retains five minutes. The former combined selection could
exhaust a step's budget through cumulative successful native calls, without any
single subprocess exceeding its own deadline. Do not re-combine those groups or
drop first-touch assertions to make the aggregate appear faster.

`libs/payload-invocation/tests/test_derived_diagnostic_cli.py` executes the
actual vendored shell entry points selected by the installation-context
inventory. Each copy has independent legacy/active and absent/retained-pointer
items; each item invokes `status` and `probe-legacy` twice and compares the
complete fixture profile after every call and after PowerShell-host shutdown.
The existing initialized-host fixture excludes only host initialization from
the baseline, never product execution or profile contents.

Required change-scoped CI runs the Agent Worktrees copy's four cases with
`-m "not derived_diagnostic_full"`; the existing derived-Python API matrix and
mutation tripwires remain required. The explicit
`installation-context-acceptance.yml` manual workflow executes every native
copy on Windows PowerShell 5.1 and POSIX, partitioned by mode and pointer state
into eight independently bounded four-minute jobs. Run it against the exact
candidate ref before claiming all-copy native acceptance. A smoke pass or
byte-identical vendoring check alone does not satisfy that broader gate.

## Assignment reconnect contracts

The assignment TCP reconnect guard first holds the initial ready frame until
startup reconciliation completes, then waits for the independent ready-triggered
read before disconnecting. It holds the replacement SSE subscription at
an explicit server-side barrier while creating unannounced work, and releases
that barrier only after checking the disconnected queue, rather than assuming
an HTTP request and a fixed sleep fit inside the real reconnect backoff.
The blocked-spawn presence guard also waits for actual reader readiness;
heartbeat progress alone does not prove the independent reader connected.

## Native category view contracts

The worker-instance first-touch CLI contract has independent catalog, save,
activation, retry, published-catalog and degraded-catalog items. Each makes one
real cold subprocess call under
the existing 20-second subprocess and 30-second item bounds; prerequisite
states use the same CLI parser/handler in-process against the fixture's real
files. This preserves every cold-entry boundary without composing multiple
permitted 20-second calls into one 30-second item.

`plugins/agent-dispatch/tests/test_task_categories.py` gives each native view
contract its own function-scoped coordinator/database and pytest item:
`test_native_cli_category_view_contract[default-work|all-categories|maintenance-board|evidence]`.
Each item makes one real cold CLI invocation with the existing 20-second
subprocess bound under the unchanged 30-second item budget. Producer creation
still crosses real loopback HTTP; evidence inspection retains result, progress,
statistics and session/worktree attachment assertions.

Do not combine these into one serial multi-CLI item: four individually permitted
20-second calls allow 80 seconds before setup/teardown, which cannot fit a
30-second item. This granularity fix addresses test-contract budget composition,
not a diagnosis of an observed process hang. The original unknown-cause timeout
tracking remains open; an isolated or instrumented pass is not flake acceptance.

```powershell
python tools\run-plugin-tests.py agent-dispatch -k native_cli_category_view_contract
python tools\run-plugin-tests.py agent-dispatch --guards -k one_cold_cli_boundary
```

## Restricted supervisor Docker acceptance

`plugins/agent-dispatch/tests/test_restricted_supervisor_docker.py` is opt-in.
It uses a disposable, test-owned host Bridge/supervisor, a real central service
container and a separate restricted worker on an internal network. No installed
service, live account, shared Docker socket mount or cloud token is used.
The offline ACP witness creates its actual native identity, then starts,
reads, reports progress and either completes or abandons its own task through
authenticated HTTP, in independent fresh-container cases.
It must reject cross-task, fleet-route and signature-tampering attempts, and
observe protected task-file rotation by the trusted supervisor.
Acceptance also waits for the witness's final proof after its terminal
revocation check, not merely for the central task row to become completed.
An older matching-label task with unmet capabilities must be deferred without
an agent, allowing the subsequent eligible task to run in the same lane.

Build the central image from the candidate source with
`services/dispatch/Dockerfile`, using the environment's approved package-index
configuration. Prepare the `agent-dispatch`, `agent-bridge` and
`agent-containers` test runtimes through `tools/run-plugin-tests.py --prepare-only`.
Set `AGENT_DISPATCH_RESTRICTED_E2E=1`,
`AGENT_DISPATCH_E2E_CENTRAL_IMAGE` to that image, and
`AGENT_DISPATCH_E2E_BRIDGE_PYTHON` / `AGENT_DISPATCH_E2E_PROVIDER_PYTHON` to the
prepared Bridge/provider interpreters. Then run:

```powershell
python tools\run-plugin-tests.py agent-dispatch --test-file tests\test_restricted_supervisor_docker.py
```

For bounded execution, select `-k complete` and `-k abandon` in separate runner
invocations, each with the original 300-second item / 360-second aggregate
limits. The [host-driven clean-room lane](../../tools/clean-room/restricted-dispatch/README.md)
does this automatically and retains a structured report plus both cases'
proofs outside the checkout.

The fixture owns its temporary Bridge state, provider runtime copy, containers
and networks, and tears them down. Provider discovery uses an isolated legacy
manifest to exercise its supported compatibility path without changing real
plugin activation. The test is programmatic transport/authority acceptance,
not a model evaluation or a claim of automatic pool placement.
For timeout diagnosis, `AGENT_DISPATCH_E2E_EVIDENCE_DIR` may name a new absolute
directory under an ignored local test-output root. The fixture refuses reuse
and retains timestamped Bridge diagnostics and operation-label-only stage
timing, without writing provider stdin or task credentials into the stage log.
All diagnostics remain inside the unchanged test and subprocess deadlines.

## Consented Windows elevation (Agent Conduct Guidance)

`tools/run-plugin-tests.py agent-conduct-guidance --test-file tests/test_windows_elevation.py`
covers exact terminal IDs, incomplete/stale/success-shaped failure refusal,
actual stdout/stderr, argument quoting, native exit codes, script drift and
owned-Job deadlines. Broker failure controls replace `Start-Process`, so this
selection never requests UAC or registers a task.

On a quiescent, active same-user Windows desktop, set
`AGENT_CONDUCT_TEST_INTERACTIVE_ELEVATION=1` and select
`tests/test_windows_elevation_scheduler.py` through that same runner. Its two
bounded cycles use private directories, real limited interactive tasks and the
harmless probe. They observe visible console windows and foreground transitions,
require matching `probe` receipts and verify exact task cleanup. They never
request UAC and do not qualify administrator execution.
Window qualification first requires the baseline and watcher thread to match
the worker's recorded session, window station and desktop. An unbound observer
explicitly reports both window and focus observation unavailable; a nonempty
`EnumWindows` result alone is not qualification for the selected desktop.
The watcher takes its first snapshot before signaling readiness and propagates
startup or later observation failures to the test. Its three synthetic observer
controls run without desktop opt-in; empty or truncated observations cannot pass.
Foreground qualification additionally requires a non-null observable foreground window.
A headless caller can enumerate visible windows yet receive a null foreground
even when the operator confirms an unlocked desktop. Such a run emits an
explicit unavailable-observation warning: it does not prove zero focus changes.
Use an observer with access to the interactive foreground or obtain a literal
operator witness of the two harmless cycles before claiming that dimension.
The native fixture allows thirty seconds for queued consent admission, gives
its real child PowerShell ten seconds and bounds the complete command at
twenty-five seconds. A five-second fixture child bound expired in the
combined native run; the separate two-second owned-Job deadline
control and production defaults remain unchanged. Failure diagnostics retain
the log tail rather than hiding the last completed stage behind a reader timeout.
Discovery controls exclude access-denied/unmapped foreign entries while still
requiring positive SID ownership, and preserve unexpected errors. Identity
preflight tests use token elevation type (including linked limited tokens),
not the filtered group list, and reject unsupported alternate-account elevation
before staging or consent.
The worker contract selection also verifies an actual write/replacement denial
between hashing and execution, separate admission expiry while execution time
remains, and retained process-handle proof that long-lived descendants die on
leftover detection and on forced worker exit. These controls are non-elevating
and do not request a UAC dialog.

Actual administrator qualification remains an explicitly approved, on-demand
invocation of the skill's harmless `assets/probe.ps1` with `-ConsentConfirmed`,
a fresh private log and the selected interactive desktop. Require its actual
elevated-token output and matching successful terminal marker; do not count a
limited `probe` result, scheduler result or canceled dialog as that proof.
No ordinary test/CI path prompts a human, changes UAC policy, stores a password,
registers a highest-privilege task or reboots.

## Native Agent Machines lifecycle boundaries

`tools/run-plugin-tests.py agent-machines --test-file tests/test_registry_native.py`
checks DWORD/QWORD convergence against real `reg.exe` hexadecimal output.
It reads the existing Windows `InstallDate`/`InstallTime` values independently
with `winreg`, then exercises dry-run and apply through a query-only runner.
No registry value is created, changed or deleted. Missing Windows prerequisites
skip explicitly; a skip is not native convergence proof. Pure injected-runner
controls remain in `tests/test_resources.py`; required unit CI is unchanged.

`plugins/agent-machines/tests/test_payload_installer_lifecycle_powershell.py`
likewise gives each cleanup outcome, staging/watchdog outcome and output
encoding its own function-scoped sandbox and pytest item. The default remains
an 18-second subprocess bound and the runner's 30-second item budget; combining
those native scenarios into serial loops exceeds the composed budget. The two
Windows PowerShell 5 staging items alone use a 45-second subprocess bound and
a 60-second item budget: measured cold nested hosts/probes consumed roughly
five CPU seconds apiece before reaching the smoke seam. Their fixture watchdog
uses 20 seconds and a 30-second simulated sleeper so it can observe the started
child before proving exit 124. PowerShell 7 staging uses a 30-second subprocess
bound and 45-second item budget, with an eight-second fixture watchdog: its
three-second watchdog demonstrably killed a cold staged child before its smoke
record existed. Other native cases, production deadlines and every
readiness/output/cleanup assertion are unchanged. Run the
native lifecycle file without `--guards`, which excludes these integration
items. An individual subprocess timeout still fails and requires diagnosis;
parameterization does not excuse it.

This lifecycle fixture preserves the upstream in-process governance stub and
its phase diagnostics; it is not an end-to-end governance invocation. Actual
owner admission and native installed first-touch repair are exercised separately
by `test_installation_repair.py`.

The native plan/apply/retry, multi-apply restart-confirmation and independent
restart-batch items in that file have a 60-second native Windows item budget,
retaining 30 seconds elsewhere.
Their several real PowerShell calls exceeded the former 30-second item cap;
an isolated unchanged-bound run took 24 seconds. Production readiness/installer
deadlines and all restart, dependency and confirmation assertions are unchanged.
The plan/apply/retry case also exceeded 30 seconds after adding mandatory
executable admission and re-admission of initially-ready outcomes; its real
process calls and repeated-apply assertions remain intact.
Native CMD path/argument preservation and POSIX conductor-termination tests live
in `test_installation_repair_boundaries.py`; the latter proves descendant cleanup
before lock release for SIGINT and SIGTERM during action execution, spawn
ownership handoff and normal-exit cleanup, plus preservation of caller handlers
and ignored child dispositions. The same file covers executable
admission failure without execution and binding drift during an initially-ready
probe and required-dependent blocker propagation after optional prerequisite
binding refusal; source-content admission is shared by planning and actual invocation.
The admitted executable is passed as an absolute argv path. A native POSIX
relative-PATH case separates the conductor and payload working directories and
places a different executable at the payload-relative path; real plan/apply
must still invoke the admitted interpreter.
POSIX payload commands bind supported `sh`/`bash` shebang interpreters, bypassing
`env` lookup after the working-directory change and refusing unsupported forms.
Both command and script relative-PATH cases exercise real plan/apply. Native
Windows Job teardown confirms zero active members, including an exited
installer's redirected descendant, before releasing the repair lock.
POSIX cleanup likewise waits for transient group members to exit (ignoring
resource-free Linux zombies); an exited-parent regression verifies a redirected
descendant's exclusive file lock is released before repair unlocks. Interpreter
admission preserves the declared absolute path's basename semantics while
binding its resolved executable content, including `sh` symlinked to Bash.
Declared action content is bound independently of payload cache exclusions.
Post-install probes also require fresh owner admission before readiness is
accepted, including the final selected module. Binding drift or cancellation
retains the completed installer result but rejects stale readiness and blocks
dependents. The eight cancellation-boundary and three post-install drift cases
use a 60-second native Windows item budget after a real PowerShell probe exceeded
30 seconds; POSIX item limits and production deadlines remain unchanged.

The first-use items in
`plugins/agent-machines/tests/test_payload_provisioning_powershell.py` separate
stamp refusal from the real failed-provision-then-retry-then-warm sequences.
PS5's retry flows use at most 60 seconds per invocation within a shared
120-second workflow deadline and a 150-second item budget. Measured native
failure/retry/warm chains took 50-80 seconds; a 45-second invocation bound still
expired before the first installer entered in the namespaced cold-host chain.
The single stamp refusal instead uses a 45-second workflow and 60-second item
budget. PowerShell 7's retry/warm cases use a 30-second invocation within a
shared 60-second workflow and a 90-second item budget: a measured cold
legacy invocation exceeded 20 seconds after stamp but before provision.
Its single stamp-refusal case retains the 20-second invocation and
30-second item limits, with a 25-second workflow bound leaving cleanup time.
These are aggregate deadlines, not independent retries that each reset the
workflow budget. Both hosts still verify live progress, complete split
stdout/stderr capture, exact exit codes, actual retry, warm dispatch and cleanup.
Transient processes use the canonical caller-owned Windows Job: a deadline must
close the whole tree before joining readers or closing their streams.

## Central versus local-only authority

`tests/test_client_authority.py` in `agent-dispatch` covers the opt-in
`AGENT_DISPATCH_TASK_AUTHORITY` selector, separate credentials, no automatic
cross-authority fallback, local installer lifecycle, producer/worker routing,
restricted task pins, explicit browse/create authority and presence-only role
admission. The existing CLI discovery fixture has its own distinct name so it
cannot shadow the suite's authentication-command isolation fixture.
Authority-qualified claim providers retain fixed callback target prefixes and
disable read-time provisioning. The existing native consumer-prefix tests also
run under the managed Windows runner: their CMD fixture uses an ordinary path
spelling of the same interpreter file, while preserving every registered
argument, child environment and process boundary.
Native fallback retirement retains the selected CIM creation identity and a
process handle: creation-time validation and termination use that same handle,
never a later PID lookup. Missing, replaced or unqueryable identities refuse
with a warning. The native regression covers replacement of both roots and
descendants, handle disposal and a real test-owned child's stale-identity
refusal followed by matching-identity termination. Runtime existence probes use
literal paths so extended Windows interpreter paths reach these real adapters.

The opt-in native multi-container proof is documented in the
[central/local authority clean-room lane](../../tools/clean-room/central-local-authority/README.md).
It uses the actual central service, an independent peer database and native
CLI processes inside fresh containers, including a central network partition
without ownership migration. It is not required PR CI or a model evaluation.
The lane's host driver durably preassigns the network and all three container
names (including the UID probe), binds the fixture to that registry and verifies
absence after contained-worker death within the original 360-second budget.
`tests/test_central_authority_clean_room.py` covers report/owner refusals and a
real native containment timeout against a file-backed daemon protocol stub.
That fatal-worker regression is not a real Docker fault-injection proof.

The Index local-serving observation controls run with
`tools/run-tests agent-index --test-file tests/test_serving_observation.py --test-file tests/native/test_serving_observation_native.py --allow-explicit-tiers`.
The native case launches and settles an isolated host, then verifies its routed
PID through the actual owner probe. The unit controls keep missing, foreign,
changing and unready evidence `unknown`; they do not prove a service cutover
or inactive-host ownership.

The standalone runner accepts the legacy `agent-index-service` and
`agent-dispatch-service` component names as aliases for `services/index` and
`services/dispatch`, respectively. It normalizes aliases before environment
admission, dependency preparation, and smoke/full selection, so a released
promotion workflow can validate a development snapshot after the service move.
New invocations should use the canonical service paths. The native runner
contract executes both aliases in canonical contained fixture environments
from an isolated parent whose pytest dependencies reside outside its interpreter
scheme, exercising the layered dependency layout without installing packages.
Each alias has its own native fixture item and unchanged subprocess budgets.
That pure pytest fixture disables unrelated third-party plugin autoload without
changing the real contained runner or its ownership/environment assertions.
Preparation's disposable override files stay under the repository so retaining
their topology does not expand copied source paths back to a drive-root layout
and exceed Windows' relative-path limit.

`agent-chat-service` resolves to `services/chat` through that same canonical
preparation and environment-admission path. Its dependency-free conversation
core and optional client role have an **on-demand contained standalone
portfolio**, not required native Windows/Linux CI lanes. Current source CI
executes the admitted [unit-only packet](unit-only-promotion-packet.md); its green
required aggregate does not qualify this standalone portfolio or either native
client platform. The existing periodic integration portfolio does not currently
enroll `services/chat`.

The separate `tools/test_chat_container_template.py` packet consumes Chat's
portable container contribution through the canonical Fleet design/role-binding
readers and source CLI. Its synthetic support graph checks exact private
actualization, provenance, resources and refusal without installing a runtime
or changing Fleet implementation. Run it with an existing pytest interpreter;
it is not enrolled in the native Chat construction portfolio and does not
qualify an image, private allocation, Gateway connector or Komodo effect.

Portable SQLite, real CLI/provider/loopback HTTP contracts,
process-crash reader-lock recovery and source-independent core/client wheel
installation run within the existing contained standalone harness. A fresh
default-core environment proves the helper is absent; the separate offline
client-role environment installs its declared canonical helper and uses the
actual console after all fixture source trees are removed. Temporary listeners
and credentials are synthetic fixtures, not production authentication, model
wake, plugin activation or managed service deployment.
Auxiliary parser/offline dispatch checks run in-process, without replacing the
real provider/HTTP operations. Actual CLI round trips, installed-console death,
source-independent artifacts and worker-shadow cases retain their real process
boundaries. Capacity setup seeds existing valid records; the actual final
admission, overflow refusal and uncertain-request recovery still use the normal
client and its durable writer at the unchanged 128-record boundary.

The shared role fixture builds four independent wheels and installs three
separate fresh environments with bounded parallel builders. Its source copies
exclude test trees unrelated to wheel construction; package inputs, offline
dependency resolution and source-removal assertions remain real. The healthy
installed console/catalog exchange uses a fixed-route stdio provider forwarding
to the fixture HTTP service. Installed credential/isolated-HTTP, caller death,
worker shadow, uncertain replies, deadlines and raw capture bounds retain their
own actual process cases. Exact CLI argument forwarding is checked cheaply
against the client API rather than repeating those same full-stack operations
for every parser variant. Preserve the real installed join before the
console-death fault; cold startup is not part of its five-second read barrier.

Finite artifact/CLI fixture commands use the published caller-owned process
API with their unchanged 20/30-second bounds and separate raw capture limits.
The artifact fixture passes the supported CWD/environment inputs directly,
removes `PYTHONPATH` and preserves stdin plus separate stdout/stderr without
another Python child adapter. It does not change the test process's global
CWD/environment or implement another cleanup authority. The canonical helper
owns the entire bounded tree; the explicit console-death
test still performs its fault and pinned observations before external cleanup.
The shared first-party library wheels and independent base Chat sdist are built
once in parallel. Metadata-only version variants each receive a fresh wheel
and core/client/service environment set; returning to a previously qualified
version reuses only that exact version's artifacts. The promoted-version
control checks the requested version explicitly. Independent library sdists
are built only when the full construction control requests them. No collected
case or real installed boundary is removed by this fixture reuse.

Chat qualification requires **both lanes on the same immutable candidate**:

```text
tools/run-python tools/run-standalone-tests.py services/chat --prepare --chat-suite acceptance --timeout 180
tools/run-python tools/run-standalone-tests.py services/chat --chat-suite full --timeout 600
```

Chat defaults to the acceptance lane and its 180-second allowance; `full`
defaults to 600 seconds. Other consumers keep their existing 600-second
defaults. The expanded artifact/version portfolio exceeded the previous
120-second acceptance allowance; the measured increase retains the entire
acceptance inventory rather than moving cases out of the lane. Per-operation
deadlines, capture bounds and the full allowance are unchanged.
Neither lane substitutes for the other. The acceptance packet runs
the real source-removed installed client, native caller/provider/descendant
death, protocol, authentication, durable data/progress, deadlines and raw
capture contracts, plus explicit local rendezvous refusal, TCP rebinding and
the native POSIX Unix-socket client. The complete lane additionally runs all host and
source-removed service lifecycle cases, with no test removed or marked skipped
by this partition. Existing platform-specific skips still require positive
qualification on their owning platform.

`services/chat/tests/qualification.py` lists every test family and its lane.
Every collected parameter node must map to exactly one family with its retained
parameter count; new, missing or duplicate families/nodes and lost parameter
cases fail qualification instead of silently disappearing.
Each lane reports the same complete membership digest, collected/selected
counts and a parameter-level JSON map, atomically persisted when collection
finishes rather than waiting for the terminal summary. Supply
`--chat-membership-report <new-file>` to retain that map, including the actual
runner and test-process exit codes, after sandbox cleanup. A killed test
process retains its collected map. A failure before completed collection
exports explicit unavailable membership rather than fabricated empty nodes;
reporting never replaces an original nonzero containment result. Missing
membership after a zero exit refuses qualification. Its parent directory must already
exist and an existing report is never overwritten. The
acceptance collection explicitly deselects full-only families, while `full`
executes their union. Direct pytest/partial diagnostics without the runner's
explicit qualification environment remain unqualified and unpartitioned.
Filters and collection/setup-only modes are rejected for either lane.
The runner validates membership even without external report retention:
an early zero exit such as pytest help/version is not qualification.
Fixture-listing modes are also refused. At session completion, actual
passed-call reports and the explicitly allowed Windows skips for POSIX
private-file permissions and the native Unix-socket host must
exactly cover the selected nodes, without duplicates, unexpected skips,
xfails or failing phases. The map records pending/complete/incomplete
execution separately from collection. A zero exit with collection alone
refuses qualification, even if a map exists.

The native caller-death case reuses the process utility's test-only birth-pinned
Windows handle/Linux pidfd observer. It observes the actual installed provider,
its sleeping descendant and the console ancestry alive, then requires them all
to exit before outer observer cleanup and before the existing held-read
watchdog. The test dependency does not enter the core/client runtime wheels.

Typed collaboration adds pure normalization and captured-view-control contracts
to `tools/promotion_unit_tests/test_chat_collaboration.py`. These units create no store, provider, process or
listener. Database atomicity, non-consuming pending/thread pages, unchanged
reader progress, strict receipts, lost-response recovery and actual source-removed
installed commands stay in the existing Chat acceptance/full portfolio.
Its family and parameter inventory expands additively. Every original family
remains; the current whole-lane allowances are the 180/600-second bounds above.
The empty-inbox and sparse-thread regressions compare actual SQLite instruction
counts with100 versus5000 unrelated questions/messages, including the viewer's
own ambient traffic and correspondence in another channel. They allow at most1000 extra instructions
while retaining correct pending/page results and unchanged semantic progress.
Pending-backlog cases additionally require the same bound with100 versus5000
unanswered questions and mixed answer/question attention. Settled-history cases
retain the bound for answered, resolved and superseded conversations, proving
candidate examination is limited before retirement filtering. The client follows
empty scan-progress pages within the captured boundary without skipping pending
entries or consuming semantic progress, and rejects stalled/out-of-bound
continuations and mismatched returned counts.

The sharing-race control injects its transient error only after the first
successful real readiness-file read. A stale negative existence probe cannot
bypass injection. Both normal and fault cases retain actual child birth/prefix
checks, crash-before-outer-Job-cleanup proof and the original five-second bound.

The [per-test assessment](../../efforts/active/agent-chat-graduation/test-portfolio.csv)
and [measured comparison](../../efforts/active/agent-chat-graduation/README.md#journal)
separate the full222-case snapshot from explicit42/221-case candidates measured
under120s. Later230/236-case measurements and a65-pass/one-skip changed-path
packet are recorded separately in that journal; none is a current full120s
acceptance claim. Those historical results do not retroactively pass either
new lane. The split does not change required CI, per-operation bounds or
containment. Use pytest's built-in JUnit call-duration reporting plus
`--durations=0 --durations-min=0` to retain every case and fixture cost; quote
Windows output paths inside `PYTEST_ADDOPTS` so its argument parser preserves
backslashes. Shared artifact setup must not be charged solely to its first user.
Record the exercised platform and artifact separately. The retained client
candidate consumes the published caller-death API with separate raw capture
budgets. Source release alone does not update a resolved installation.
Qualify fresh installed consumers on both Windows and native Linux;
portable-core or unsupported-mode
control results are not positive native Linux client qualification.

The index-service smoke lane includes offline container-context and explicit
fleet-image profile contracts; neither needs Docker, a model or enrollment.
The real-wheel release test builds the sixth first-party `fleet-manager` wheel
and verifies the actual declared fleet extras, without publishing or installing
those fixture versions. Native schema-1 release behavior remains covered.

Dependency preparation uses the canonical seven-day configured-resolver policy.
Do not replace a failed admission with plain pip or an alternate index. After
changing declarations, run `tools/run-python tools/check-dependency-age.py`; its explicit
`--ecosystem` lanes are diagnostics, not a replacement for the all-ecosystem CI
gate.

The dependency-age audit retains every source-contract read and reuses an AST
only when its decoded source text is identical within that audit. Changed
evidence is reparsed; containment, read, encoding and syntax failures are not
cached away. Each invocation owns fresh tree storage, with no persistent cache
or change to declaration inventory, metadata requests or age policy.
`tools/test_dependency_age.py` covers parse reuse, mid-audit evidence changes
and failures, and revocation observed by a later audit.

The automatically selected `tools/test_installer_dependency_policy.py` suite
also exercises the deny-local CLI mode without product discovery. Its native
bootstrap fixture runs the real materializer,
removes the original library tree and deliberately corrupts embedded product
identity, then bootstraps a pinned registry wheel into a fresh venv through
real UV. Stricter cutoff, unseasoned artifacts and wrong hashes still refuse.
The ordinary attributed-source path remains covered separately.

Focused policy tests are:

```bash
tools/run-python --with pytest -m pytest -q tools/test_dependency_age.py tools/test_installer_dependency_policy.py tools/test_dependency_uv_executable.py tools/test_seasoned_npm_install.py
```

The editable-retention regression runs the real setuptools backend; the test
environment must include `setuptools>=83.0.0` and `wheel`, installed through
`tools/seasoned_uv.py` like CI's guard tooling.
The native UV lane uses a controlled index to exercise a transitive dependency
and an isolated build backend, including newer/missing upload timestamps,
transitive URL refusal and UV's conservative exclusive boundary. The native npm
lane runs configured-registry queries and `npm ci` against a controlled registry;
newer or unknown releases must refuse before artifact download. These helpers
perform no production service mutations.

The standalone runner's retained-resource regressions build real Fleet and
Index wheels with their declared setuptools backend; use a prepared test
environment, not an older host setuptools installation. Installer fixtures
must run from their own attributable payload or isolated working directory so
UV does not discover unrelated checkout metadata. Retained-path assertions
validate source identity, private ownership and content at the physical UV
boundary before normalizing paths for ordering or retry comparisons.
Vault's offline UV fixture builds its native PE directly with the Windows
.NET Framework compiler, preferring Framework64 and falling back to Framework.
Its existing preflight contract forces fresh compilation and executes the real
provider, then proves byte-identical reuse without another compiler invocation.
Headless execution and the 20-second native child deadline remain unchanged.
This fixture does not alter snapshot copying or the separate NoService contract.

Vault's NoService snapshot fixture invokes the actual installer and isolated
runtime root through a PowerShell wrapper with throwing scheduled-task mutation
controls. The existing stamp case proves all five controls refuse mutation,
preserves arguments containing spaces and verifies exact nonzero exit forwarding.
Real snapshot provisioning and compatibility launch retain their original
assertions and deadlines; installer/runtime code and host services are unchanged.

Vault's two snapshot-provisioning integration cases explicitly allow 60 seconds
per item: fixture setup performs one complete four-package installation,
health gate and publication transaction. The remaining items keep the default
30-second limit; suite, child-process and CI budgets are unchanged.
A focused, change-scoped Windows CI job executes both native cases under the
same two-minute suite limit and participates in the required PR aggregate;
the existing POSIX plugin suite remains required independently.
The off-PATH Windows bootstrap fixture creates a real stdlib virtualenv in a
spaced directory and probes its exact executable and prefix with a restricted
PATH before invoking the hook. Copying a base `python.exe` and writing
`pyvenv.cfg` is not a runnable cold interpreter fixture: its DLL dependencies
may be absent, independently of argument forwarding or installation policy.
The full native Fleet check allows 300 seconds on Windows under its unchanged
seven-minute CI job limit; Linux retains 120 seconds. This is a full-suite
budget, not a reduced test selection or a relaxed dependency-admission gate.
Multiline PowerShell steps propagate each native admission or prerequisite-test
failure explicitly before starting later commands.
`tools/test_installer_finalizers.py` exercises production cleanup and exclusive
lock reacquisition in the same still-live Windows PowerShell host.

The pre-commit hook runs staged guards in batches of 32 paths to stay within
Windows child-command limits during large integrations. Every path is checked,
later batches still run after a failure, and any failed batch blocks the commit.
`tools/run-python --with pytest -m pytest -q tools/test_pre_commit_batches.py tools/test_hook_interpreter.py tools/test_check_large_files.py`
exercises the real hook, spaced/flag-like paths, batch failures and existing guards.

The review-request workflow's fast contract uses
`node --test tools/test_copilot_review_gate.cjs`. To exercise its exact script
against the bundled `actions/github-script` runtime as well, download
`dist/index.js` from the commit pinned in `workflow-lockdown-guard.yml` into a
task-specific scratch folder and pass its absolute path as
`COPILOT_REVIEW_ACTION_BUNDLE` to that same command. The opt-in test uses
synthetic read/write tokens and an in-memory HTTP adapter; it makes no live API
requests or review writes. This catches bundled dependency/import differences
that an injected unit-test client cannot reproduce.

The agent-bridge contract registry is not a CI gate. Run its tools manually when
working on Bridge protocol evidence: `tools/prepare_bridge_contract_evidence.py`
runs against an explicitly selected repository URL. If an exact HTTP-47 through HTTP-52 capture checkpoint
is absent, this bounded preparation retains it without moving a branch or changing capture
evidence. Full ordinary history does not include every squash-orphaned commit.
Missing or malformed checkpoints fail rather than waiving closure validation.
The targeted tests cover existing and missing objects, exact remote/revision
selection, failed preparation and a real unreferenced Git commit.

The optional agent-bridge contract checker (`tools/check-agent-bridge-contracts.py`)
requires Git 2.45+ for enforced `GIT_NO_LAZY_FETCH` support; older versions
fail before object reads, including in partial clones. This contributor
validation requirement is stricter than the general installation minimum.
It
uses only local Git evidence. It does not fetch history or access credential
helpers: unavailable historical commits remain opportunistic, while available
commit and content-addressed blob cross-checks remain enforced. Local Git
probes have a 10-second bound and a probe timeout fails the guard. Repeated
object reads are memoized within one validation invocation, with bounded
caches, so fixture fan-out does not multiply identical Git subprocesses. Fetch any
additional history explicitly, using the repository's scoped identity, before
running validation rather than asking the guard to recover it during a push.
The headless-launch guard shares a single file read and AST parse among its
Python rules within each invocation; its rule coverage, syntax-error refusal,
and declarative checks are unchanged. Daemon-only AST analysis runs only in
the adopting plugins' source trees where that rule applies; all other Python
rules still scan every production root. Adoption and file eligibility are
recomputed on every invocation. Each AST visitor resolves its bound dispatch
method once per node type and file, retaining the same traversal and scope
handling without repeated dynamic method lookup.
The promotion unit adapter `tools/promotion_unit_tests/test_headless_guard_units.py`
exports the original guard test functions, parameterization and `repo` fixture
from `tools/test_check_headless_launch.py`, rather than copying assertions.
The fixture roots the public headless allowlist in its temporary repository.
Its isolation regression supplies a contrary checkout allowance in memory and
requires the original spawn assertion to pass without reading that allowance.
Every admitted case must reach the actual guard during its call phase; fixture
isolation does not alter production allowances or qualify native launches.
The sibling tracking-write and asyncio-timeout adapters likewise export their
original analysis tests and the latter's original `guard` fixture. They admit
91 tracking-write cases and twelve asyncio cases with real guard call coverage.
The tracking-write checkout subprocess smoke and nine asyncio CLI subprocess
cases remain unchanged in their original suites, outside the actor-free packet;
unit admission neither replaces nor claims execution of those native cases.
The install-contract guard adapter exports all nine original test functions
from `tools/test_install_contract_guard.py`, retaining their 42 parameterized
cases and assertions. These exercise the real lexical scanner, persistent-
environment diagnostics and scan-path filter with synthetic text and paths;
they do not execute PowerShell, access the registry or run runtime-retention
checks. The broader install-contract integration suite remains separate.
Six configuration-guard adapters likewise export the original tests and
workflow-directory fixtures: feed neutrality (20 cases), runtime resolution
(19), action pins (12), compiler version (10), package-tree exclusion (7) and
version consistency (21). The feed fixture that writes a synthetic `.git`
path, its whole-checkout scan and the package guard's real CLI smoke remain
unchanged outside the packet. Version tests read the already hash-bound Chat
initializer as data; they do not import or start Chat. Original assertions,
parameter IDs and the production guards are unchanged.
The Picker inbox-discipline adapter exports all 32 original cases and their
original temporary-repository fixture. The real guard analyzes synthetic
Python source, including aliases, scopes, branches, suppression comments and
syntax errors; CLI argument handling runs in-process. No Picker, UI thread or
native CLI starts. Actual effect-audited development execution reads only
the adapter, original test module and production guard, with real guard
call-phase coverage for every case. Full packet qualification remains a
separate normal source-CI requirement.
The effort/vision structure and marketplace-isolation adapters export seven
and seventeen original temporary-document cases respectively. The original
rewritten-history Git test and actual-checkout capability inventory remain
unchanged outside the packet. Selected cases retain actual document parsing,
lexical/AST scanning and in-process argument handling; no fixture text is
executed. Each adapter, original test module and production guard is hash-bound.
The vendored-library synchronization adapter exports eighteen original
temporary-tree cases and the original `fake_repo` fixture. It retains real
TOML/source-byte comparisons, pointer/reference inventory and in-process list/
CLI diagnostics. The original native symlink case remains outside this packet.
The existing editable-reference, artifact-inventory and standalone-consumer
helpers stay hash-bound; no library is installed, rewritten or synchronized.
The large-file protocol and source-AST subprocess-control adapters export
23 and seven original cases respectively. These originals already mock the
Git/process boundary; the adapters retain their exact test objects, parameter
IDs and assertions. They exercise real batch/reference/diff parsing and launch,
timeout and error handling in-process. All 44 original Git integration cases
and six real scanner subprocess cases remain unchanged outside the packet.
No native witness is replaced by a mock or used to infer native qualification.
The local-Git evidence and module-size probe adapters export ten and one
original mocked controls respectively. They preserve delimiter refusal,
local-only availability, cache reuse, bounded/headless probes, unsupported-Git
refusal and controlled timeout diagnostics. The original 83 native/schema/
policy residuals remain outside the packet. No registry validation gate is
restored, and no Git command, registry capture or baseline refresh executes.
The independent-program typing adapter exports ten original in-process cases
and their exact autouse scratch-isolation fixture. It retains physical source/
directory identity and byte-change refusals, manifest round trips and invalid/
cross-program import rejection. Four actual MyPy cases and the real toolkit
declaration check stay outside the packet. No checker subprocess, environment
preparation or lease operation is substituted into a claimed native result.
The identifier Git-blob protocol adapter exports twelve original mocked cases
through four exact test functions. It retains batch deduplication, object-count
and byte bounds, malformed/truncated response rejection and Git-error
propagation. All 54 remaining original cases stay outside this packet,
including real Git/process fixtures and controls coupled to those fixtures.
The original tests and scanner are unchanged; no Git command, live identifier
sweep or real denylist read executes in the selected cases.
The dependency release-age adapter exports 184 original in-process cases through
50 exact test functions. It retains inclusive timestamp bounds, newest-
file/yank refusal, Python floor and satisfiability rules, controlled npm
metadata and UV cutoff/override rejection. Synthetic manifest trees additionally
exercise scoped OTLP prerelease seasoning, declaration inventory, local-source
attribution and canonical closure, sanitized metadata errors, cache reuse,
unfiltered host markers and requirements include refusal. Source-attribution
controls additionally parse fixture preparation scripts without executing them,
retain explicit canonical application/core mappings and both-platform evidence,
and refuse missing, changed, unreadable, malformed or revoked source contracts.
They retain every evidence read while checking invocation-local AST reuse.
Seven original transport controls additionally retain CA/registry/TLS argument
handling, insecure-environment refusal, bounded malformed/error responses and
authoritative-public-URL selection. These originals already mock the npm command,
subprocess result and default fetch; no executable or network request runs.
One original fixture selector case also exercises the real dependency-age
wrapper and snapshot installer's npm selector, retaining attributable CLI
selection and missing-CLI refusal. Only executable lookup is already mocked;
the temporary Node/shim/CLI files are never executed. The selector module is
hash-bound and a positive production coverage target; its installer entrypoint
does not run.
The canonical-preparation branch matrix retains all 32 original fixture-text
cases, including dead/uninvoked/repointed calls, local shadowing, terminating
branches and changed evidence. Fifteen additional fixture-only cases retain
canonical local-file URL attribution, seasoning for UV resolution-input
declarations and malformed/unsupported table refusal. Fixture preparation text
is parsed, never executed. The mixed table-shape case that can invoke the real
UV parser remains among the 19 original cases outside this packet.
Two original CLI outcomes retain real in-process argument parsing, output and
exit status with only the audit result mocked. The CLI module is hash-bound
and a positive production coverage target. One fixture-only weakened-policy
case retains real audit refusal; its original name includes `native`, but it
launches no executable. Remaining originals retain four native symlink cases,
two canonical-wheel cases, eleven actual-checkout/reference/materialization/
syntax cases, one npm toolchain case and the mixed UV-parser case.
Inventory operates only on fixture-owned
trees, never the actual checkout; shared build and installer-policy modules are
imported, not invoked to build, query a registry or prepare an installation.
The original unselected npm-toolchain skip marker still observes
tool presence at import; no npm, UV, network or installer process executes.

## Unit-manifest storage compatibility

Dev no longer checks in a source inventory; its unit evidence is commit-bound
(see [pipelines](../pipelines.md)). Explicit `--manifest` runs still accept
the prefix-group profile `copilot-extensions.promotion-units/v3` described here.
The admission reader accepts flat, ordered v1 `nodes`, v2 file
groups, and `copilot-extensions.promotion-units/v3` prefix groups.
V2 replaces only `nodes` with
`node_groups`: an ordered list of `[test_file, [case_suffix, ...]]` pairs.
Each full identity is `test_file + "::" + case_suffix`. Repeated nonadjacent
file groups are allowed and their order is significant; grouping by a
dictionary must not reorder interleaved selections.
V3 keeps the root fields but represents each file's cases as ordered
`[prefix, [suffix, ...]]` runs. Every identity is
`test_file + "::" + prefix + suffix`; prefixes and suffix lists are nonempty,
while an individual suffix may be empty. Repeated noncontiguous runs remain
separate. `compact_manifest` is a data-only v3 encoder for development-unit
manifests, not candidate/native profiles or an automatic writer switch.
All other required fields remain `max_seconds`, `sources` and `coverage_targets`.
Unknown fields, incomplete/empty groups, invalid UTF-8, duplicate full identities
and every original path/source/target/budget violation refuse admission.
Expanded identifier bytes are bounded by the existing 128 MiB
`MAX_PACKET_FILE_BYTES` limit before each full identifier is constructed.
The repository's separate 1 MiB source-file cap is unchanged.

The committed source JSON uses whitespace-minified UTF-8 with one final newline.
Formatting preserves object/array order, every stored value and the normalized
logical manifest; it does not change the representation, admission policy,
source-file cap, parser bound, packet deadline or proof contract.

Admission normalizes v2/v3 storage to the existing logical v1 manifest.
For identical logical data, complete node order, source/target sets, limits
and canonical manifest digest are identical. Raw source/packet file hashes
still bind actual bytes: storage conversion cannot relabel a prior artifact
or bypass source, recipe, execution or reuse validation. Candidate composition,
proof profiles and the explicit Windows-native schema remain unchanged.

Source storage and evidence storage have distinct lifecycles: emitted unit
packets remain flat v1, and this source-format migration changes no workflow.
The promotion source-unit command uses the frozen candidate's runner, with the
selected Dev workspace supplied for composition, rather than the controller
checkout's decoder. Source and packet readers normalize through shared admission.
The shared admission module also ships in Worktree Manager's declared
`runtime-source-tools` footprint; a source merge or patch release intent is not
proof that an installed consumer has selected the capable reader.
Its source preparer copies the inventory opaquely; this operation does not
decode the source node list. Packaged evidence readers still consume flat v1.
The historical pre-v2 source runner accepts v1 and refuses v2 before source
verification, output-directory creation or test execution. Rolling that runner
back requires the matching v1 source inventory too; decoder-only rollback with
v2 storage is explicitly incompatible. A representation-only migration retains
the matching v1 source revision with identical admission data; rollback must
not silently discard newer admissions to regain compatibility.
The frozen pre-v3 reader accepts v1/v2 and refuses v3. Fresh-process receipt-file
checks compare both readers across all three forms, preserving complete ordered
logical data and truthful unsupported-version refusal. Reader-only rollback
with unsupported stored data remains incompatible; no admitted witness may be
dropped to manufacture a matching older representation.
Future format changes must prove capable readers at each actual selected
consumer, reconcile raw node-list assertions, and retain an equivalent supported
rollback or explicit pre-effect incompatibility. They must not infer support
from a package version, drop tests to produce a fallback, weaken limits or
activate an independently owned control path.

Fifteen focused existing controls cover strict admission, bounded
expansion, ordered normalization, actual source/packet loading and candidate
composition. Both existing real compatibility-CLI cases exercise v1/v2/v3
without running Git or release actors. New assertions run under existing
admitted identities; old parameter tables, assertions and selection remain.
The reader-only stage honestly rebinds changed existing code/test hashes while
keeping the active source profile v2. The subsequent data-only conversion
freezes that post-reader baseline at
`7006b6fdc0e6de4f0dcf87eb76aa5d1658cc4a46`: all 10,375 ordered nodes,
1,499 source bindings, 546 targets, 92 helper decisions and the 300-second
deadline remain identical. Stored bytes fall from 1,048,547 to 697,907.
Independent expansion and recursive type/order comparison, plus fresh-process
receipt-file reads, verify equivalence before replacing the source file.
The final baseline includes thirteen peer-owned binding refreshes after the
reader merge; migration preserves those exact hashes too.
The matching v2 inventory at that immutable revision is a supported rollback
pair with the reader; later admissions must not be discarded to reuse it.
PR CI selects the head's reader; qualification/publication select helpers and
data from the same immutable Dev SHA. Main
`73554ecb6359f06ef8248fdf090c92686be719fe` retains the previously traced
consumer selectors. No operational writer or installed reader is switched.
These source results do not prove
deployed reader adoption, installed/native qualification or full-census coverage.

The logical-machine environment adapter now exports all fifteen original cases
from three complete functions. Its remaining six invalid/conflicting identity
rows and one native/guest-distinction case were held only by the former v2
storage frontier. Complete original/adapter metadata comparison preserves
objects, code/global origins, fixtures, parameter values/types, marks and IDs
before execution. All seven new cases pass unchanged effect guarding with
actual decomposition call coverage, zero prohibited effects and 25 bound reads.
Only their seven identities and the existing adapter hash are added/refreshed;
the original tests, pure string/regex/dataclass owner, existing eight identities,
other source bindings, targets, helper decisions and limits are unchanged.
These cases do not probe an OS, change environment variables or execute a native
or guest process. They do not qualify broader native/environment integration.

The version-bump guard packet exports eleven original cases through eight exact
test objects and the original `guard_module` fixture. Mocked Git protocol and
diff-error controls retain their original CLI result/output checks without
starting Git. Fixture-only dependency traversal covers transitive consumers,
cycles, aliases, malformed inputs and simulated symlink refusal; packaged-root
charging reads only temporary declarations. No fixture script or installer runs.
All eight Python reads are hash-bound and every case requires actual call-phase
coverage in the shared version-bump diff engine, which remains used by
changefile/release consumers. The 28 other original cases remain outside this
slice, including actual Git/process contracts. Their source and assertions are
unchanged; unit admission does not replace release, native or full-census proof.

The original changefile packet exports seven exact test objects and their
original autouse isolation fixture. Serial read/write behavior, unreadable
input diagnostics, paired-intent validation and real in-process CLI output
retain their original assertions. Temporary writes stay fixture-owned; no
Git child or installed actor runs. All observed Python reads are source-bound,
and every case requires positive production call-phase coverage. The eighth
original case requires actual reader threads and remains unchanged outside
the unit packet. Existing local Git evidence controls remain mapped once
through `test_local_git_evidence_control_units.py`, not a duplicate adapter.

The original version-stamping packet exports 37 cases through 23 exact
accumulator test objects and the original isolation fixture. It retains
arithmetic/ordering, intent grouping/consumption, JSON/TOML/catalog and source
fallback writes, standalone consumers and actual in-process CLI assertions.
All writes/removals stay fixture-owned; no Git child, release publisher or
fixture script runs. Source closure and positive production call coverage are
required per case. Eight real-Git originals and the canonical checkout TOML
read remain unchanged outside the packet; their witnesses are not replaced.

Two original release-message cases are exported as exact test objects without
the suite's Git fixture. They exercise the real formatter's populated and
empty summaries, with positive production call coverage and source-bound
imports. The 46 remaining original cases retain their Git/process contracts
outside this packet; formatter coverage does not qualify promotion.

Six original preview cases use four exact test objects and their original
isolation fixture. They retain missing-plugin/CLI diagnostics, retired-pointer
refusal and absent/stale/conflicting Invocation-output assertions, including
source-tree immutability. Canonical producer and template inputs are bound;
generated script text is not executed. Eleven originals that still reach the
real Git-head child remain unchanged outside the packet.

Thirteen original materializer cases use twelve exact test objects without
changing their fixtures, parameter suffixes or assertions. They retain
file-pointer expansion/refusal, root containment, fixture-only snapshot
replacement and real in-process CLI output.
The original multi-plugin, reader-thread, native Git and symlink witnesses are
not replaced or mocked for admission. Windows token-selection cases also stay
outside: their first `ctypes` import performs a native load before their mocks.
All 152 other original cases remain unchanged outside this slice. Each selected
case has positive production
call-phase coverage and effect-audited execution with source-bound Python
reads; fixture Python text is copied, never executed.

Thirty additional original UV-reference cases use 27 exact test objects.
They retain escaping-entry discovery, complete file copies, surgical TOML
rewrites, aliases, standalone consumers, nested closure/cycles and
missing/malformed/traversing/stale-input refusals. The two discovery cases
require actual call-phase coverage in the shared reference reader; the other
28 require it in the materializer. All writes stay fixture-owned and copied
Python text is never executed. Together with the pointer slice, 43 of the
165 original cases are mapped once; 122 remain unchanged outside these
slices, including actual worker, Git, native-import and symlink witnesses.

`tools/run-plugin-tests.py` builds/reuses a cached dev venv per plugin in
external scratch (uses `uv`, so vendored
`[tool.uv.sources]` path deps resolve) and runs `pytest`:

```bash
tools/run-tests agent-bridge           # one plugin, full suite
tools/run-tests --changed              # plugins changed vs origin/main
tools/run-tests --all                  # every plugin with a suite
tools/run-tests agent-bridge --guards  # just the fast @pytest.mark.guard checks
tools/run-tests agent-bridge -k picker # pass-through pytest -k filter
```

Both shared runners resolve `AGENT_SCRATCH_ROOT` as an absolute directory,
or use a per-user `ce-<user-key>` directory under the
canonical OS temporary directory when it is unset. OS-provided temporary-parent
aliases are resolved first (including macOS `/var`); explicit linked roots
remain invalid. Relative, file, linked/reparse,
or checkout-internal scratch roots fail explicitly, without falling back or
touching existing checkout-local environments.
On POSIX, the default per-user directory must also be owned by the current
user and grant no group/other access; unsafe existing directories are refused,
never permission-repaired or removed.

A retained `ce-tests-<canonical-checkout-key>/venvs/<platform>/<target>` cache
keeps different checkouts and targets independent; canonical spellings of the
same checkout reuse it. Its `scratch-owner.json` records source ownership and
creation time, not cleanup permission. Disposable runs and dependency overrides
use exclusively allocated short `c-<random>` directories directly under scratch,
with ownership and timestamps in their breadcrumbs and the existing process-aware
cleanup. The shallow paths preserve Unix socket address budgets; choose a short
explicit scratch root when the OS temporary parent itself is too long.
Nested test tools receive a sandbox-local `AGENT_SCRATCH_ROOT`, never the host's
retained scratch root. Pytest's cache and interpreter bytecode caches also
stay in the disposable sandbox. Environment leases, source fingerprints and unreaped-tree
retention remain unchanged. `--list` does not allocate or validate scratch.
Old checkout-root `.test-venvs` and `.test-runs` directories are not migrated;
the runner no longer writes them. Reclaiming them is guided, never a sweep:

1. `tools/run-python tools/reclaim_legacy_test_dirs.py [--checkout <worktree>]` inventories
   registered worktrees of this clone without changing anything. Each tree is
   `ready` (recognized virtual-environment layout), `needs-decision` (other
   files such as captured evidence, even inside a virtual environment, with a
   sample listed) or `refused` with its reason.
2. Review the set, then record it:
   `--select <dir> [--discard <dir>] --plan-out plan.json`. A `needs-decision`
   tree needs a matching `--discard`, the owner's decision to drop its
   unclassified files. The plan binds each tree's identity and
   metadata fingerprint.
3. Stop test/capture writers for the selected set, then run
   `--apply-plan plan.json --confirm-writers-stopped`. It re-verifies each target, renames it aside,
   re-verifies again and only then deletes it. Failed checks refuse and attempt
   restoration without replacing a newly existing original path. Partial or
   unverifiable removal is not reported as success; retained quarantine paths
   and restoration errors are reported per target.

Only Git-ignored, untracked, link-free trees older than `--min-age-hours`
(default 24) qualify. Socket, FIFO and device entries always refuse, even
with a discard decision. On Linux, a process of yours that cannot be inspected
(for example a non-dumpable `sshd`) refuses a target unless you name it with
`--accept-uninspectable NAME` while planning; the plan records that choice.
Stop test and capture writers for the selected set before applying a plan.
These checks detect known users when they run; they do not prove exclusive use
or protect against concurrent or adversarial mutation. Windows rename detects
sharing violations, not every possible open handle.
Permission failures are reported without changing permissions or blindly
retrying filesystem functions; incomplete removal is reported as partial.
`tools/typecheck.py` keeps its prepared environments under the same
`ce-tests-<canonical-checkout-key>/typecheck/<platform>/` retained cache.
Changing scratch storage starts a separate cache; keep the same setting between
`--prepare-only` and execution. This does not relocate unrelated tools' caches
or caller-selected reports.

For a focused lane, repeat `--test-file tests/test_name.py` with exactly one
named plugin to avoid importing unrelated test modules. The selector accepts
only existing, unlinked Python test files inside that plugin's `tests` tree;
it retains the usual containment and time budgets and fails if no selected
tests run. Combine it with `-k` to preserve a diagnostic lane's exact test
roster without collecting the full plugin suite.

The resident repository-map native lane uses
`agent-worktrees --allow-explicit-tiers --test-file tests/test_repository_map.py
--test-file tests/native/test_repository_map_native.py` with this runner.
Set `REPOSITORY_MAP_DISPATCH_PYTHON` to the separately prepared Dispatch
interpreter for the real cross-distribution catalog case. It uses a private
local server, fresh registry and actual CLI/JSON boundary, with one whole-map
call and no per-repository lookup. Missing that interpreter explicitly skips
only the cross-distribution case. This on-demand native lane does not add a
process matrix to required unit CI or qualify an installed rollout.

Explicit out-of-plugin targets use the same bounded runner and admission lease:
`worktree-manager` selects that product's tests, `payload-invocation` selects
`libs/payload-invocation/tests`, and `runtime-source` selects the source
preparation/identity/native-consumer contracts in `libs/versioned-runtime/tests`.
`installation-context` selects `libs/installation-context/tests`, including
the compiler-free PowerShell adapter. Use the same target with
`tools/run_tests_in_devcontainer.py` for ordinary POSIX fixtures on a WSL host;
synthetic POSIX profiles do not establish native WSL guest identity.
`agent-procutil` selects the shared process primitives in
`libs/agent-procutil/tests`, including explicit native daemon wait-status controls.
Its `tests/test_native_helper_python_binding.py` packet exercises explicit
lifecycle bindings and composed Bash/PowerShell installer-policy writers;
the existing path-gated native-selection jobs require the platform's real controls.
`--all` remains scoped to plugin suites.

Native command-lifecycle fixtures materialize the complete installer and its
declared driver dependency closure. The initialized PowerShell host frames its
control replies separately from captured raw stdout, including native JSON.
Refusal comparisons retain every product, command, staging and user-data byte;
only declared driver audit files, the known PowerShell startup cache and Python
bytecode for existing payload modules are accounted separately. Driver requests
must finish nonzero without unresolved execution. Same-size/same-mtime source,
runtime and command mutations remain detected.

The payload-lifecycle controls retain the complete process-helper package,
including its lazy Job-accounting module. Windows deadline and early-parent-exit
checks require an empty owned Job before admission releases. The source-only
test target prepares the update driver and binds its transitive source bodies
to the test-cache key. Real-installer fixtures materialize the complete
execution closure once while retaining each preflight refusal and product-byte
snapshot.

Retained-control origin validation uses the constructor's PEP 610 archive
contract. Empty `archive_info` retains the exact hash-pinned URL and version
binding; an explicit wrong hash, contradictory hash fields or unsupported
archive metadata remains a refusal.

The process SDK's native interpreter controls launch both file-backed and
retained-byte output relays twice from a selected Windows venv whose executable
path exceeds 260 characters, preserving exact output and owned-Job settlement.
The caller-owned launcher also preserves that selected venv's imports, arguments,
streams and exit status over two cycles; bare executable lookup remains supported.

Native development and repair fixtures use the SDK's caller-owned runner with
their existing absolute command limits and eight-MiB per-channel capture bounds.
Timeouts settle the complete owned Job or process group before returning; output
does not renew the command limit. Focused controls retain stream bytes and exit
status and refuse completion while a nested child survives.
The offline source-build controls construct private control and target candidates
through one installation cache, then change a dependency body to require a new
wheel without rewriting the earlier completed control.
Both PowerShell hosts also prove that lifecycle diagnostics arrive before child
completion, once only, with stdout/result framing and failing exit status intact.

The copied-pane boundary controls are an explicit, non-serving native lane:

```text
python tools\run-plugin-tests.py worktree-manager --allow-explicit-tiers --test-file tests\native\test_pane_boundary_native.py --test-file tests\native\test_pane_boundary_posix.py
```

Each host runs its native shell cases and skips the other platform. These use
small synthetic completed prefixes, the real runtime bootstrap and canonical
shell code to check A-start/B-end, removal of A, and quiet absent-handler exit.
Fixture preparation runs the real boundary help check before the timed effectful
calls; first-time full runtime construction is not hidden inside that call budget.
They do not install the full suite, use a real Copilot, qualify terminal
interactivity or prove literal uninstall/reinstall survival. The files stay
outside ordinary unit discovery; pure asset and registry controls remain in
their owning unit suites.

Manager's cold canonical-adopter acceptance has an explicit native lane:

The separate `tools/run-manager-runtime-acceptance.py --contract provider
--root <ignored-output>` packet builds
the actual Manager wheel with its canonical resource hooks, installs it into a
fresh dependency-free environment, removes its disposable build checkout, and
invokes the installed provider through an explicitly prepared native tooling
interpreter. Tooling is a separate disposable environment populated from
Manager's declared development requirements through the canonical seasoned
registry installer, not an editable Manager or Bridge application install.
Tooling preparation and cleanup share the same 300-second group.
The complete-profile/compiler, admission and offline application
lock pipeline runs without mocked producer calls. Synthetic associated
first-party inputs have no registry dependencies; this is not production-feed
transport or the full real Manager dependency closure. Wrong source identity
and corrupt wheel inputs refuse without changing completed output or activating
a runtime. The existing 300-second group, 180-second native child and 30-second
assertion limits remain unchanged. This packet does not qualify the separate
multi-install adapter's existing deadline failure, default routing or rollout.

The focused `tests/native/test_manager_runtime_install.py -k
preparation_completed_units` packet separately connects the real Manager copy
and inventory producers to the existing native installer child observer.
Completed units keep productive work alive beyond the unchanged quiet
allowance; silent work still expires, and failed diagnostic delivery cannot
publish a completed payload. Source bytes remain unchanged. These are isolated
producer/consumer controls, not a full bootstrap, live cutover or rollout.

```text
tools/run-python tools/run-manager-runtime-acceptance.py --root .validation
```

It uses the existing process-tree containment supervisor and one 300-second
group budget for fresh/legacy-repair fixture construction plus the assertions.
All Manager acceptance contracts retain their sandbox and report its path when
process settlement raises `UnreapedProcessError`, preserving that original error.
Successful runs and settled failures still clean up normally. A retained sandbox
may remain owned by unresolved processes; it is not ordinary failed-test debris.
Run `tools/run-python --with pytest -m pytest -q tools/test_run_plugin_tests.py -k manager_acceptance_`
through the bounded test supervisor for the focused wrapper controls. They inject
the unsettled-process error without creating a genuinely unreaped process.
The runtime contract overlaps its seven independent entrypoint/progress controls
with genuine fixture construction inside that same contained group. It waits
for both before running the remaining installed-runtime consumers serially;
the selections are complementary and use separate pytest temporary directories.
Fresh construction and archived-release repair run in separate processes with
distinct fixture roots and output files. Both must succeed before the final
rollback preparation reads their results; no shared-root mutation runs in parallel.
Construction failure settles the input-control process, and a failed control
cannot admit the installed-runtime consumers. The group and resource limits
are unchanged. Fixtures are constructed before their consumers' unchanged
30-second item checks;
no constructor, dependency policy, package health or failed-selection assertion
is mocked. The native owner prepares the test interpreter through
`run-plugin-tests.py` and retains its admission lease. Assertions use that same
interpreter with the portfolio/command guard, isolated state roots and explicit
native-file selection under the existing process-tree supervisor; they do not
rebuild a second test-tool environment inside the timed product-construction
group. The ordinary Manager
suite does not recurse into that prepared native lane. Report both ordinary
orchestration/assembly units and this cold native acceptance before publishing
a Manager installation change; neither is a substitute for the other.
The runner's default file discovery honors the existing
`[tool.pytest.ini_options].norecursedirs` declaration before passing explicit file
groups to pytest. `--test-file` deliberately retains access to the prepared
native lane; those tests still require their native driver's fixture data.
The migration fixture requires Git history containing published pre-engine
Manager `0.6.35-dev1` at `9c7a61518540787498c77a284f640c36bbe7d8e4`.
It executes that release's controller against the new payload, witnesses the
old launcher fail with an interpreter-only selection, then enters the new
bootstrap and reuses the same registered command without `uv` on `PATH`.
This is an isolated handoff proof, not a live-host or live registry-age probe;
missing pinned history refuses the lane rather than substituting new code.
The lane also constructs two same-package, distinct generations, imports both
through their isolated installed interpreters, and exercises a real contained
fixture mux cutover to the source-qualified target. Injected failures before and
after the second selector replacement prove both selector states and runtime
receipts survive, with no failed-update cutover. Fixture mux processes suppress
production breakaway and are terminated/waited within the containing test.
The installed-generation update witness forbids installer IPC to the incumbent
and predecessor recovery/termination. It waits for the real old daemon to exit
cleanly and for its successor to acquire the work lease, while preserving all
incumbent runtime file hashes. This Manager-only proof does not qualify the
assembled suite's ordinary-update/repair paths or scheduled registrations.

Whole-suite replacement has a separate manual Windows VM portfolio:
`installation-context-full.yml`, `portfolio=manager-suite`. It runs normal
update, repair and fresh installation in independent disposable GitHub-hosted
Windows jobs:

```text
tools/run-python tools/run-manager-suite-acceptance.py --root .v --mode normal
tools/run-python tools/run-manager-suite-acceptance.py --root .v --mode repair
tools/run-python tools/run-manager-suite-acceptance.py --root .v --mode fresh
```

The same runner has a separate, explicitly selected authentic-source case:
`portfolio=manager-worktrees-source`, with `source_sha` set to a full commit
already merged into Dev. The job freezes the fetched Main commit and verifies
Dev ancestry before fixture construction. It copies those real Git objects into
an independent fixture repository; it does not synthesize versions or commits.
Its constructor requires an owner-admitted governed package feed. The protected
Windows qualification feed is not available to this candidate-branch job;
missing feed configuration is a failed prerequisite, never native acceptance
or permission for a public-index fallback.
Its direct, disposable-hosted-Windows-only invocation is:

```text
tools/run-python tools/run-manager-suite-acceptance.py --root .v --mode source --main-commit <full-main-commit> --dev-commit <full-merged-dev-commit>
```

Only Manager, Worktrees and their producer-owned application/wheel closure
participate. The canonical application producer prepares both frozen inputs
before installation. After the fresh Main installation, the generated installed
Manager command performs an ordinary `update --project example`, with both
independent source policies selecting the frozen Dev repository. The fixture
does not inject a source packet or mock the producer. Evidence compares the
actual installed application declarations and source identities, physical
environments, native command-routing proofs and retained fixture data.
Source acquisition uses the existing context-owned read-only Git HTTP owner,
serving a bare clone of the actual frozen objects without a transport commit.
Fresh snapshot provenance comes from the actual donor origin through the
existing producer normalizer and descriptor input.
Manager launcher proofs query the existing terminal capability for the actual
interpreter; equal package versions cannot hide a stale generation.
Fresh Worktrees installation uses the selected snapshot's complete-application
receiver, not the direct-wheel installer. Its startup receives the independently
delivered original command owner, selected source pin and fixture project context,
matching the ordinary source-update planner rather than assigning ownership to
the prepared source payload. The original owner's existing lifecycle wrapper
reserves ownership before the fresh receiver writes any application launcher;
fresh reservation is not deferred until startup. Its generated CMD and PowerShell
launchers are checked through UV's actual interpreter-selection diagnostics
(`RUST_LOG=debug`); they do not emit the legacy payload-resolver trace.
Contained controls exercise the complete receiver's installed application layout
and reject both stale launcher variants even with identical command output.
The source case uses one compact private allocation in the disposable runner's
home, not the checkout's potentially foreign-owned ancestor chain. `--root .v`
still selects the diagnostic destination. Every stage and the observer use the
same private execution root; evidence is copied back before removing it, and
removal requires confirmed settlement. Unsettled or failed evidence/cleanup
retains the allocation explicitly in `source-runner.json`. No shared ancestor
ACL is changed or producer ownership check disabled. Transport startup is also
covered in a fresh `python -I` fixture process, and mocked observer controls do
not require PowerShell to be installed; actual native observation still does.
Owned allocation cleanup uses the existing read-only-aware native temporary
directory owner, including actual read-only Git-object controls.
The original 1,800/900/300/90-second preparation/exercise/assertion/settlement
allocations and process observer remain unchanged; settlement inventories
remaining fixture-owned tasks and runtime processes. This case does not launch
New/Resume actors or installation-survival tests, qualify the whole suite, or
establish production adoption. Staging-failure, cutoff and removal acceptance
remain separate requirements; neither contained controls nor a source merge
substitute for a successful hosted result.

The normal and repair commands refuse local execution before creating fixtures.
Each of those whole-suite cases
constructs V1 and V2 through canonical materialization, starts the applicable
V1 portfolio, and calls the real installed Manager for normal updates or its
native bootstrap repair entrypoint for repair, against the same default HOME
and durable data. The private repaired-engine handoff is not a substitute for
constructing the fresh Manager first. Controlled acquisition replaces only external artifact
delivery and credentials; the planner, constructors, launchers and scheduled
registrations remain real. Missing prerequisite or resident-attribution evidence
fails acceptance rather than reducing the portfolio.
The disposable project explicitly opts Vault into runtime participation with
`enabled: true`; plugin visibility alone is not activation. This does not alter
the default inactive behavior or any operator configuration.

Fresh mode uses the complete frozen required-readiness profile and real CLI
payload acquisition described above. An explicitly uncounted discovery engine
precedes construction from the CLI-selected payloads; the installed Manager then
executes its normal updater. Every eligible installed runtime must import from
its selected private slot at the exact payload version, and the actual selected
Machines owner must satisfy required application readiness. The lifecycle
witness reuses the installed-core Create/Open/detach/exit/Resume actions, mocking
only inference. It rechecks payload bytes, selected origins and native executable
hashes across the two stages, retaining the exact Git transport endpoint when
restarting the bounded fixture server. The outer coordinator keeps its existing
1800-second preparation, 900-second exercise, 300-second assertion and
90-second finally-owned settlement limits. Default private HOME roots allow the
existing registration/resident cleanup owner to settle both failure and success.
Fresh construction is neither an admitted baseline-to-candidate upgrade nor
required promotion enforcement. Its result explicitly grants no source admission;
the original synthetic replacement and installed-core witnesses remain separate.

Fresh Manager observation verifies selected-slot origin/version, every installed
candidate Python module and constructor-record hashes against the frozen artifact.
It explicitly grants no source admission and does not manufacture an exact-source
receipt. The admitted installed-core witness retains its existing receipt checks.
Completed runtime-closure diagnostics are retained even if the later Manager
observation fails; they are not a successful fresh lifecycle result.

The fresh job also supplies a pinned official portable KeePassXC CLI for Vault's
real backend readiness; it does not create or unlock a database. Failed required
readiness retains bounded raw reports through the selected Machines owner's
admitted, execution-bound read-only actions, without applying repair or relaxing
the original readiness refusal.
Delivered payloads retain exact full-manifest identity after runtime construction;
failed comparisons retain bounded path/hash differences without cache exemptions.
Post-lifecycle comparison retains one bounded report for every changed payload
before raising the original first refusal, including secondary diagnostic-write
errors as notes. It does not stop at the first changed owner or certify any
changed payload.
Index configuration, role and catalog helpers explicitly disable bytecode writes;
the runtime's existing owned-cache policy is unchanged.

If baseline preparation reports a Vault activation refusal, the fixture also
runs the retained payload's read-only activation reader under a bounded native
owner. Caught payload exceptions and a refused configuration owner's bounded
stderr become diagnostics without changing the reader, opt-in, original
failure or settlement requirements.
Missing payloads and settled probe timeouts/output-limit failures are secondary
diagnostics: the original assertion or `check=False` result remains intact.
Unconfirmed execution or cleanup still propagates with its exact process/Job
custody rather than being reduced to a diagnostic result.
If a driver refuses before advertising its request, diagnostics may retain
bounded, strictly named request logs from that case's isolated driver directory.
Advertised requests retain priority; unrelated files, witness data and other
homes or subdirectories are not scanned.
The fresh-suite command owner uses that same collector before propagating a
failed bootstrap command, so an outer participant-close exception does not
silently discard the case-owned original request log. This is diagnostic
retention, not recovery, participant release or acceptance of the failed install.

The Index host role is written as YAML readable by both native and
dependency-free role resolvers. Preparation explicitly provisions its full
independent engine through the native installer; ordinary Manager updates
preserve that separately managed engine rather than provisioning it implicitly.
Its exact native process identity, running version, healthy readiness and sealed
slot are attested as retained; it is not misclassified as a replaced runtime.
After cold setup, the Codespaces owner starts through its installed on-demand
ensure API, retaining the controlled caller's delivery environment, with
installed liveness observed before recording V1. Its real native scheduled
registration is retained and its current-runtime resolver is separately verified.
Worktrees' V1 monitor is explicitly ensured through its installed on-demand API;
installation alone intentionally need not start an absent monitor. A
fixture-owned Codespaces tenant hold, periodic Worktrees list demand and an
authenticated Manager subscriber keep these on-demand residents needed through
the final routing and exclusive-work probes without changing their idle policy. The Manager subscriber
follows the current route and releases the prior and final generations.
This synthetic demand does not qualify a real remote SSH channel.
Settlement releases the fixture tenant,
uses Codespaces' generation-bound `owner --stop` and waits for normal channel
cleanup before removing the exact owned scheduled registration. Task termination
alone is not daemon-exit evidence. Idle policy, deadlines and final birth-verified
resident-exit assertions are unchanged.
Observers retain each successor's native handle through the final sample rather
than reopening a possibly exited process ID after the update. Failure artifacts
include bounded tails of the fixture's known Bridge and Codespaces daemon logs;
durable application data and unrelated files are not collected.
Bridge's first observed incumbent exit also snapshots those bounded logs before
successor startup can truncate the shared output files.
Strict V1 snapshots retain hashes, size, modification time and native file
identity for every file. Failure diagnostics name added, removed and changed
paths after update and after settlement, with exact counts and bounded metadata
samples rather than file contents. No cache-file exemption or resealing converts
a changed immutable slot into retained evidence.
The outer VM coordinator retains a bounded process trace beginning immediately
before baseline observation and sealing, through exercise and settlement.
Construction noise does not consume its at-most-512 process birth identities with component,
module and cache-flag observations. Raw command lines and argument values are
not retained. Readiness and the final stop/report are checked; scan failures
remain explicit failures. This trace supplies candidate launch evidence, not
proof that a particular process wrote a changed file.
For fresh selected-suite installation, the trace starts only after preparation
has recorded readiness; constructor processes cannot consume the lifecycle
record allowance. Scan failures retain at most eight exception types and
HRESULTs and numeric CIM native/status codes, never exception messages or
argument values, and still fail the lane.
The already-caught exception also supplies only allowlisted UInt16/UInt32
error-data fields and at most four inner HRESULTs, with explicit unavailable
and truncated indicators. String-valued codes, arbitrary properties and inner
messages are omitted; diagnostic codes do not change failure classification
or acceptance. No extra provider query is issued to obtain them.
The census requests only its four consumed process properties. Scan-error
samples also retain elapsed milliseconds and the record count at failure;
polling cadence and failure policy remain unchanged.
After the observation window arms, one owned local DCOM CIM session is reused
for the census and closed in `finally`. Creation retains its one-second limit;
each query has the explicitly approved five-second limit. The outer deadline,
cadence and record/failure caps are unchanged. A scan or session-close failure remains fatal; an unarmed
window creates no session. No service or remote endpoint is provisioned.
The assembled Manager update retains a finite stderr allowance of 4 MiB per
declared component plus Manager, rather than applying one component's 4 MiB
capture to the entire suite. Other fixture calls and stdout keep their existing
limits; execution deadlines and per-unit source progress remain unchanged.

Cold preparation has an 1800-second owned-process deadline; exercise has 900 seconds.
The fresh lifecycle witness separately waits up to 120 seconds for the actual
initial or resumed user event, covering the two existing 60-second New
required-readiness passes before the unchanged 60-second completed-turn check.
Resume's actual prompt attachment shares that same 120-second launch allowance;
waiting for its user event does not reset the clock after attachment.
Both waits remain clipped to the exercise deadline. The installed-core witness
keeps its existing timing; this phase split neither changes production
readiness deadlines nor permits incomplete conversation or pane evidence.
Assertions retain a separate 300-second runner boundary and the usual pytest
item limit. Settlement runs independently after success, stage failure or
timeout. The disposable VM owns the outer scheduled-registration and explicit
product-daemon lifetime boundary; this flow does not run inside a restrictive
local test Job. The workflow retains synthetic diagnostics and cannot pass on
failed or missing settlement. Neither this test flow nor a passing component
test asserts that whole-suite acceptance has already passed.
Fresh lifecycle teardown also retains a bounded daemon-instance outcome
projection with total unsettled and omitted counts. A held reservation outside
the sample still fails, and a diagnostic-write error cannot mask the original
unsettled-custody refusal.
The retained-payload check after lifecycle execution uses the same bounded
path/hash difference projection as construction diagnostics. Added bytecode is
still a change, never an exemption or a reason to reseal the frozen manifest.
The runtime-resolution source guard distinguishes canonical selected-slot
layout comparisons from direct nested-venv launches and root-link comparisons;
only the former are readiness observations rather than launch paths.
Index's payload-stability packet executes the actual session scope writer and
native shell entries twice against a cold copied payload, including its
configuration-reader dependencies. It sets Python environment cache controls
deliberately ignored by `-E`; explicit `-B` must still preserve every payload
file. Role/construction fixtures use real Git roots and complete reader inputs,
not invalid explicit repository overrides or successful configuration callbacks.

The bootstrap RedirectionGuard controls create links as an unprivileged user:
Windows deliberately [trusts administrator-created links](https://www.microsoft.com/en-us/msrc/blog/2025/06/redirectionguard-mitigating-unsafe-junction-traversal-in-windows).
An elevated test host
uses a restricted same-user thread token only during fixture link creation,
then restores its original identity, including on failure. File-symlink cases
retain their developer-mode/privilege prerequisite; guard and physical-path
assertions are not relaxed.

Prepared-source Manager selection/recovery has its own bounded native contract:

```text
tools/run-python tools/run-manager-runtime-acceptance.py --root .validation --contract source
```

Its four existing constructions run as separately process-contained commands
sharing one 1,800-second aggregate deadline with the final assertions. Every
command receives only the remaining aggregate allowance, not a fresh timeout;
an individual stage may use more than 300 seconds. Assertions retain their
30-second item limits.
Production constructor/inactivity limits and all other native contracts remain
unchanged. No cold builds are added to the original runtime lane or required
PR CI. One borrowed test-environment lease and retention-aware sandbox span
every group; a failed step stops later work and unsettled processes retain the
sandbox. Fixture receipts carry the original bytes/file-identity witnesses
between steps. The source lane uses
an automatically cleaned OS-temporary sandbox, avoiding Windows path-length
failures from source-plus-repair identities below a deep checkout. It constructs
real non-editable same-package source generations. Source fixtures use the
canonical source materializer before identity stamping, including nested
first-party references; the legacy bootstrap copy is not a prepared-source
assembly. Manager's explicit Dev
self-update acquires a clean standalone fixture's merged `dev` tip using its
own trusted preparer, independently of a different service-source policy.
The first apply runs the actual standalone Python bootstrap adapter under an
isolated base interpreter without site packages. Its cold construction uses the
same four constructions rather than an additional fixture or deadline.
The lane refuses a subsequently dirtied acquisition checkout without changing
the installed selection through both self-update and bootstrap, while an already
qualified exact payload remains reusable without resolving that dirty checkout.
It repairs an intentionally
damaged installed module into a distinct slot, then reuses that exact healthy
repair. Dry-run reports the actual source selection; the damaged slot and its
completion/origin receipts remain unchanged.
Both the repaired interpreter and the restored previous interpreter must resolve
the same fixture-default data root without a root override, report their actual
installed prefix/module/generation, and read the original SQLite witness and
schema version. Config, database bytes/file identity and global command contents
are preserved. This is synthetic compatible-state continuity, not qualification
of production data migrations, the shell bootstrap's download/prerequisite
transport, service-source engine repair or host rollout.

Independent service-source engine repair has a separate native contract:

```text
tools/run-python tools/run-manager-runtime-acceptance.py --root .validation --contract engine-source
```

It uses the same 300-second group and 30-second assertion budgets in an
automatically cleaned OS-temporary sandbox.
The existing account-isolated repair fixture supplies the registered incumbent;
only native Copilot payload acquisition is substituted with its local published
fixture. Manager acquires merged Dev, prepares it through trusted tools, runs
the actual native runtime-only repair and queries the constructed engine's real
inventory. It first constructs the exact source engine, damages an installed
module, then invokes the same pinned native command twice: canonical distinct
repair must preserve the damaged slot, and the next call must reuse the healthy
repair without changing selection. This includes the canonical repair owner's
control/candidate constructions, not an in-place edit or a fake successful
native result. Upstream Dev advances between repair and inventory: the complete
subsequent suite packet must still name the original commit/tree and artifact.
The final suite process is intercepted to check that packet and exact selected
argv; this does not exercise marketplace refresh or the full update portfolio.
The installed interpreter and generated global command execute, the installed
module belongs to the selected non-editable slot, and the original default-root
SQLite witness/schema, config/database bytes and file identity are retained.
Command ownership remains the incumbent's. This is not production-data migration,
consumer cutover, namespaced repair or host rollout evidence.
The coupled mode/recovery units additionally check both enabled and disabled
adopted-Manager recovery through the source-health fallback, CLI parser,
control-process argv and settlement, alongside the existing adopted-Manager
recovery controls. The native runtime-only lane keeps that recovery disabled.

The archived normal-updater consumer has its own explicit Windows contract:

```text
tools/run-python tools/run-manager-runtime-acceptance.py --root .validation --contract updater
```

It prepares the actual Worktrees `1.24.91-dev1` release and broken Manager
`0.6.35-dev1`, then invokes the old payload's normal project `update` command
without force or Manager-bypass flags. A staged-index snapshot is materialized
through the release helpers into a private published-like Git artifact.
Copilot delivery and credential transport are controlled fixture processes;
Git checkout, canonical package construction, the fresh-interpreter handoff,
registered Manager launch and the private Windows Terminal profile writer are
real. The resulting profile must report `verified_current`.
Archived-fixture preparation and normal-update consumption each retain a
300-second containment boundary. A separate 300-second admission/concurrent-caller
phase reuses those constructed fixtures: it checks healthy reuse without source
parsing, unadopted no-op, failed source pin and denied credentials with prior
selection preserved, repair of unexecutable legacy and completed canonical
interpreters, and an in-flight old caller skipping installation followed by
recovery on the next normal invocation.
Pytest items retain their 30-second limit.
This proves the updater migration contract, not release qualification or a
live-host rollout.

Supported Manager removal has its own explicit native contract:

The admitted pure packet also covers batch-custody input refusal in
`tools/promotion_unit_tests/test_manager_uninstall.py`, before filesystem
ownership can be acquired. Real lease contention and removal remain in the
separate functional/native portfolios, not the unit-only CI packet.

```text
tools/run-python tools/run-manager-runtime-acceptance.py --root .validation --contract uninstall
```

It prepares a real standalone payload and canonical installed Manager in a
redirected disposable home, then checks an actual installed daemon start,
health request and graceful shutdown before non-mutating preview, installed-self
refusal, actual external removal, repeated absence and actual reinstall.
The daemon and Installation & Updates list command execute their production
child argv without an inherited bytecode suppression setting; both must leave
the sealed runtime unchanged.
The removal exercise then creates a real post-construction CPython cache beside
an inventory-owned source and removes it without rewriting the sealed inventory.
Ordinary removal controls cover timestamp and checked/unchecked hash headers,
optimization tags, another interpreter tag, unknown artifacts and plan-time races.
`worktree-manager/tests/test_runtime_inventory_windows.py` also checks every
ancestor through native Windows attributes without requesting its full inode
metadata. All reparse points and non-absence errors still refuse; artifact
hashes and before/after metadata snapshots remain unchanged. Run these alongside
the existing inventory suite's long-path and sealing-progress controls; they
do not substitute for the installed/native contract below.
Installed package/payload hashes and origin evidence must match; runtime slots,
selectors and owned frontdoors/registration must disappear while durable-state
bytes remain. No synthetic inventory, constructor mock or manual fixture
deletion substitutes for removal. Initial installed preparation and the
removal/reinstall exercise use separate existing 300-second native groups:
each requires a real cold construction, with a 240-second command bound inside
its group. Ordinary pytest items retain 30 seconds. Other native contracts,
production deadlines and required PR CI are unchanged.
The disposable daemon is caller-contained and fully settled before removal.
This operation does not launch a mux or Copilot, qualify interactive session
survival, or authorize a host uninstall/rollout.
The ordinary Manager suite excludes this prepared lane.
The manual `installation-context-full.yml` portfolio `manager-uninstall`
executes the same owner on a fresh Windows runner with Python 3.12, read-only
repository permissions, exact checked-out source verification and a 15-minute
setup/job envelope. Its native groups retain their 300-second boundaries.
It is not part of required PR CI or the default scheduled portfolio.

Retained mux shell callbacks have a separate, independently contained contract:

```text
tools/run-python tools/run-manager-runtime-acceptance.py --root .validation --contract callbacks
```

The `runtime`, `callbacks` and `source` contracts accept optional
`--main-seed <40-hex Main commit>` to pin composed inputs when the tracked Main
ref advances. Evidence records the exact source, seed and composed tree; malformed
or inapplicable pins refuse before preparation. This does not allocate versions
or replace the canonical promotion owner. Windows callback preparation records
only token-user/default-owner comparison booleans and installed SDK hashes.
Raw SID values are not persisted or printed, and ownership admission is unchanged.

This does not replace or split the original ten runtime checks. Each contract
keeps the existing 300-second aggregate budget and 30-second pytest item limit.
The callback contract cold-constructs a real package while recovering an
unchanged selector whose old slot is missing, then executes the actual retained
PowerShell/Bash registration and removal bodies with `uv` absent. It observes
real registry updates/tombstones against a private live rendezvous and an owned
fake engine, not command-string assertions. A distinct contract avoids adding
another cold construction plus consumer subprocesses to the original group,
whose measured native Windows execution is already close to its unchanged bound.
That contract also removes only the selected marker from an otherwise healthy
constructed installation: dry-run must plan repair, then apply must restore the
selection using real installed health and unchanged origin/completion receipts.
An unexpected constructor call fails the test rather than rebuilding silently.
The same prepared installation is reused for empty and whitespace-only selector
repair; it is not rebuilt for each state. `tests/test_manager_selector_states.py`
uses real canonical file publication/recovery for both selector fields, including
faults before/after the second replacement, exact blank-byte/absence rollback,
held runtime/publication custody, and unchanged invalid-name/target refusal.
`tests/test_companion_popup_runtime.py` separately executes the generated Ctrl+K
popup command through the Windows command shell against a synthetic installed
fixture CLI and real retention bootstrap (not a package-construction proof).
It checks paths with spaces, exact Companion argv, the held lease, target prefix,
root binding, stdin/stdout/stderr and exit status without opening a popup/TUI.
Source and legacy entries execute through an owned `uv` stand-in. Since the
PowerShell runtime resolver is shared, also run the real callback contract after
changing it; the original ten-case cold contract need not repeat for popup text
and equivalent resolver extraction alone.
The payload suite's PowerShell contracts require a real `pwsh`; when it is absent
from the isolation container, run that target through the host's contained runner
rather than counting skipped PowerShell contracts as validation.
On native Windows, the generator file's complete portfolio can run in two
complementary bounded selections: `-k "agent_machines"` and
`-k "not agent_machines"`. Account for both test/skip totals; neither alone
is complete coverage. These keep the repeated native governance contracts
within the existing per-run budget without extending any item deadline.
Disposable Worktrees copies retain the complete runtime/dependency graph
where consumed, but do not write bytecode that no later fixture reuses.

For an explicit clean/reprepare without running tests, use the existing runner:

```bash
tools/run-tests <target> --reinstall --prepare-only
```

This cleans only that target's current-platform test environment in this
checkout, after acquiring its normal lease. A busy environment refuses or waits
under `--admission-wait`; linked cache roots refuse before cleanup. Other
targets, platforms, checkouts, installed runtimes and the global UV cache are
untouched. Legacy checkout-root `.test-venvs` trees are reclaimed separately
with `tools/reclaim_legacy_test_dirs.py`; purging UV's cache is never required.

On Windows, cache inspection/removal and disposable sandbox cleanup use one
native extended-path spelling so deep private UV wheel paths do not become
false missing-file/nonempty-directory failures. Drive, UNC and already-native
paths retain their targets; POSIX paths are unchanged. This changes neither
machine long-path settings nor ownership: rebuild keeps the leased root,
linked roots/ancestors refuse, child junctions are unlinked without traversal,
and failed cleanup cannot publish a ready dependency fingerprint. Disposable
group cleanup still follows confirmed process reaping; an unreaped scope
retains its sandbox, including overlong files.

> **Cached local dependencies are source-bound, not editable.** Path dependencies
> install as retained copies in the source-bound scratch venv. The runner
> fingerprints their complete canonical/transitive local source graph, explicit
> companion projects and retained standalone build resources, not just package
> versions or manifests. Changed, added or removed source files trigger a rebuild;
> generated build/bytecode/cache files and unrelated projects do not.
> Both automatic source drift and explicit `--reinstall` forward reinstall to UV,
> so rebuilding cannot silently reuse an old same-version local-path wheel.
> Rebuild cleanup preserves the leased environment directory and unlinks child
> junctions without traversing their targets, including under Python 3.11.
> Native GUI-parent probes capture child diagnostics even when `pythonw -I`
> cannot import the installed dependency API; an opaque exit code is not
> windowless-launch evidence. This also means a shared
> lib's **own** test suite (its top-level `libs/<lib>/tests/`, as opposed to
> any plugin's `tests/`) is never run by this runner at all — it belongs to
> no single plugin. Validate it directly against one specific vendored copy by
> shadowing the venv's stale install on `PYTHONPATH` (the `SSH_MANAGER_WINDOWS_PROXY_TEST`
> example just below does exactly this). See CONTRIBUTING.md's *Hot-patching a
> deployed venv for fast pre-merge iteration* gotcha for the fuller loop,
> including validating a fix against the real deployed CLI (not just this test
> venv) before a PR merges.

Every invocation is contained by default. The runner redirects user, Copilot,
plugin, XDG, and temporary state beneath a per-run sandbox; owns the pytest
process job/group and its ordinary descendants; and enforces budgets at three
time scales: 30 seconds per test, 300 seconds per sequential 25-file sub-suite,
and 900 seconds across the plugin. Each sub-suite also defaults to 128
processes, 4096 MiB of process-tree memory, and 2048 MiB of temporary storage.
The pytest group parent is created with mode `0700` on POSIX, so an inherited
shared-write umask cannot expose the fixture namespace.
Each group's own pytest directory, `t/g<index>` beneath that parent, is also
created with mode `0700` before launch; the short names keep Windows fixture
paths within path limits. Outside qualification runs the monitor checks the
sub-suite wall clock before observing exit, so an exited command cannot hide an
already-exceeded deadline. On POSIX the test command inherits neither the
controller's status/owner descriptors nor their environment variables.
The runner resolves its temporary parent before allocating that owned sandbox,
so Windows short TEMP aliases do not look like redirected daemon registries.
Daemon-registry redirection and ownership refusals remain unchanged.
PowerShell module discovery uses a sandbox-owned `PSModulePath` by default,
so inherited host modules cannot autoload into a test. Core PowerShell commands
and native application lookup remain available. Only the existing explicit
host-state tier preserves the caller's module path; ordinary contained runs
do not modify the parent environment.
Changed-plugin selection always includes both `copilot-extensions-maintainer` and
`customizing-copilot`, whose suites inspect other plugins' session-context
contracts. An admission-wrapper change must therefore pass the real whole-suite
hook-composition consumer before merge, not first encounter it in post-merge
CI. This scheduling adds no new policy exception or scanner allowlist.

Temporary-storage accounting uses a fresh `scandir` walk per check and retains
each entry's native metadata instead of issuing repeated path-stat calls.
On Windows, each check has at most two readers and at most 32 directories
per submitted batch; POSIX traversal remains serial. Each invocation measures
growth and removal afresh, without caching totals between checks. Reader
failures propagate, and cancellation or failure waits for active readers to
close before returning so the caller can safely clean up its sandbox.
Symlinks remain excluded; counting and process-tree termination at the storage
ceiling are covered by native containment tests.

Sandbox cleanup requires verified process-tree termination, not just the
command's exit. The POSIX controller reports status through a private pipe
and keeps its PID allocated until teardown; the owner verifies its group and
session identity before each signal and confirms no live members remain.
The controller stays live through TERM grace and is excluded only from the
grace-period member count. An identity-checked final SIGKILL is mandatory even
when an earlier census appears empty; post-kill membership must reach zero.
An independent owner pipe stays open only in the runner. EOF makes an abandoned
controller terminate and then kill its own still-pinned group, both during
command execution and after reporting status; abrupt runner death cannot leave
the controller waiting forever.
Failed membership observation also releases that pipe before waiting for the
controller, allowing its independent reaper to escalate while the original
unreaped error still requires sandbox retention.
Zombies still count toward process admission but cannot hold sandbox files.
Windows teardown explicitly terminates the Job Object and waits for zero
active members before closing its handle. Uncertain termination raises
`UnreapedProcessError`; plugin and standalone runners and the parallel coverage
collector retain their sandbox, detach automatic cleanup and report its path
rather than deleting potentially owned files. Normal exit, deadline and
cancellation retain the same reaping requirement and existing resource limits.
If the environment audit also fails, the unreaped error retains precedence
and reports both failures; an audit exception cannot authorize file deletion.

After verified reaping, Windows access/sharing errors 5, 32 and 33 may retry
the same directory cleanup for at most five monotonic seconds, with a visible
warning. The asynchronous group cleaner and outer sandbox use the same helper.
Expiry raises `SandboxCleanupError` with the original error as its cause and
retains the outer sandbox without starting a second retry budget. Other
errors, POSIX cleanup and unreaped-process retention remain unchanged.
Pending native cancellation is preserved. Cleanup adds no process termination
or permission-repair path, and its time still counts against the existing
plugin aggregate budget; no test, group or installer deadline is extended.

Full dispatch execution in the CI smoke matrix (push, manual and promotion)
distributes its complete file inventory across three independent jobs.
The PR owner uses two complete/disjoint jobs. Its default sequential process
group is ten files rather than twenty-five: the hosted second assignment
exceeded the unchanged 300-second group budget before completing its last
cases. Each assigned file still runs exactly once, with no marker/filter
change. The runner's explicit file-group limit still wins; other plugins keep
their existing grouping, and all item, group, plugin and job deadlines remain
unchanged.
`tools/ci_plugin_partitions.py` assigns
whole canonical 25-file cohorts round-robin and supplies explicit `--test-file`
arguments to the same contained runner, which may subdivide an assigned cohort
into tighter sequential process groups. Every file belongs to exactly one
partition, and every full-suite partition remains required by the applicable aggregate;
a failed or cancelled partition fails the gate. Local unfiltered runs remain
sequential. Item, sub-suite, plugin and 12-minute job deadlines are unchanged.
This addresses #6052's recurrence where all 5,933 tests passed but aggregate
reporting/cleanup reached the job deadline. Partition-contract tests exercise
the actual runner's file-selection boundary, native helper CLI, complete
inventory and workflow/gate wiring; empty or invalid partitions refuse rather
than silently falling back to a different suite.
These contracts execute in both required native test-runner lanes, independently
of the selected plugin smoke matrix. Their changed-path selectors cover the
partition helper/tests, contained runner/tests and CI workflow, so scheduling-only
changes cannot bypass the complete/disjoint coverage and runner-compatibility
checks.
Promotion qualification derives every required partition name from the helper's
literal `_SMOKE_PARTITIONS` mapping without executing candidate Python. Its
receipt binds the normalized workflow and helper bytes. Missing, unsuccessful,
duplicate or unsupported rows still refuse qualification; both native promotion
contract lanes also select changes to this scheduling helper.
The development regression
`test_isolated_matrix_and_files_cli_need_only_the_single_script` copies only the
partition script and runs ordinary `matrix`/`files` commands with `python -I -S`,
without repository helpers or site packages. It checks the matrix and exact
second-group file arguments using synthetic test paths. This native-process
witness does not expand required unit-only CI or qualify periodic-container
enrollment.
The former PR-only coverage-selected Dispatch pilot, which required PR CI no
longer runs, requested one matrix row through `--single-job-plugin
agent-dispatch`. Selection and its evidence artifact ran once, not once per
complete-suite partition, and the explicit matrix override left every other
plugin and the default full partition policy intact. Qualification required the
complete canonical execution step, including its partition environment and file
selection; appended collection/filter flags, shell failure masking and changed
partition selection refused qualification. The retained manual runner is
described in [Coverage-selected plugin execution](coverage-selected-plugin-execution.md).

Agent-index's fleet-ingress tests select the same-checkout `fleet-manager[auth]`
distribution explicitly during development preparation. Its runtime metadata
keeps an ordinary versioned optional dependency, not an escaping standalone
project path or a vendored Gateway copy. The runner fingerprints that project's
dependency metadata and uses an editable test install so source changes remain
visible. The canonical dependency-seasoning adapter retains the shared
`libs/versioned-runtime` build resources needed by that standalone distribution,
just as standalone test preparation does; it does not bypass policy or build
from a mutable source fallback.

The independent `libs/docker-resource-producer/tests` suite uses only a fake
Docker process and temporary JSON state, never a live daemon. Current required
PR CI admits only the source-bound unit packet and does not run this independent
suite. A green PR gate is not evidence that these fixtures ran. Run the suite
explicitly under the existing test containment, including Linux on the declared
minimum Python 3.10 for POSIX-only cases; record unavailable platform coverage.
Isolated dependency provisioning uses the canonical seasoned UV adapter.
The library also declares the native seven-day UV cutoff for direct consumers.
Use the selected interpreter explicitly without replacing the caller's Python
environment. This catches fractional-timestamp and
optional TLS client-identity compatibility; it is not live Docker lifecycle
acceptance.

On Windows, contained runs also set the installer test-mode contract
`COPILOT_EXTENSIONS_TEST_CONTAINED=1`. Conforming installers virtualize
persistent User/Machine environment reads and writes to Process scope. The
runner separately snapshots both registry environment keys and fails the
sub-suite if it detects drift, so a missed adapter cannot silently alter host
PATH or other persistent environment state. It deliberately does not roll the
key back because another process may have made a legitimate concurrent edit.
Installer subprocesses launched by a direct pytest invocation receive the same
prevention through pytest's inherited `PYTEST_CURRENT_TEST` marker.

Codespaces PowerShell installer regressions additionally use a fixture-only
executable search path and explicit batch exit-code forwarding. Temporary
payloads carry test guards through self-staging and first-use provisioning:
they require the fake uv resolver, reject uv network bootstrap and service
mutations, and expose attempted forbidden effects as assertion failures.
User-root redirection alone does not isolate executable discovery or scheduled
tasks. The signed-venv health/exit-code matrix uses simulated signatures on both
platforms; native signature-policy behavior still requires Windows validation.
Isolated runtime-helper fixtures must copy `versioned_runtime.py` with its
adjacent `versioned_runtime_leases.py` and `versioned_runtime_construction.py`.
Standalone wheel/sdist tests bind every member to canonical bytes and wheel
RECORD; a missing companion must fail rather than yield a partial artifact.

`plugins/agent-index/tests/test_payload_hash_stability.py` copies a cold helper
closure without bytecode caches. Its portable CLI, native Bash role probe and
PowerShell 5/7 construction checks compare every payload file before and after
actual execution, and require real completion evidence. Windows uses Git Bash,
not WSL, for the Bash case. Run it directly with pytest; it needs neither an
Index service nor package downloads.

Worktrees' `tests/test_hook_payload_stability.py` executes the actual raw
session-start/pre-tool/post-tool hook declarations with a cold copied payload
and an ordinary, unadmitted directory. Native PowerShell 5/7 or POSIX Bash calls
repeat against the same payload and compare every entry, retaining the
no-provisioning assertion. A separate actual import control preserves the
resident runtime's cache policy. This is a cold hook/no-op regression, not
qualification of the admitted Manager lifecycle or a substitute for its hosted
immutable-payload comparison.

AI-attribution's writer controls similarly copy a cold payload and invoke the
actual standalone Python and native shell entrypoints twice against a real Git
repository. They require available policy guidance and compare every payload
entry without mocking the producer. Missing-repository no-op behavior is not a
substitute for that control, and POSIX skips on Windows remain uncredited.

Budget-guidance's existing real payload-writer control also copies cold scripts
and source, invokes standalone Python or native PowerShell 5/7/POSIX wrappers,
and compares every payload file and directory after both startup and resume.
It preserves the unavailable-config cue, empty output envelope, no-provisioning
assertion and original deadline controls. This does not refresh or authorize any
external quota reader, and local success does not replace native artifact and
census evidence.

Dependency fixtures must also preserve source attribution. Stage matching
publisher/project metadata and the declared local library graph at the real
helper location; use the existing release materializers before stamping a
payload rather than retaining development paths that escape its root.
Direct policy API callers attest the fixture creator's fixed repository root,
not a root derived from the requested package argument. Keep admission active:
do not mock ownership discovery or widen trust to make a fixture pass.

The Codespaces module-launch matrix is an opt-in T3 contract:
`tools/run-tests agent-codespaces --allow-explicit-tiers -k activation_requires_installed_module_launch`.
A focused completed-namespace pre-construction refusal remains in the ordinary
installer suite. For exact-candidate Linux provisioning and forced-update
refusal on a disposable fresh machine, run
`tools/clean-room/run.ps1 -Scenario agent-codespaces-launch-health -HarnessMount <candidate> -NameSuffix <unique> -Then down`.
This agent-free scenario requires no credentials or live CodeSpace and tests
the actual installed `python -I -m agent_codespaces --help` entrypoint.

Agent SSH's cold first-use snapshot provisioning restores real network
dependencies and is an explicit T3 check, not a default fast unit case.
Its pytest item budget remains 30 seconds; an unavailable budget is a failed
or unexercised native lane, never an installation pass. The agent-free
`tools/clean-room/scenarios/agent-ssh-snapshot` lane exercises the exact local
candidate with separate bounded stamp/provision phases, removes its original
source copy, and reads machine-transport from the actual fresh runtime:
`tools/clean-room/run.ps1 -Scenario agent-ssh-snapshot -HarnessMount <candidate>
-NameSuffix <unique> -Then down`. Supply the approved feed explicitly on a
governed host. This Linux-container proof does not claim Windows signature or
live SSH/WSL deployment coverage.

```bash
tools/run-tests agent-dispatch \
  --test-timeout 20 --subsuite-timeout 180 --plugin-timeout 600 \
  --max-files-per-sub-suite 15 \
  --max-processes 32 --max-memory-mb 2048 --max-temp-mb 512
```

Filtered (`-k`) and guard-only selections normally run as one contained
sub-suite rather than repeatedly importing unrelated file groups.

On Windows, the normal runner automatically partitions
`agent-codespaces/tests/test_installer_engine_adoption.py` within its existing
file-group plan: healthy admission and retry/fatal admission/orchestration run
separately for each editable mode, with the non-boolean admission-spy negative
controls in the editable failure group; standalone
snapshot/development-generation lifecycle; and an exhaustive complement for
everything else, including newly collected tests. The selectors are disjoint;
other files retain their original groups and are not recollected for each
partition. This also applies to `--test-file` and intersects every partition
with a caller's `-k`; `--guards` remains an additional marker restriction.
Non-Windows and unrelated suites retain their existing grouping.
Exact-node selection manifests retain their existing collection plan and
fail-closed missing-node admission rather than adding a keyword restriction.
The Windows standalone snapshot fixture supplies a real pipless stdlib venv
interpreter on its isolated PATH: a batch-only `py` shim cannot satisfy the
installer's windowless native bootstrap invocation.

This is automated partitioning, not a manual-selector or timeout exception.
Each group retains the default 300-second ceiling, remaining plugin time
still caps every group within the default 900-second aggregate, and the
30-second runner request, existing pytest markers and 45-second native fixture
subprocess deadlines are unchanged. An unexpectedly empty unfiltered partition
fails. Filtered empty groups throughout an automatically partitioned plan may
be traversed, including other files preceding the installer partitions, but
cannot turn an entirely empty explicit-file selection into success; only the
existing non-explicit guard-only empty-suite convention remains a skip.

Within these automatic Codespaces partitions, pytest assertion exit `1` is sticky:
later partitions still execute, but later passes cannot turn the plugin result
green (#6917). Ordinary unpartitioned groups retain their fail-fast behavior.

The native snapshot-copy contract is additionally exercised by
`agent-codespaces/tests/test_snapshot_copy_contract.py` in canonical-source and
real-materialized layouts. It compares fresh-destination copies with native
`Copy-Item`, including complete binary/empty/hidden/read-only contents and
root-reparse behavior; deterministic copy failures and linked canonical-input
symbolic-link refusals must remain non-successful. Windows junction non-refusal
is characterized rather than silently changed into a new policy. An unavailable
actual symbolic-link capability blocks that required check; a junction, mock,
privilege change or skip is not a substitute. Isolated no-op, omitted-entry, truncated
content and wrong-destination mutations must fail the content oracle.
The existing installer module retains its original node inventory while its
real stamp fixture also compares complete library contents and a nested payload
probe. No cache/metadata inputs are discarded to meet the native deadline.
The shared PowerShell copy helper stays canonical on `dev`; normal release
materialization, not checked-in per-plugin engine copies, supplies shipped bytes.
Focused copy-contract results do not replace the complete automatic installer
run or increase its existing native/item/group/aggregate limits.
Ordinary absolute materialization paths use fresh no-follow metadata checks
within their resolved root rather than resolving every ancestor again for each
asset. Relative paths, parent traversal and reparse aliases retain the original
resolved walk. Snapshot manifests accumulate relative keys during traversal but
still read fresh metadata and hash complete file contents on every call; no
content or identity is cached across calls, no input is discarded, and fixture
time remains charged to the existing budgets.
Interrupt/internal/usage failures, unfiltered empty collection, containment
exceptions, resource failures and aggregate timeouts still abort immediately
with their original status. The runner's multi-plugin policy is unchanged.

`tools/test_run_plugin_tests.py` checks normal `run_plugin` command planning,
real pytest collection inventory and exact-once coverage, explicit/filter
selection behavior, failure propagation, and unchanged resource/aggregate
limits. Run the owned native contract through the same automated plan without
manual selectors:

```powershell
python tools\run-plugin-tests.py agent-codespaces --test-file tests\test_installer_engine_adoption.py
```
Use repeatable `--test-file <path-relative-to-tests>` with one plugin to avoid
collecting unrelated modules before applying `-k`. Unknown, escaping and
non-file selections fail before environment preparation. The Windows
reconciliation smoke names `test_reconcile.py` and
`test_installer_command_binding.py`, retaining all 18 selected checks and the
120-second budget without collecting the other 10,000-plus tests.

Managed-worktree removal fixtures accept the canonical project loader's
keyword-only overlay selection while retaining synthetic receiving-side
configuration; they never discover installed project or plugin registries.
Both explicit overlay values also run in the required PR guard lane.

The default headless-pool CLI case retains its original unparameterized node ID;
explicit central/local authority cases have separate parametrized IDs. This
keeps a current candidate compatible with an existing coverage selection while
retaining all three real command contracts. Missing requested nodes still fail
collection; they are not silently removed from the selection.

Execution-space registry tests retain the supplied receiving configuration
through the real YAML overlay reader and reject malformed registries. A fresh
Python subprocess also exercises the machine getter's missing-registry path
and verifies that configuration is loaded exactly once. Packaged-wrapper
previews use the actual wrapper manifest and canonical assets, without copying
unrelated runtime sources or reading the checkout's pending changefiles.
Native landing tests exercise explain and finalize separately against the same
repository scenario, retaining both real Git contracts within each item budget.
The landing fixture isolates the unrelated CodeSpace-claim warning; that
provider adapter has its own dedicated tests.

Agent-worktrees installer command resolution, pipefail execution and POSIX
background-prune tests are explicit T3 native contracts. Collection never probes
Bash or PowerShell. A lazy session fixture admits native shells only after
`--allow-explicit-tiers`; direct pytest also requires
`COPILOT_EXTENSIONS_ALLOW_EXPLICIT_TEST_TIERS=1`. Windows admission prefers Git
Bash and rejects WindowsApps/System32 WSL launchers before executing anything.
Fallback lookup removes those launcher directories before searching PATH, so
an earlier WSL shadow cannot hide a later portable Git Bash.
The exit-code, pipefail and Windows cygpath probes run once per admitted session,
headlessly with five-second bounds. Native semantic tests and path conversion
remain real; ordinary tests mock the admission policy and forbid process
creation during fresh imports. The pipefail text drift guard remains default.

```powershell
python tools\run-plugin-tests.py agent-worktrees -k native_shell_collection
python tools\run-plugin-tests.py agent-worktrees --allow-explicit-tiers -k 'installer_copilot_resolution or installer_pipefail or invoke_payload_runtime_posix'
```

## Shell-first update: real local Git acceptance

Run this explicit native lane under a process-tree supervisor (a Windows Job
supervisor on Windows), never raw pytest:

```text
tools/run-tests agent-worktrees --allow-explicit-tiers --test-file tests/native/test_update_entry_local_git.py --test-timeout 45 --subsuite-timeout 180 --plugin-timeout 240
```

The lane creates private temporary roots and a real bare Git repository holding
only harmless `worktree-manager/bootstrap.sh` and `.ps1` fixtures. Its ordinary
Manager `config.toml` selects that source with a `file://` URI and exact ref;
there is no source-selection bypass. Fixture Git objects are deterministic:
no `git commit`, identity lookup, publication, SSH or network source is used.
The generated project launchers and installed shared launchers are unmodified.
POSIX executes the actual shell entry; Windows executes both actual project
`.cmd` and `.ps1` entries with missing and failing old runtimes.
When an eligible Git Bash is installed, Windows also exercises the existing
global sh binstub with its real Windows `provider_root` registration. That
entry must select the native PowerShell early path before POSIX root parsing.
Unavailable/unsupported native shells are reported as skipped, not positive
platform acceptance.

Success means the freshly fetched fixture records exact argv and exits **73**,
with no old resolver/interpreter/Manager marker, no installer staging, and no
remaining per-attempt scratch. It is deliberately **not** whole-suite update
success. Native Windows execution and console/foreground observation remain
separate acceptance evidence. The `tests/native` directory is excluded from
default discovery and required unit promotion; collect it explicitly as above.

The keyed workspace-creation regressions have an opt-in native companion.
It runs the real create parser/handler, Git allocation, tracking writer, and
creation journal in a fresh synthetic owner, then replays from a second Python
process. No Copilot session or host registration is created. Run it with:

```powershell
$env:AGENT_WORKTREES_CREATION_NATIVE = '1'
python tools\run-plugin-tests.py agent-worktrees -k creation_requests --test-timeout 120
python tools\run-plugin-tests.py agent-bridge -k workspace_creation --test-timeout 120
```

The bridge companion uses the same fresh-owner fixture across real create,
exact-record/head reads and explicit `bind-session` subprocess calls. It also
exercises a real dispatch queue's lost allocation response, restart and changed
routing, proving one execution checkout despite a different queue lane. Bridge
SessionManager/SQLite and durable first-turn admission are real; Copilot ACP/
provider I/O is simulated. This is connected first-touch evidence, not a
deployed binstub, full host installation or live model transcript check.

Native conversation-continuity probes should use the normal worktree launcher
and Bridge CLI control when exercising the complete ownership path. A deliberately
manual mux/TTY probe must establish folder trust before waiting for model output:
use the owner's `permissions.add_trusted_folder()` against the fixture's actual
Copilot configuration, or explicitly handle the one-session trust prompt with a
known key sequence. An isolated `COPILOT_HOME` must not accidentally leave that
helper writing production configuration. Assert the fixture trust entry before
launch; an unanswered trust prompt is not evidence that native resume failed.

For a cold-resume claim, observe the predecessor process exit, the exact native
conversation ID, and a new response proving remembered context. Use UTF-8 for
captured Windows mux output. Keep backend-only evidence distinct from managed
owner/HTTP acceptance, and close registered fixtures through Bridge control
rather than inventing a second controller. A failed terminal-exit sequence must
preserve the fixture's exact PID/identity for authorized cleanup; it is not a
passing complete lifecycle test.

`plugins/agent-bridge/tests/test_native_worktree_continuity.py` is an opt-in
real-backend acceptance lane (`AGENT_BRIDGE_NATIVE_CONTINUITY=1`). It requires
explicit lifecycle approval (`AGENT_BRIDGE_NATIVE_LIFECYCLE_APPROVED=1`), a private
`AGENT_BRIDGE_NATIVE_ROOT`, the prepared candidate Worktrees interpreter in
`AGENT_BRIDGE_NATIVE_OWNER_PYTHON`, and a nonsecret preferences JSON file named
by `AGENT_BRIDGE_NATIVE_PREFERENCES_FILE`. The preferences contain the operator's
model, effort and context selections, never credentials. Authenticate the
fixture profile through the vendor's normal login before running; never copy a
credential store or export a token. The shared private owner home is reused
across mode cases while each importing Bridge starts with an empty database.
The fixture materializes unchanged source launch assets and explicitly forwards
its owner PATH and Bridge endpoint through the mux environment. Both ACP and
CLI cases use real owner commands, HTTP routes and Bridge turn control, then
assert remembered context, actual idle, exact native identity and no replacement
history. Run through the normal bounded test runner, not against a shared daemon.

Resident list-warm snapshot policy tests keep process calls mocked and verify
exact output shapes, filter/project separation, next-pass freshness, unavailable
classification, and unchanged standalone reads. Their bounded native companion
executes the real warm loop, classify client/server transport and Git classifier
against a fresh divergent checkout; transcript, mux and reclaim enrichment are
modeled separately. The fixture refuses a bypass of the classify transport.
Its cache clock is isolated from the shared standard-library clock, so the
native transport's request deadlines remain real.
Four same-selection shapes retain eight direct Git starts in each of two
unchanged passes, then observe a subsequent dirty edit. Run that lane explicitly:

```powershell
$env:AGENT_WORKTREES_LIST_WARM_NATIVE = '1'
python tools\run-plugin-tests.py agent-worktrees --allow-explicit-tiers -k test_native_resident_warm_two_cycle_git_budget
```

The Windows deep-build control in `tools/test_standalone_python_artifacts.py`
builds the real Worktrees wheel from a source root whose wheel staging paths
exceed the native path limit, then compares every packaged runtime resource
against its source bytes. The ordinary Worktrees and Manager wheel/sdist
round trips separately cover the shared build helper's existing consumers.
The metadata-only control simulates the public distutils missing-wheel
exception; a real no-wheel toolchain check remains a separate validation.

The agent-worktrees native lean-provision and namespace-package health-gate
regressions materialize the real release payload and install it through UV and
the canonical seasoning adapter. Preparation retains registry metadata, wheels,
and isolated-build dependencies in the runner venv's `.bootstrap-uv-cache`. Each fixture copies
that seed into its own temporary root and sets `UV_CACHE_DIR` and `UV_OFFLINE`,
so redirecting HOME/XDG state cannot trigger dependency downloads after the
container disconnects. Missing prerequisite state fails explicitly; prepare
with `tools/run-plugin-tests.py agent-worktrees --prepare-only`.
The lean-provision case uses the same isolated offline cache handoff and checks
the installed resolver and both real launcher entrypoints after construction.
The UV wrapper changes only the staged interpreter's health invocation:
it removes package entrypoints to exercise real namespace rejection, or stalls
that invocation to exercise the installer's process-tree watchdog. Both cases
must reach health before asserting rejection, and retain child stderr when
construction fails. The 60-second installer deadline stays inside the
90-second subprocess and 120-second test bounds.
The stalled descendant/captured-pipe case lives separately in
`test_first_install_bootstrap_watchdog.py` and runs only in the full suite,
not the required guard lane.

The opt-in Windows first-use test exercises both payload and global entries in
disposable homes. The payload entry stamps before queued provision; the global
entry provisions directly and uses a private test mutex. Both check the
completed runtime and command. Each uses a fresh cache and an explicitly
supplied anonymous HTTPS index, not the offline seed or the live installation.
Select an approved feed before running:

```powershell
$env:AGENT_WORKTREES_FIRST_USE_NATIVE = '1'
$env:UV_DEFAULT_INDEX = '<approved-https-index>'
<prepared-test-python> -B -m pytest -q plugins\agent-worktrees\tests\test_first_install_bootstrap.py -k test_windows_payload_first_use_stamps_and_provisions_under_driver
```

This is first-use evidence, not a two-generation update or service-cutover test.

Worktree Manager's native viewport regression uses 1,100 live synthetic
worktrees, with 40 visible by default, both without workers and with 1,100
loaded worker rows. It checks Show Hidden and the actual pulse refresh through
the real Textual compositor, bounds formatting by the viewport, retains
one-line option geometry and exercises off-screen selection/content updates,
late worker changes, focus and scrolling. Worker scopes are indexed once per
build, keyed by each pivot's effective scope: account-wide worker rows are
indexed once even in the cross-machine All view; machine-scoped rows stay
separate. Native title, detail and worker rows
remain deferred during incremental repaint too. Native chrome does not build
the data body; deterministic capture resolves its selected window with Rich
styles intact.
The ordinary regression enforces access counts rather than host-speed timing.
For an explicit local 200 ms rebuild/pulse-to-painted check, collect only the
benchmark file and run each shape in its own contained process, matching one
production application. Wait for the default view to paint before measuring a
mode change. Process CPU and GC costs are reported, never subtracted from the
wall-time gate; no GC policy is changed:

```powershell
$target = (Resolve-Path worktree-manager\tests\production_picker\test_native_viewport.py).Path
$ignore = Get-ChildItem worktree-manager\tests -Filter 'test*.py' -Recurse -File |
    Where-Object FullName -ne $target |
    ForEach-Object { '--ignore="' + $_.FullName + '"' }
$env:WORKTREE_MANAGER_RENDER_BUDGET = '1'
foreach ($shape in 'False', 'True') {
    $env:PYTEST_ADDOPTS = '-s -k ' + $shape + ' ' + ($ignore -join ' ')
    python tools\run-standalone-tests.py worktree-manager --prepare
    if ($LASTEXITCODE -ne 0) { throw 'Native viewport budget failed' }
}
```

FINAL stamp regressions use one immutable real-Git template and isolated
per-test copies. The changed-plugin guard lane runs four smoke cases:
serialized stamp/poll persistence, a tracked edit invalidating the stamp,
the production cached-display/removal split, and a retained at-rest claim.
The remaining checkout/obligation matrix runs in the existing full
promotion/scheduled/manual suite, not as an unconditional new PR matrix.
The report-only audit recipe's pure parameter/receipt/path checks and
service-free CLI render smoke also run in the changed-dispatch guard lane.
A non-dry-run CLI kick additionally traverses the real parser/create/client
path against an isolated loopback coordinator without spawning a worker.
Native symlink escape coverage runs where the test environment permits
creating symlinks; a platform refusal is reported as a skip, not a pass.

There is no host-wide test singleton. Each target takes a lease keyed by its
**concrete environment directory's filesystem identity** (`st_dev`, `st_ino`),
held across venv preparation,
dependency-fingerprint rebuilds, `--reinstall`, and all test use. This includes
`--guards`, `--collect-only`, and `--prepare-only`; `--list` neither establishes
nor locks an environment. Different plugins or checkouts run independently
under the unchanged per-job resource and time bounds. Filesystem aliases of
the same environment, including case-insensitive and bind-mount aliases,
contend for the same lease. Managed runners establish the directory before
locking it and preserve its identity through rebuild: only contents are
cleared under the lease, and `uv venv --allow-existing` preserves the root.
The installer environment excludes `UV_VENV_CLEAR`, and a post-creation
identity check detects an unexpected replacement. An absent or unidentifiable
custom root is rejected; there is no lexical fallback lock key.
A multi-target run releases
each target before acquiring the next, so it never holds multiple environment
locks. A conflicting run fails fast with exit code 3 and names the environment
and live holder; `--admission-wait` allows a non-negative, finite, bounded wait
**per target**:

```bash
tools/run-tests agent-worktrees --admission-wait 900
```

Environment setup failures are recorded per target without aborting later
targets; genuine busy contention retains exit code 3. Junction detection is
guarded for Python versions without `Path.is_junction`.

The former Linux/Windows runner-contract and payload-CWD jobs no longer run
in Source PR/push CI. Their real-process, actual-Git, uv rebuild and native
assertions remain integration source, not eligible units. The standalone
`payload-cwd-contract.yml` retains weekly/manual routing metadata, with its
execution jobs explicitly disabled until a hardened root-tools/native container
route is enrolled. A skipped job is not validation evidence.

`windows-coverage-rotation.yml` reuses its existing schedule/manual entrypoints
for all nine Linux plugin suites through `run_tests_in_devcontainer.py`, with
immutable source selection, execution logs and named failure ownership.
Each Linux job provisions the exact CLI in `tools/devcontainer-cli/package-lock.json`
through the existing configured-registry age/integrity admission helper, with
dependency scripts disabled and a matching `devcontainer --version` health
check. The CLI is job-local, not a global install; Docker and CLI prerequisite
checks remain before the hardened wrapper. CLI readiness alone is not a
container-suite or platform qualification.
Its former hosted Windows execution is explicitly unavailable pending Windows
container capacity. Linux success does not qualify Windows, explicit-tier
families or other unenrolled residuals; `tools/periodic-integration-inventory.json`
records those boundaries under portfolio issue #1303.

Tests may declare `@pytest.mark.portfolio_tier("T0" ... "T4")` and repeatable
`@pytest.mark.effect(...)` markers. The injected policy rejects effects that do
not belong in the declared tier. T3 clean-room and T4 end-to-end families are
skipped unless the caller passes `--allow-explicit-tiers`; target-specific
environment gates still apply. Credential-dependent explicit-tier checks may
also pass `--allow-host-state`; this preserves host credentials and config
roots while keeping temporary/runtime roots sandboxed and removing live Copilot
session and worktree-owner bindings.

The shared `agent-procutil` spawn helper detects contained test runs and
suppresses deliberate Windows Job breakaway and POSIX session detachment.
Production daemon semantics remain unchanged outside the runner. Runtime
survival adapters, including the Agent Bridge Session Host's in-process
`setsid()` / Job setup, consult the same policy. An adversarial test launches a
descendant through the detachment API and proves the containment owner still
reaps it on timeout.

Agent-worktrees' captured-child guard tests run in-process. Its opt-in
`AGENT_WORKTREES_BOUNDED_NATIVE=1` integration requires `--allow-explicit-tiers`
and a quiet Windows desktop: a real consoleless Python parent exercises two
captured venv-interpreter cycles, stdout/stderr and exit status, then a stalled
child with a grandchild. The probe checks descendant teardown, visible-window
creation, cleanup despite explicit descendant breakaway requests, and foreground transitions without
pytest's headless spawn adapter.
The ambient desktop observations intentionally fail rather than excuse an
unattributable window or focus change; run this lane separately from normal
interactive desktop activity.

Agent-worktrees' tree-comparison policy tests also run in-process. The opt-in
`AGENT_WORKTREES_TREE_DIFF_NATIVE=1` lane in `test_git_tree_diff.py` requires
`--allow-explicit-tiers` and constructs isolated fresh Git repositories. It
measures two unchanged divergent-WIP cycles with one and twenty changed
paths, requiring eight direct classifier Git starts cold and two warm, excluding
fixture setup, with 500 unrelated upstream paths excluded from the actual
lookup output. It also checks dirty/ref changes, Unicode names, replacement
objects, exact ancestor/descendant lookups and differently shaped landed content.
These are direct Git-launch
budgets, not a host-wide spawn/window census or a deployed-daemon measurement.

Large test modules should be split by behavioral contract, not by arbitrary
line count. Within each contract family, prefer one parameterized or
scenario-style test that validates several related observable features over
many process-launching micro-tests that repeat the same setup and failure
boundary.

Tag the behavioral contract a test (or test class) belongs to with
`@pytest.mark.contract("<component>.<behavior>")` — e.g.
`@pytest.mark.contract("agent_worktrees.pr_ops.merge")`. This is attribution,
not policy: unlike `portfolio_tier`/`effect`, nothing rejects a missing or
unrecognized value. Its purpose is to make the contract a test module was
split along an explicit, filterable, greppable fact instead of something only
inferable from a file's name or a docstring — `pytest -m 'contract("agent_worktrees.pr_ops")'`
selects every test attributed to that contract regardless of which file it
now lives in, which is exactly what a future re-split needs: proof that
moving tests between files didn't silently drop or duplicate a contract's
coverage. When splitting an existing oversized test module, assign one
contract per resulting file as you go; retrofitting the marker onto
already-small, single-contract files is not required.

Agent-worktrees' Git PR fixtures build immutable topologies once per contained
run in the sandbox's `s/` seed cache, published behind a lock and readiness
record that other groups reuse but never rebuild after a failed build.
Uncontained runs fall back to per-session directories. Each case copies the
seed into its own directory and repairs the relocated worktree links, so
mutations never reach the seed; `tests/test_pr_seed_cache.py` and
`tests/test_pr_repo_fixture.py` check those guarantees. Published, refspec,
rebased, recovered and legacy fork-rerun cases use derived seeds; the fork seed
keeps an independent fork store, a pruned origin feature ref and an unpushed
feedback commit.
